import copy
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import xml.etree.ElementTree as ET

import feed


RECORD = {
    "id": 25305635,
    "created": "2026-12-16T20:25:27Z",
    "updated": "2026-12-16T20:25:28Z",
    "doi": "10.5281/zenodo.25305635",
    "metadata": {
        "title": "AI & Libraries <script>bad</script>",
        "description": "<p>Trust &amp; agency</p>",
        "creators": [{"name": "Example, Author"}],
        "publication_date": "2026-12-16",
    },
}


class FeedTests(unittest.TestCase):
    def test_rule_overlap_deduplicates(self):
        records = {}
        feed.merge(records, RECORD, "rule one")
        feed.merge(records, RECORD, "rule two")
        self.assertEqual(len(records), 1)
        self.assertEqual(records["25305635"]["rules"], ["rule one", "rule two"])

    def test_xml_escaping_and_stable_identity(self):
        records = {}
        feed.merge(records, RECORD, "AI & LAM")
        xml = feed.render(records, RECORD["updated"], "https://example.org/feed.atom")
        root = ET.fromstring(xml)
        ns = {"a": feed.NS}
        entry = root.find("a:entry", ns)
        self.assertEqual(entry.find("a:id", ns).text, "https://zenodo.org/records/25305635")
        self.assertIn("Trust & agency", entry.find("a:content", ns).text)
        self.assertNotIn(b"<script>", xml)
        self.assertIsNotNone(root.find("a:link[@rel='self']", ns))

    def test_metadata_updates_keep_one_entry(self):
        records = {}
        feed.merge(records, RECORD, "first")
        revised = copy.deepcopy(RECORD)
        revised["metadata"]["title"] = "Revised"
        feed.merge(records, revised, "second")
        self.assertEqual(records["25305635"]["title"], "Revised")
        self.assertEqual(len(records), 1)

    @patch("feed.time.sleep")
    @patch("feed.get_json")
    def test_pagination(self, get_json, sleep):
        get_json.side_effect = [
            {"hits": {"hits": [RECORD]}, "links": {"next": "https://zenodo.org/api/records?page=2"}},
            {"hits": {"hits": []}, "links": {}},
        ]
        self.assertEqual(list(feed.fetch("AI4LAM", "2026-12-01")), [RECORD])
        self.assertEqual(get_json.call_count, 2)

    def test_reject_untrusted_pagination(self):
        with self.assertRaises(ValueError):
            feed.get_json("https://example.org/records")

    @patch("feed.get_json", side_effect=RuntimeError("upstream failure"))
    def test_failure_is_not_silently_empty(self, get_json):
        with self.assertRaises(RuntimeError):
            list(feed.fetch("AI4LAM", "2026-12-01"))

    @patch("feed.time.sleep")
    @patch("feed.subprocess.check_output")
    def test_upload_retries_after_timeout(self, command, sleep):
        command.side_effect = [subprocess.TimeoutExpired("gh", 120), "ok\n"]
        self.assertEqual(feed.gh("gist", "edit", "example"), "ok")
        self.assertEqual(command.call_count, 2)
        self.assertEqual(command.call_args.kwargs["timeout"], 120)

    @patch("feed.time.sleep")
    @patch("feed.subprocess.check_output", side_effect=subprocess.TimeoutExpired("gh", 120))
    def test_upload_retries_are_bounded(self, command, sleep):
        with self.assertRaises(subprocess.TimeoutExpired):
            feed.gh("gist", "edit", "example")
        self.assertEqual(command.call_count, 4)

    @patch("feed.subprocess.check_output", side_effect=subprocess.TimeoutExpired("gh", 120))
    def test_creation_not_blindly_retried(self, command):
        with self.assertRaises(subprocess.TimeoutExpired):
            feed.gh("gist", "create", "example")
        self.assertEqual(command.call_count, 1)

    @patch("feed.time.sleep")
    @patch("feed.urlopen")
    def test_public_verification_waits_for_new_xml(self, urlopen, sleep):
        def response(data):
            mock = unittest.mock.MagicMock()
            mock.__enter__.return_value = io.BytesIO(data)
            return mock
        urlopen.side_effect = [response(b"<old/>"), response(b"<feed/>")]
        feed.verify_public("https://example.org/feed.atom", b"<feed/>")
        self.assertEqual(urlopen.call_count, 2)

    @patch("feed.time.sleep")
    @patch("feed.urlopen")
    def test_stale_public_feed_fails_verification(self, urlopen, sleep):
        urlopen.return_value.__enter__.return_value.read.return_value = b"<old/>"
        with self.assertRaises(ValueError):
            feed.verify_public("https://example.org/feed.atom", b"<feed/>")
        self.assertEqual(urlopen.call_count, 6)


    def test_failed_upload_does_not_advance_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = {"records": {}, "last_checked": "2026-12-16T00:00:00Z"}
            feed.save(root / "state.json", old)
            feed.save(root / "publication.json", {
                "gist_id": "example", "feed_url": "https://example.org/feed.atom"
            })
            with (
                patch.object(feed, "ROOT", root),
                patch.object(feed, "RULES", {"test": "AI4LAM"}),
                patch.object(feed, "fetch", return_value=[RECORD]),
                patch.object(feed, "gh", side_effect=subprocess.TimeoutExpired("gh", 120)),
            ):
                with self.assertRaises(subprocess.TimeoutExpired):
                    feed.run(publish=True)
            self.assertEqual(feed.load(root / "state.json", {}), old)
            self.assertFalse((root / "status.json").exists())


if __name__ == "__main__":
    unittest.main()
