import unittest
from unittest import mock

import singer
from tap_github.client import GithubClient, GithubException
from tap_github.schema import get_schemas
from tap_github.streams import Commits
from tap_github.sync import get_stream_to_sync

REPO = "org/test-repo"
START_DATE = "2024-12-01T00:00:00Z"
COMMITS_URL = "https://api.github.com/repos/org/test-repo/commits"


class MockResponse:
    """Mock response object class."""
    def __init__(self, json_data):
        self.json_data = json_data

    def json(self):
        return self.json_data


def commit(sha, date):
    return {"sha": sha, "commit": {"committer": {"date": date}}}


def changed_file(filename, **fields):
    """A file as the API returns it, with the fields that the stream leaves out."""
    return {"sha": "blob", "filename": filename, "status": "modified", "additions": 2, "deletions": 1, "changes": 3,
            "blob_url": "https://blob", "raw_url": "https://raw", "contents_url": "https://contents",
            "patch": "@@ -1 +1,2 @@", **fields}


def get_catalog(selected):
    """The catalog of the tap, with its real schemas and the given streams selected."""
    schemas, field_metadata = get_schemas()
    streams = []
    for name, schema in schemas.items():
        mdata = singer.metadata.to_map(field_metadata[name])
        mdata = singer.metadata.write(mdata, (), "selected", name in selected)
        streams.append({"tap_stream_id": name, "schema": schema, "metadata": singer.metadata.to_list(mdata)})
    return {"streams": streams}


