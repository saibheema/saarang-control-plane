import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from saarang import linear


def issue(**changes):
    return {"id": "alpha", "identifier": "TEST-1", "title": "Fix labels", "description": None,
            "updatedAt": "2026-12-01T12:00:00Z", "archivedAt": None,
            "url": "https://linear.app/test/issue/TEST-1", "team": {"id": "team"},
            "state": {"type": "unstarted"}, "labels": {"nodes": [{"name": "saarang"}]},
            **changes}


def page(nodes, cursor=None):
    issues = {"nodes": nodes, "pageInfo": {"endCursor": cursor, "hasNextPage": cursor is not None}}
    return {"data": {"team": {"id": "team", "issues": issues}}}


class Intake(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        home = patch.object(Path, "home", return_value=Path(root.name))
        home.start()
        self.addCleanup(home.stop)
        self.key = Path(root.name) / ".saarang" / "linear.key"
        self.key.parent.mkdir()
        self.key.write_text("test-key")
        self.key.chmod(0o600)

    def test_read_only_request(self):
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(page([issue()])).encode())
            tickets = linear.preview("team")
            request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.linear.app/graphql")
        self.assertEqual(request.get_header("Authorization"), "test-key")
        self.assertEqual(request.get_method(), "POST")
        payload = json.loads(request.data)
        self.assertEqual(payload["variables"], {"team": "team", "after": None})
        self.assertNotIn("test-key", payload["query"])
        self.assertNotIn("mutation", payload["query"])
        self.assertEqual(tickets[0].description, "")

    def test_pagination_deduplication_and_eligibility(self):
        first = page([issue(), issue(id="started", state={"type": "started"}),
                      issue(id="archived", archivedAt="yesterday"),
                      issue(id="unlabeled", labels={"nodes": []})], "more")
        second = page([issue(), issue(id="beta", identifier="TEST-2")])
        with patch.object(linear, "fetch", side_effect=[first, second]) as fetch:
            tickets = linear.preview("team")
        self.assertEqual([t.id for t in tickets], ["alpha", "beta"])
        self.assertEqual([call.args for call in fetch.call_args_list], [("team", None), ("team", "more")])

    def test_inconsistent_pages_fail_closed(self):
        for second in (page([issue(title="Changed")]), page([], "more"),
                       page([issue(state={"type": "started"})]), page([issue(archivedAt="today")]),
                       page([issue(labels={"nodes": []})]),
                       page([issue(team={"id": "other"})]), page([issue(url="javascript:alert(1)")]),
                       {"errors": [{"message": "private"}]}, {"data": None}):
            with patch.object(linear, "fetch", side_effect=[page([issue()], "more"), second]):
                with self.assertRaises(linear.IntakeError) as failure:
                    linear.preview("team")
                self.assertNotIn("private", str(failure.exception))

    def test_missing_or_shared_key(self):
        self.key.chmod(0o644)
        with self.assertRaises(linear.IntakeError):
            linear.preview("team")
        self.key.unlink()
        with self.assertRaises(linear.IntakeError):
            linear.preview("team")

    def test_redirects_never_forward_credentials(self):
        from email.message import Message
        from urllib.request import HTTPSHandler
        for code in (301, 302, 303, 307, 308):
            response = io.BytesIO()
            response.code = code
            response.msg = "Redirect"
            response.headers = Message()
            response.headers["Location"] = "https://example.com"
            with patch.object(HTTPSHandler, "https_open", return_value=response) as send:
                with self.assertRaises(linear.IntakeError):
                    linear.preview("team")
                self.assertEqual(send.call_count, 1)
