import io
import json
import subprocess
import tempfile
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from saarang import linear


def issue(**changes):
    return {"id": "alpha", "identifier": "TEST-1", "title": "Fix labels", "description": None,
            "updatedAt": "2026-12-01T12:00:00Z", "archivedAt": None,
            "url": "https://linear.app/test/issue/TEST-1", "team": {"id": "team"},
            "state": {"type": "unstarted"}, "labels": {"nodes": [{"name": "saarang"}], "pageInfo": {"hasNextPage": False}},
            **changes}


def page(nodes, cursor=None):
    issues = {"nodes": nodes, "pageInfo": {"endCursor": cursor, "hasNextPage": cursor is not None}}
    return {"data": {"team": {"id": "team", "issues": issues}}}


class Intake(unittest.TestCase):
    def test_create_checks_mapping_and_uses_separate_writer_key(self):
        team = "11111111-1111-4111-8111-111111111111"
        uid = "22222222-2222-4222-8222-222222222222"
        state = {"id": team, "type": "unstarted", "team": {"id": team}}
        label = {"id": uid, "name": "saarang", "team": None}
        mapping = {"data": {"workflowState": state, "issueLabel": label}}
        node = issue(team={"id": team}, id=uid, description="Check names", state=state, labels={"nodes": [label], "pageInfo": {"hasNextPage": False}})
        created = {"data": {"issueCreate": {"success": True, "issue": node}}}
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, LINEAR_STATE_ID=team, LINEAR_LABEL_ID=uid,
                        SAARANG_REPOSITORY="owner/project", SAARANG_LINEAR_WRITE="1"), \
                patch.object(linear, "graphql", side_effect=[mapping, created]) as call:
            def authorize():
                return uid, node["title"], node["description"]
            ticket = linear.create_issue(team, authorize)
            self.assertEqual(ticket.id, uid)
            self.assertIn("Saarang Linear Writer", self.keychain.call_args.args[0])
            self.assertEqual(call.call_args.args[0], linear.CREATE_QUERY)
            self.assertEqual(call.call_args.args[1]["input"], {
                "id": uid, "teamId": team, "title": node["title"], "description": node["description"],
                "stateId": team, "labelIds": [uid]})
            call.reset_mock()
            state["type"] = "started"
            call.side_effect = [mapping]
            with self.assertRaises(linear.IntakeError):
                linear.create_issue(team, authorize)
            self.assertEqual(call.call_count, 1)
            state["type"] = "unstarted"
            label["team"] = False
            call.side_effect = [mapping]
            with self.assertRaises(linear.PreflightError):
                linear.create_issue(team, authorize)
            label["team"] = None
            node["state"] = {"type": "unstarted", "id": uid}
            call.side_effect = [mapping, created]
            with self.assertRaises(linear.IntakeError) as failure:
                linear.create_issue(team, authorize)
            self.assertNotIsInstance(failure.exception, linear.PreflightError)

    def setUp(self):
        # Exercise the Keychain adapter with a simulated Mac on every CI host.
        host = patch.object(sys, "platform", "darwin")
        host.start()
        self.addCleanup(host.stop)
        keychain = patch("subprocess.check_output", return_value="test-key\n")
        self.keychain = keychain.start()
        self.addCleanup(keychain.stop)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.key_file = Path(root.name) / "test.key"
        self.key_file.write_text("private-key")
        self.worker = linear.run_preview
        provider = patch.object(linear, "run_preview", linear.read_issues)
        provider.start()
        self.addCleanup(provider.stop)

    def test_incomplete_matching_label_page_rejected(self):
        node = issue(labels={"nodes": [{"name": "saarang"}], "pageInfo": {"hasNextPage": True}})
        with self.assertRaisesRegex(linear.IntakeError, "Incomplete"):
            linear.parse_ticket(node, "team")

    def test_writer_waits_for_validated_preflight_before_authorizing(self):
        from unittest.mock import Mock
        team = "11111111-1111-4111-8111-111111111111"
        uid = "22222222-2222-4222-8222-222222222222"
        state = {"id": team, "type": "unstarted", "team": {"id": team}}
        label = {"id": uid, "name": "saarang", "team": None}
        mapping = {"data": {"workflowState": state, "issueLabel": label}}
        node = issue(team={"id": team}, id=uid, description="Check names", state=state,
                     labels={"nodes": [label], "pageInfo": {"hasNextPage": False}})
        created = {"data": {"issueCreate": {"success": True, "issue": node}}}
        source = """import io, json, runpy, sys
from unittest.mock import patch
sys.argv = sys.argv[1:]
import os
os.environ["SAARANG_LINEAR_READ_FILE"] = os.environ["SAARANG_LINEAR_WRITE_FILE"] = KEY_FILE
with patch("subprocess.check_output", return_value="private-key"), patch("urllib.request.build_opener") as opener:
    opener.return_value.open.side_effect = [io.BytesIO(json.dumps(item).encode()) for item in RESPONSES]
    runpy.run_path(sys.argv[0], run_name="__main__")
""".replace("RESPONSES", repr([mapping, created]))
        launch = subprocess.Popen
        def worker(args, **kwargs):
            return launch([sys.executable, "-c", source.replace("KEY_FILE", repr(str(self.key_file))), *args[2:]], **kwargs)
        grant = Mock()
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, LINEAR_STATE_ID=team, LINEAR_LABEL_ID=uid,
                        SAARANG_REPOSITORY="owner/project", SAARANG_LINEAR_WRITE="1"), \
                patch.object(subprocess, "Popen", side_effect=worker):
            with patch.object(linear.runtime, "readable", return_value=False):
                with self.assertRaises(linear.PreflightError):
                    linear.write_issue(team, uid, node["title"], node["description"], grant)
                grant.assert_not_called()
            ticket = linear.write_issue(team, uid, node["title"], node["description"], grant)
            self.assertEqual(ticket.id, uid)
            grant.assert_called_once_with()

    def test_writer_distinguishes_preflight_expiry_from_lost_response(self):
        launch = subprocess.Popen
        def worker(args, **kwargs):
            source = """import sys, json
sys.stdout.buffer.write(b"!")
sys.stdout.buffer.flush()
payload = sys.stdin.buffer.read()
assert len(payload) < 32768
assert len(json.loads(payload)[2]) == 3000
print(json.dumps({"preflight": "Expired"}))
"""
            return launch([sys.executable, "-c", source], **kwargs)
        with patch.object(subprocess, "Popen", side_effect=worker):
            with self.assertRaisesRegex(linear.PreflightError, "Expired"):
                linear.write_issue("team", "id", "title", "😀" * 3000, lambda: None)

    def test_comment_writer_requires_an_authorized_grant(self):
        team = "11111111-1111-4111-8111-111111111111"
        identifier = "22222222-2222-4222-8222-222222222222"
        ticket = linear.parse_ticket(issue(team={"id": team}), team)
        comment = {"id": identifier, "body": "Verified", "issue": {"id": ticket.id, "team": {"id": team}}}
        payload = {"data": {"commentCreate": {"success": True, "comment": comment}}, "preflight": "provider data"}
        source = """import io, json, runpy, sys
from unittest.mock import patch
sys.argv = sys.argv[1:]
import os
os.environ["SAARANG_LINEAR_READ_FILE"] = os.environ["SAARANG_LINEAR_WRITE_FILE"] = KEY_FILE
with patch("subprocess.check_output", return_value="test-key"), patch("urllib.request.build_opener") as opener:
    opener.return_value.open.return_value = io.BytesIO(json.dumps(RESPONSE).encode())
    runpy.run_path(sys.argv[0], run_name="__main__")
""".replace("RESPONSE", repr(payload))
        launch = subprocess.Popen
        def worker(args, **kwargs):
            return launch([sys.executable, "-c", source.replace("KEY_FILE", repr(str(self.key_file))), *args[2:]], **kwargs)
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_LINEAR_COMMENTS="1"), \
                patch.object(subprocess, "Popen", side_effect=worker):
            with self.assertRaisesRegex(ValueError, "revoked"):
                def revoke():
                    raise ValueError("revoked")
                linear.verification_comment(ticket, identifier, "Verified", reconcile=False, authorize=revoke)
            linear.verification_comment(ticket, identifier, "Verified", reconcile=False, authorize=lambda: None)

    def test_absence_requires_complete_exact_lookup_including_archived_issues(self):
        with patch.object(linear, "graphql", return_value=page([])) as call:
            self.assertTrue(linear.check_absence("team", "alpha"))
            query, variables, key, timeout = call.call_args.args
            self.assertIn("includeArchived: true", query)
            self.assertIn("id: {eq: $id}", query)
            self.assertEqual(variables, {"team": "team", "id": "alpha"})
            call.return_value = page([{"id": "alpha"}])
            self.assertFalse(linear.check_absence("team", "alpha"))
            for result in (page([], "more"), {"errors": ["failure"], **page([])},
                           {"errors": False, **page([])}, {"data": {"team": None}}):
                call.return_value = result
                with self.assertRaises(linear.IntakeError):
                    linear.check_absence("team", "alpha")

    def test_duplicate_response_fields_are_rejected(self):
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"data": {}, "data": {}}')
            with self.assertRaises(linear.IntakeError):
                linear.check_absence("team", "alpha")

    def test_writer_launch_failure_is_preflight(self):
        with patch("subprocess.Popen", side_effect=PermissionError):
            with self.assertRaises(linear.PreflightError):
                linear.write_issue("team", "id", "title", "description", lambda: None)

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
        self.assertIsNone(tickets[0].description)
        self.assertEqual(self.keychain.call_args.args[0],
                         ["/usr/bin/security", "find-generic-password", "-s", "Saarang Linear", "-a", "api", "-w"])

    def test_refresh_queries_exact_issue_and_checks_eligibility(self):
        for node, count in ((issue(), 1), (issue(state={"type": "started"}), 0)):
            with patch("urllib.request.build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(json.dumps({"data": {"issue": node}}).encode())
                self.assertEqual(len(linear.preview("team", "alpha")), count)
                request = opener.return_value.open.call_args.args[0]
                payload = json.loads(request.data)
                self.assertEqual(payload["variables"], {"id": "alpha"})
                self.assertIn("issue(id: $id)", payload["query"])
        with patch.object(linear, "fetch", return_value={"data": {"issue": issue(id="other")}}):
            with self.assertRaises(linear.IntakeError):
                linear.preview("team", "alpha")
        for missing in (None, issue(team={"id": "other"})):
            with patch.object(linear, "fetch", return_value={"data": {"issue": missing}}):
                self.assertEqual(linear.preview("team", "alpha"), [])

    def test_pagination_deduplication_and_eligibility(self):
        first = page([issue(), issue(id="started", state={"type": "started"}),
                      issue(id="archived", archivedAt="yesterday"),
                      issue(id="unlabeled", labels={"nodes": [], "pageInfo": {"hasNextPage": False}})], "more")
        second = page([issue(), issue(id="beta", identifier="TEST-2", url="https://linear.app/test/issue/TEST-2")])
        with patch.object(linear, "fetch", side_effect=[first, second]) as fetch:
            tickets = linear.preview("team")
        self.assertEqual([t.id for t in tickets], ["alpha", "beta"])
        self.assertEqual([call.args[:2] for call in fetch.call_args_list], [("team", None), ("team", "more")])

    def test_inconsistent_pages_fail_closed(self):
        for second in (page([issue(title="Changed")]), page([], "more"),
                       page([issue(state={"type": "started"})]), page([issue(archivedAt="today")]),
                       page([issue(labels={"nodes": [], "pageInfo": {"hasNextPage": False}})]),
                       page([issue(id="beta", labels={"nodes": [], "pageInfo": {"hasNextPage": True}})]),
                       page([issue(team={"id": "other"})]), page([issue(url="javascript:alert(1)")]),
                       {"errors": [{"message": "private"}]}, {"data": None}):
            with patch.object(linear, "fetch", side_effect=[page([issue()], "more"), second]):
                with self.assertRaises(linear.IntakeError) as failure:
                    linear.preview("team")
                self.assertNotIn("private", str(failure.exception))

    def test_response_cannot_echo_credentials(self):
        for fields in ({"description": "test-key"}, {"url": "https://linear.app/"},
                       {"url": "https://linear.app/test/issue/TEST-999"},
                       {"updatedAt": "not-a-date"}):
            with patch.object(linear, "fetch", return_value=page([issue(**fields)])):
                with self.assertRaises(linear.IntakeError) as failure:
                    linear.preview("team")
                self.assertNotIn("test-key", str(failure.exception))

    @patch.object(linear, "fetch")
    def test_missing_or_invalid_key(self, fetch):
        for value in ("", "private\nheader", "x"*1025):
            self.keychain.return_value = value
            with self.assertRaises(linear.IntakeError):
                linear.preview("team")
        self.keychain.side_effect = subprocess.CalledProcessError(1, "security")
        with self.assertRaises(linear.IntakeError):
            linear.preview("team")
        fetch.assert_not_called()

    def test_preview_deadline_and_exclusion(self):
        with patch.object(linear, "fetch", return_value=page([])), \
                patch.object(linear.time, "monotonic", side_effect=[0, 1, 26]):
            with self.assertRaisesRegex(linear.IntakeError, "timed out"):
                linear.preview("team")
        with linear.preview_lock:
            with self.assertRaisesRegex(linear.IntakeError, "already running"):
                linear.preview("team")
    def test_worker_timeout(self):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("preview", 27)):
            with self.assertRaisesRegex(linear.IntakeError, "timed out"):
                self.worker("team")

    def test_worker_round_trip(self):
        path = linear.__file__
        command = """import io, json, runpy, sys
from unittest.mock import patch
sys.argv = sys.argv[1:]
import os
os.environ["SAARANG_LINEAR_READ_FILE"] = os.environ["SAARANG_LINEAR_WRITE_FILE"] = KEY_FILE
with patch("subprocess.check_output", return_value="private-key"), \
        patch("urllib.request.build_opener") as opener:
    opener.return_value.open.return_value = io.BytesIO(json.dumps(RESPONSE).encode())
    runpy.run_path(sys.argv[0], run_name="__main__")
"""
        # Exercise the actual worker script with simulated Keychain and HTTPS.
        command = command.replace("RESPONSE", repr(page([issue()])))
        run = subprocess.run
        def invoke(args, **kwargs):
            return run([sys.executable, "-c", command.replace("KEY_FILE", repr(str(self.key_file))), path, *args[3:]], **kwargs)
        with patch("subprocess.run", side_effect=invoke):
            self.assertEqual(self.worker("team")[0].identifier, "TEST-1")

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