@mock.patch("singer.write_record")
@mock.patch("tap_github.client.GithubClient.authed_get_all_pages")
class TestCommitFiles(unittest.TestCase):
    """
    Test the `commit_files` stream, synced as a child of `commits`.
    """

    def sync(self, mock_pages, pages, selected, state=None):
        """Sync `commits` and its selected children. `pages` maps a url to the JSON of each of its pages."""
        self.requested = []

        def get_pages(_source, url, *_args, **_kwargs):
            self.requested.append(url)
            return [MockResponse(page) for page in pages[url]]

        mock_pages.side_effect = get_pages
        catalog = get_catalog(selected)
        client = GithubClient({"access_token": "", "repository": REPO})
        return Commits().sync_endpoint(client, state or {}, catalog["streams"], REPO, START_DATE, selected,
                                       get_stream_to_sync(catalog))

    def records(self, mock_write_record, stream):
        return [call.args[1] for call in mock_write_record.mock_calls if call.args[0] == stream]

    def test_one_record_per_file_across_pages(self, mock_pages, mock_write_record):
        """Every file on every page of a commit is a record, without the patch and the urls."""
        state = self.sync(mock_pages, {
            COMMITS_URL + "?since=" + START_DATE: [[commit("c1", "2024-12-05T00:00:00Z")]],
            COMMITS_URL + "/c1": [
                {"sha": "c1", "files": [changed_file("a.js")]},
                {"sha": "c1", "files": [changed_file("new.js", status="renamed", previous_filename="old.js")]},
            ],
        }, ["commit_files"])

        common = {"_sdc_repository": REPO, "commit_sha": "c1", "sha": "blob", "additions": 2, "deletions": 1,
                  "changes": 3, "updated_at": "2024-12-05T00:00:00.000000Z"}
        self.assertEqual(self.records(mock_write_record, "commit_files"), [
            {**common, "filename": "a.js", "status": "modified"},
            {**common, "filename": "new.js", "status": "renamed", "previous_filename": "old.js"},
        ])
        # `commits` is only read to find the commits, so it has no records and no bookmark
        self.assertEqual(self.records(mock_write_record, "commits"), [])
        self.assertEqual(state, {"bookmarks": {REPO: {"commit_files": {"since": "2024-12-05T00:00:00Z"}}}})

    def test_resumes_from_its_bookmark(self, mock_pages, mock_write_record):
        """Only the commits since the bookmark are requested."""
        bookmark = "2025-01-01T00:00:00Z"
        self.sync(mock_pages, {
            COMMITS_URL + "?since=" + bookmark: [[commit("c2", "2025-01-02T00:00:00Z")]],
            COMMITS_URL + "/c2": [{"sha": "c2", "files": [changed_file("a.js")]}],
        }, ["commit_files"], {"bookmarks": {REPO: {"commit_files": {"since": bookmark}}}})

        self.assertEqual(self.requested, [COMMITS_URL + "?since=" + bookmark, COMMITS_URL + "/c2"])

    def test_not_requested_unless_selected(self, mock_pages, mock_write_record):
        """Syncing `commits` alone makes no request per commit."""
        self.sync(mock_pages, {
            COMMITS_URL + "?since=" + START_DATE: [[commit("c1", "2024-12-05T00:00:00Z")]],
        }, ["commits"])

        self.assertEqual(self.requested, [COMMITS_URL + "?since=" + START_DATE])
        self.assertEqual(len(self.records(mock_write_record, "commits")), 1)

    def test_empty_commit(self, mock_pages, mock_write_record):
        """
        An empty commit (`git commit --allow-empty`) has no records and does not fail, the commits
        after it are still synced, and the bookmark moves past it.
        """
        state = self.sync(mock_pages, {
            COMMITS_URL + "?since=" + START_DATE: [[commit("c1", "2024-12-05T00:00:00Z"),
                                                    commit("c2", "2024-12-06T00:00:00Z")]],
            # What the API returns for an empty commit
            COMMITS_URL + "/c1": [{"sha": "c1", "stats": {"total": 0, "additions": 0, "deletions": 0}, "files": []}],
            COMMITS_URL + "/c2": [{"sha": "c2", "files": [changed_file("a.js")]}],
        }, ["commit_files"])

        self.assertEqual([record["commit_sha"] for record in self.records(mock_write_record, "commit_files")], ["c2"])
        self.assertEqual(state["bookmarks"][REPO]["commit_files"], {"since": "2024-12-06T00:00:00Z"})

    def test_key_includes_the_repository(self, mock_pages, mock_write_record):
        """Two repositories can hold the same commit and path, so the repository is part of the key."""
        _, field_metadata = get_schemas()
        mdata = singer.metadata.to_map(field_metadata["commit_files"])

        self.assertEqual(singer.metadata.get(mdata, (), "table-key-properties"),
                         ["_sdc_repository", "commit_sha", "filename"])

    @mock.patch("tap_github.streams.LOGGER.warning")
    def test_warns_when_a_commit_reaches_the_files_limit(self, mock_warning, mock_pages, mock_write_record):
        """A commit with as many files as GitHub returns at most is logged once; a smaller one is not."""
        full_page = [changed_file("f{}.js".format(i)) for i in range(100)]
        self.sync(mock_pages, {
            COMMITS_URL + "?since=" + START_DATE: [[commit("big", "2024-12-05T00:00:00Z"),
                                                    commit("small", "2024-12-06T00:00:00Z")]],
            COMMITS_URL + "/big": [{"sha": "big", "files": full_page}] * 30,
            COMMITS_URL + "/small": [{"sha": "small", "files": full_page}] * 29,
        }, ["commit_files"])

        self.assertEqual(len(self.records(mock_write_record, "commit_files")), 5900)
        self.assertEqual([call.args[1:] for call in mock_warning.mock_calls], [("big", 3000)])

    def test_missing_commit_fails(self, mock_pages, mock_write_record):
        """The client turns a 404 into an empty object, which must not pass for a commit without changes."""
        with self.assertRaises(GithubException):
            self.sync(mock_pages, {
                COMMITS_URL + "?since=" + START_DATE: [[commit("c1", "2024-12-05T00:00:00Z")]],
                COMMITS_URL + "/c1": [{}],
            }, ["commit_files"])
