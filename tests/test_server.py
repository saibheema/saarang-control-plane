import json
import io
import fcntl
import signal
import sqlite3
import socket
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch, ANY

from saarang import fixture, inbox, linear
from saarang.server import Runner, create_server, serve


class Desktop(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.server = create_server(Path(directory.name) / "demo.sqlite")
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.server.runner.close()

    def request(self, path, data=None, **headers):
        if path == "/power" and data["mode"] != "off" and "generation" not in data:
            data = {**data, "generation": self.server.runner.snapshot()["generation"]}
        headers.setdefault("Authorization", "Bearer " + self.server.token)
        headers["Content-Type"] = "application/json"
        raw = None if data is None else json.dumps(data).encode()
        request = Request(self.server.origin + path, raw, headers)
        with urlopen(request, timeout=4) as response:
            return json.load(response)

    def test_first_launch_reports_overrides_without_saving_them(self):
        path = self.server.runner.store.path.with_name("launch.sqlite")
        with patch.dict("os.environ", {"SAARANG_REPOSITORY": "owner/project"}, clear=True):
            runner = Runner(path, cloud_enabled=True, desktop=True)
            try:
                data = runner.snapshot()
                self.assertEqual(data["overrides"], ["SAARANG_REPOSITORY", "--cloud"])
                self.assertEqual(data["settings"], {})
                self.assertTrue(data["cloud_enabled"])
            finally:
                runner.close()

    def test_saved_workspace_activates_on_next_desktop_launch(self):
        path = self.server.runner.store.path.with_name("settings.sqlite")
        team = "11111111-1111-4111-8111-111111111111"
        settings = {"repository": "Owner/Project", "cloud": True, "team": team, "files": "client.ts",
                    "protected": "", "command": "node verify.js", "image": "", "cases": ""}
        with patch.dict("os.environ", {}, clear=True):
            runner = Runner(path, desktop=True)
            try:
                request = {"settings": settings, "generation": runner.snapshot()["generation"]}
                with self.assertRaises(ValueError):
                    runner.request("/settings", {**request, "settings": {**settings, "token": "private"}})
                for command in ("python3 verify.py --token=sample", "python3 verify.py \ud800",
                                "node verify.js --client_secret=example", "node verify.js --access_token=example",
                                "node verify.js --clientSecret=example", "node verify.js --accessToken=example",
                                'node verify.js "--clientSecret=example"', "node verify.js '--token' sample",
                                "node verify.js --auth=example", "curl -u user:example https://example.org",
                                "curl -H 'Authorization: Basic example' https://example.org",
                                "curl -su user:example https://example.org", "curl --user :example https://example.org",
                                "curl -u 'first last:example' https://example.org",
                                "python3 verify.py --token:example",
                                "python3 verify.py --key=sample", "python3 verify.py lin_api_123456789abcdef"):
                    with self.assertRaises(ValueError):
                        runner.request("/settings", {**request, "settings": {**settings, "command": command}})
                with self.assertRaises(ValueError):
                    runner.request("/settings", {**request, "settings": {**settings, "files": "ghp_1234567890"}})
                result = runner.request("/settings", request)
                self.assertIsNone(result["repository"])
                self.assertFalse(result["cloud_enabled"])
                with self.assertRaises(ValueError):
                    runner.request("/settings", request)
                with self.assertRaises(ValueError):
                    runner.power("on")
                with self.assertRaises(ValueError):
                    runner.request("/settings", {**request, "settings": {**settings, "files": ",,"},
                                                 "generation": runner.snapshot()["generation"]})
            finally:
                runner.close()
            runner = Runner(path, desktop=True)
            try:
                result = runner.snapshot()
                self.assertEqual(result["mode"], "off")
                self.assertEqual(result["repository"], "owner/project")
                self.assertTrue(result["cloud_enabled"])
                self.assertTrue(result["linear_configured"])
                self.assertFalse(result["publishing_enabled"])
                self.assertEqual(result["settings"]["files"], "client.ts")
            finally:
                runner.close()

    def test_invalid_stored_settings_are_repairable_while_off(self):
        path = self.server.runner.store.path.with_name("invalid.sqlite")
        store = type(self.server.runner.store)(path)
        for malformed in (json.dumps({"command": "\ud800"}), "{", "null", "[]", "{}"):
            with store.transaction() as db:
                db.execute("INSERT OR REPLACE INTO workspace VALUES (1,?)", (malformed,))
            runner = Runner(path, desktop=True)
            try:
                data = runner.snapshot()
                self.assertTrue(data["restart_required"])
                self.assertEqual(data["mode"], "off")
                self.assertEqual(data["settings"], {})
                with self.assertRaises(ValueError):
                    runner.power("on")
            finally:
                runner.close()

    def test_workspace_repair_preserves_pending_linear_binding(self):
        path = self.server.runner.store.path.with_name("repair.sqlite")
        team = "11111111-1111-4111-8111-111111111111"
        issue_id = "22222222-2222-4222-8222-222222222222"
        settings = {"repository": "owner/project", "cloud": False, "team": team, "files": "",
                    "protected": "", "command": "", "image": "", "cases": ""}
        def lost(*args):
            args[-1]()
            raise linear.IntakeError("Lost response")
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project",
                        SAARANG_LINEAR_WRITE="1", LINEAR_STATE_ID=team, LINEAR_LABEL_ID=issue_id), \
                patch.object(linear, "write_issue", side_effect=lost):
            store = type(self.server.runner.store)(path)
            with self.assertRaises(linear.IntakeError):
                store.create_linear(issue_id, "Update labels", "Trim whitespace")
            with store.transaction() as db:
                db.execute("INSERT INTO workspace VALUES (1,?)", ("{",))
        with patch.dict("os.environ", {}, clear=True):
            runner = Runner(path, desktop=True)
            try:
                generation = runner.snapshot()["generation"]
                with self.assertRaises(ValueError):
                    runner.request("/settings", {"settings": {**settings, "repository": "owner/other"},
                                                 "generation": generation})
                result = runner.request("/settings", {"settings": settings, "generation": generation})
                self.assertTrue(result["restart_required"])
                self.assertEqual(result["pending_creations"], [issue_id])
            finally:
                runner.close()
            runner = Runner(path, desktop=True)
            try:
                self.assertFalse(runner.restart_required)
                with patch.object(linear, "run_preview", return_value=True):
                    runner.store.acknowledge_creation(issue_id)
                self.assertFalse(runner.snapshot()["pending_creations"])
            finally:
                runner.close()

    def test_slow_settings_validation_cannot_block_off(self):
        runner = self.server.runner
        runner.desktop = True
        started, resume = threading.Event(), threading.Event()
        def validate(values):
            started.set()
            resume.wait(3)
            return values
        def submit():
            with self.assertRaises(HTTPError) as error:
                self.request("/settings", {"settings": {}, "generation": generation})
            self.assertEqual(error.exception.code, 409)
        generation = runner.snapshot()["generation"]
        with patch("saarang.workspace.validate", side_effect=validate):
            thread = threading.Thread(target=submit)
            thread.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(self.request("/power", {"mode": "off"})["mode"], "off")
                self.assertTrue(thread.is_alive())
            finally:
                resume.set()
                thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertFalse(runner.snapshot()["settings"])

    def test_repository_probe_is_authenticated_and_read_only(self):
        with patch("saarang.project.github", return_value={"full_name": "owner/project", "archived": False,
                                                          "default_branch": "main"}) as github:
            with self.assertRaises(HTTPError):
                self.request("/repository/check", {"repository": "owner/project"}, Authorization="Bearer bad")
            with self.assertRaises(HTTPError):
                self.request("/repository/check", {"repository": "owner/project/../../other"})
            github.assert_not_called()
            result = self.request("/repository/check", {"repository": "Owner/Project"})
            self.assertEqual(result, {"repository": "owner/project", "branch": "main"})
            self.assertEqual(github.call_args.args[0], "repos/owner/project")
            self.assertFalse(self.server.runner.snapshot()["jobs"])

    def test_loopback_binding_does_not_require_dns(self):
        path = self.server.runner.store.path.with_name("independent.sqlite")
        with patch("socket.getfqdn", side_effect=AssertionError("Unexpected DNS lookup")):
            with create_server(path) as server:
                server.runner.close()

    def test_private_controls(self):
        for headers in ({"Authorization": ""}, {"Origin": "https://other.example"},
                        {"Host": "other.example"}):
            with self.assertRaises(HTTPError) as failure:
                self.request("/power", {"mode": "on"}, **headers)
            self.assertEqual(failure.exception.code, 403)
        self.assertEqual(self.request("/snapshot")["mode"], "off")
        for path in ("/file", "/act", "/snapshot"):
            with self.assertRaises(HTTPError) as failure:
                self.request(path, None if path == "/snapshot" else {}, Authorization="Bearer bad")
            self.assertEqual(failure.exception.code, 403)

    def test_create_issue_recovers_lost_response_once_after_restart(self):
        team = "11111111-1111-4111-8111-111111111111"
        uid = "22222222-2222-4222-8222-222222222222"
        data = {"id": uid, "title": "Fix names", "description": "Trim whitespace"}
        ticket = linear.Ticket(team, uid, "TEST-2", data["title"], data["description"],
                               "https://linear.app/test/issue/TEST-2", "2026-12-01T12:00:00Z", team, uid)
        store = self.server.runner.store
        def lose_response(team, uid, title, description, authorize):
            authorize()
            raise linear.IntakeError("Response lost")
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, LINEAR_STATE_ID=team, LINEAR_LABEL_ID=uid,
                        SAARANG_REPOSITORY="owner/project", SAARANG_LINEAR_WRITE="0"), \
                patch.object(linear, "write_issue", side_effect=lose_response) as write, \
                patch.object(linear, "read_current", return_value=replace(ticket, title="Other")) as read:
            with self.assertRaises(HTTPError):
                self.request("/linear/create", data)
            write.assert_not_called()
            with patch.dict("os.environ", SAARANG_LINEAR_WRITE="1"):
                with self.assertRaises(HTTPError):
                    self.request("/linear/create", data, Authorization="Bearer bad")
                with self.assertRaises(HTTPError) as lost:
                    self.request("/linear/create", data)
                self.assertEqual(lost.exception.code, 502)
                self.assertEqual(store.snapshot()["pending_creations"], [uid])
                with self.assertRaises(HTTPError) as duplicate:
                    self.request("/linear/create", {**data, "id": team})
                self.assertEqual(duplicate.exception.code, 409)
                with self.assertRaises(HTTPError):
                    self.request("/linear/create", {**data, "title": "Other"})
                with self.assertRaises(HTTPError):
                    self.request("/linear/recover", {"id": uid})
                self.assertFalse(store.snapshot()["jobs"])
                read.return_value = replace(ticket, label_id=team)
                with self.assertRaises(HTTPError):
                    self.request("/linear/recover", {"id": uid})
                read.return_value = ticket
                reopened = type(store)(store.path)
                job = reopened.recover_creation(uid)
                self.assertEqual(self.request("/linear/create", data)["job"], job)
                self.assertEqual(self.request("/linear/create", {**data, "id": team})["job"], job)
                result = self.request("/linear/recover", {"id": uid})["snapshot"]
                self.assertEqual(result["mode"], "off")
                self.assertEqual(result["pending_creations"], [])
                self.assertEqual([item["state"] for item in result["jobs"]], ["queued"])
                write.assert_called_once_with(team, uid, data["title"], data["description"], ANY)

    def test_confirm_missing_creation_requires_explicit_retry(self):
        self.check_creation_retry(late=False)

    def test_late_creation_is_adopted_without_another_mutation(self):
        self.check_creation_retry(late=True)

    def check_creation_retry(self, late):
        team = "11111111-1111-4111-8111-111111111111"
        uid = "22222222-2222-4222-8222-222222222222"
        data = {"id": uid, "title": "Fix names", "description": "Trim whitespace"}
        ticket = linear.Ticket(team, uid, "TEST-2", data["title"], data["description"],
                               "https://linear.app/test/issue/TEST-2", "2026-12-01T12:00:00Z", team, uid)
        def fail_after_grant(*args):
            args[-1]()
            raise linear.IntakeError("No response")
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, LINEAR_STATE_ID=team, LINEAR_LABEL_ID=uid,
                        SAARANG_REPOSITORY="owner/project", SAARANG_LINEAR_WRITE="1"), \
                patch.object(linear, "write_issue", side_effect=fail_after_grant) as writer, \
                patch.object(linear, "run_preview", return_value=False) as read:
            with self.assertRaises(HTTPError):
                self.request("/linear/create", data)
            with self.assertRaises(HTTPError):
                self.request("/linear/acknowledge", {"id": uid})
            with self.assertRaises(HTTPError):
                self.request("/linear/acknowledge", {"id": uid}, Authorization="Bearer bad")
            read.return_value = True
            result = self.request("/linear/acknowledge", {"id": uid})["snapshot"]
            self.assertEqual(result["pending_creations"], [])
            self.assertFalse(result["jobs"])
            self.assertEqual(writer.call_count, 1)
            read.assert_called_with(team, uid, absence=True)
            def create(*args):
                args[-1]()
                return ticket
            writer.side_effect = create
            with self.assertRaises(HTTPError):
                self.request("/linear/create", data)
            retry = {**data, "id": team, "retries": result["linear_retries"]}
            read.return_value = False
            if late:
                with patch.object(linear, "read_current", return_value=ticket) as current:
                    result = self.request("/linear/create", retry)
                    current.assert_called_once_with(uid)
                    self.assertEqual(result["job"], 1)
                    self.assertFalse(result["snapshot"]["linear_retries"])
                    self.assertEqual(writer.call_count, 1)
                return
            with self.assertRaises(HTTPError):
                self.request("/linear/create", retry)
            read.return_value = True
            self.assertEqual(self.request("/linear/create", retry)["job"], 1)
            self.assertEqual(writer.call_args.args[1], uid)
            self.assertEqual(writer.call_count, 2)

    def test_retry_checks_for_late_issue_after_writer_preflight(self):
        team = "11111111-1111-4111-8111-111111111111"
        uid = "22222222-2222-4222-8222-222222222222"
        ticket = linear.Ticket(team, uid, "TEST-2", "Fix names", "Trim whitespace",
                               "https://linear.app/test/issue/TEST-2", "2026-12-01T12:00:00Z", team, uid)
        store = self.server.runner.store
        def writer(*args):
            if args[-1]() is False:
                return None
            raise linear.IntakeError("Lost response")
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, LINEAR_STATE_ID=team, LINEAR_LABEL_ID=uid,
                        SAARANG_REPOSITORY="owner/project", SAARANG_LINEAR_WRITE="1"), \
                patch.object(linear, "write_issue", side_effect=writer), \
                patch.object(linear, "run_preview", side_effect=[True, True, False]), \
                patch.object(linear, "read_current", return_value=ticket):
            with self.assertRaises(linear.IntakeError):
                store.create_linear(uid, ticket.title, ticket.description)
            store.acknowledge_creation(uid)
            retries = store.snapshot()["linear_retries"]
            self.assertEqual(list(store.snapshot()["linear_retry_ids"].values()), [uid])
            with self.assertRaises(ValueError):
                store.create_linear(team, "Other issue", ticket.description, retries=retries)
            with self.assertRaises(ValueError):
                store.create_linear(team, "Other issue", "\ud800")
            self.assertEqual(store.create_linear(uid, ticket.title, ticket.description, retries=retries), 1)
            self.assertFalse(store.snapshot()["linear_retries"])

    def test_shutdown_fences_delayed_linear_grant(self):
        team = "11111111-1111-4111-8111-111111111111"
        uid = "22222222-2222-4222-8222-222222222222"
        runner = self.server.runner
        ready = threading.Event()
        def delayed(*args):
            ready.set()
            self.assertTrue(runner.closed.wait(2))
            args[-1]()
            self.fail("Late mutation authorized")
        def submit():
            with self.assertRaises(HTTPError) as failure:
                self.request("/linear/create", {"id": uid, "title": "Labels", "description": "Trim"})
            self.assertEqual(failure.exception.code, 409)
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, LINEAR_STATE_ID=team, LINEAR_LABEL_ID=uid,
                        SAARANG_REPOSITORY="owner/project", SAARANG_LINEAR_WRITE="1"), \
                patch.object(linear, "write_issue", side_effect=delayed):
            thread = threading.Thread(target=submit)
            thread.start()
            self.assertTrue(ready.wait(2))
            runner.close()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertFalse(runner.store.snapshot()["pending_creations"])
            self.assertTrue(runner.owner.closed)

    def test_preflight_retry_and_atomic_creation(self):
        team = "11111111-1111-4111-8111-111111111111"
        uid = "22222222-2222-4222-8222-222222222222"
        ticket = linear.Ticket(team, uid, "TEST-2", "Fix names", "Trim whitespace",
                               "https://linear.app/test/issue/TEST-2", "2026-12-01T12:00:00Z", team, uid)
        store = self.server.runner.store
        def create(team, uid, title, description, authorize):
            authorize()
            return ticket
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, LINEAR_STATE_ID=team, LINEAR_LABEL_ID=uid,
                        SAARANG_REPOSITORY="owner/project", SAARANG_LINEAR_WRITE="1"), \
                patch.object(linear, "write_issue", side_effect=linear.PreflightError("No key")) as write, \
                patch.object(linear, "read_current", return_value=ticket):
            with self.assertRaises(linear.PreflightError):
                store.create_linear(uid, ticket.title, ticket.description)
            self.assertEqual(store.snapshot()["pending_creations"], [])
            write.side_effect = SystemExit("Interrupted before launch")
            with self.assertRaises(SystemExit):
                store.create_linear(uid, ticket.title, ticket.description)
            store = type(store)(store.path)
            write.side_effect = create
            with store.transaction() as db:
                db.execute("""CREATE TRIGGER interrupt BEFORE UPDATE OF job ON linear_creations
                              BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                store.create_linear(uid, ticket.title, ticket.description)
            self.assertFalse(store.snapshot()["jobs"])
            with store.transaction() as db:
                db.execute("DROP TRIGGER interrupt")
            self.assertEqual(store.recover_creation(uid), 1)
            self.assertEqual(store.snapshot()["pending_creations"], [])

    def test_sync_inbox_queues_once_while_off_and_holds_ineligible_jobs(self):
        team = "11111111-1111-4111-8111-111111111111"
        issue = "22222222-2222-4222-8222-222222222222"
        item = {"issue": issue, "receipt": "33333333-3333-4333-8333-333333333333"}
        batch = {"team": team, "repository": "owner/project", "items": [item]}
        ticket = linear.Ticket(team, issue, "TEST-1", "Fix labels", "Trim whitespace",
                               "https://linear.app/test/issue/TEST-1", "2026-12-01T12:00:00Z")
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project",
                        SAARANG_INTAKE_URL="https://control.example.org"), \
                patch.object(inbox, "request", return_value=batch) as exchange, \
                patch.object(linear, "read_current", return_value=ticket) as current, \
                patch.object(linear, "run_preview", return_value=[ticket]) as read:
            with self.assertRaises(HTTPError):
                self.request("/linear/sync", {}, Authorization="Bearer invalid")
            exchange.assert_not_called()
            result = self.request("/linear/sync", {})
            self.assertEqual(result["snapshot"]["mode"], "off")
            self.assertEqual(result["synced"], 1)
            exchange.assert_called_with(ANY, item)
            result = self.request("/linear/sync", {})
            self.assertEqual(len(result["snapshot"]["jobs"]), 1)
            self.assertEqual(result["snapshot"]["jobs"][0]["revision"], 1)
            read.return_value = []
            result = self.request("/linear/sync", {})
            self.assertEqual(result["snapshot"]["jobs"][0]["state"], "queued")
            current.return_value = None
            result = self.request("/linear/sync", {})
            self.assertEqual(result["snapshot"]["jobs"][0]["state"], "held")
            self.assertEqual(result["synced"], 0)
            item["receipt"] = "44444444-4444-4444-8444-444444444444"
            result = self.request("/linear/sync", {})
            self.assertEqual(result["snapshot"]["jobs"][0]["state"], "held")
            exchange.assert_called_with(ANY, item)
            exchange.return_value = {**batch, "repository": "owner/other"}
            exchange.reset_mock()
            with self.assertRaises(HTTPError):
                self.request("/linear/sync", {})
            self.assertEqual(exchange.call_count, 1)

    def test_superseded_worker_cannot_hold_newer_revision(self):
        team = "11111111-1111-4111-8111-111111111111"
        ticket = linear.Ticket(team, "22222222-2222-4222-8222-222222222222", "TEST-1", "Fix labels",
                               "Trim whitespace", "https://linear.app/test/issue/TEST-1", "2026-12-01T12:00:00Z")
        store = type(self.server.runner.store)(self.server.runner.store.path.with_name("superseded.sqlite"))
        def supersede(*args):
            newer = replace(ticket, updated_at="2026-12-01T13:00:00Z", description="New requirement")
            store.import_linear(newer, "owner/project")
            return None
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project",
                        SAARANG_INTAKE_URL="https://control.example.org"), \
                patch.object(linear, "read_current", side_effect=supersede):
            store.import_linear(ticket, "owner/project")
            generation = store.power("on")
            self.assertFalse(store.run_claim(store.claim(generation, "repository")))
            current = store.snapshot()["jobs"][0]
            self.assertEqual((current["revision"], current["state"]), (2, "queued"))
            self.assertTrue(store.claim(generation, "repository"))

    def test_inbox_retries_committed_acknowledgement_before_next_preview_after_restart(self):
        team = "11111111-1111-4111-8111-111111111111"
        item = {"issue": "22222222-2222-4222-8222-222222222222", "receipt": team}
        batch = {"team": team, "repository": "owner/project", "items": [item]}
        store = self.server.runner.store
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project",
                        SAARANG_INTAKE_URL="https://control.example.org"), \
                patch.object(inbox, "request", side_effect=[batch, linear.IntakeError("Lost response")]), \
                patch.object(linear, "run_preview", return_value=[]), \
                patch.object(linear, "read_current", return_value=None):
            with self.assertRaises(linear.IntakeError):
                inbox.sync(store, lambda: True, (store.sync_epoch, time.monotonic() + 50, False))
            reopened = type(store)(store.path)
            with patch.object(inbox, "request", side_effect=[None, {**batch, "items": []}]) as exchange:
                inbox.sync(reopened, lambda: True, (reopened.sync_epoch, time.monotonic() + 50, False))
                self.assertEqual(exchange.call_args_list[0].args[1], item)
            with reopened.transaction() as db:
                self.assertFalse(db.execute("SELECT * FROM inbox_acknowledgements").fetchall())

    def test_inbox_reserves_time_for_receipts_after_slow_lookup(self):
        team = "11111111-1111-4111-8111-111111111111"
        items = [{"issue": f"22222222-2222-4222-8222-22222222222{i}", "receipt": team} for i in (1, 2)]
        batch = {"team": team, "repository": "owner/project", "items": items}
        store = self.server.runner.store
        clock = [0]
        def slow_lookup(*args):
            clock[0] = 36
            return None
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project",
                        SAARANG_INTAKE_URL="https://control.example.org"), \
                patch.object(inbox, "request", return_value=batch) as exchange, \
                patch.object(linear, "run_preview", return_value=[]), \
                patch.object(linear, "read_current", side_effect=slow_lookup), \
                patch.object(inbox.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(ValueError, "partially synced"):
                inbox.sync(store, lambda: True, (store.sync_epoch, 50, False))
            self.assertEqual(exchange.call_count, 2)
            exchange.assert_called_with(ANY, items[0])

    def test_power_change_invalidates_delayed_inbox_sync(self):
        team = "11111111-1111-4111-8111-111111111111"
        ticket = linear.Ticket(team, "22222222-2222-4222-8222-222222222222", "TEST-1", "Fix labels",
                               "Trim whitespace", "https://linear.app/test/issue/TEST-1", "2026-12-01T12:00:00Z")
        runner = self.server.runner
        def delayed(*args, **kwargs):
            runner.power("off")
            return [ticket]
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project",
                        SAARANG_INTAKE_URL="https://control.example.org"), \
                patch.object(inbox, "request", return_value={"team": team, "repository": "owner/project", "items": []}), \
                patch.object(linear, "run_preview", side_effect=delayed):
            with self.assertRaises(HTTPError):
                self.request("/linear/sync", {})
            self.assertFalse(runner.snapshot()["jobs"])

    def test_polling_revokes_active_claim_after_missed_removal(self):
        team = "11111111-1111-4111-8111-111111111111"
        ticket = linear.Ticket(team, "22222222-2222-4222-8222-222222222222", "TEST-1", "Fix labels",
                               "Trim whitespace", "https://linear.app/test/issue/TEST-1", "2026-12-01T12:00:00Z")
        batch = {"team": team, "repository": "owner/project", "items": []}
        entered, release = threading.Event(), threading.Event()
        def plan(ticket, repository, active, fd, reserve):
            entered.set()
            release.wait(3)
            return {"question": "Waiting"}
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project",
                        SAARANG_INTAKE_URL="https://control.example.org"), \
                patch.object(inbox, "request", return_value=batch), \
                patch.object(linear, "run_preview", return_value=[ticket]) as preview, \
                patch.object(linear, "read_current", return_value=ticket), \
                patch.object(inbox.project, "plan", side_effect=plan):
            runner = Runner(self.server.runner.store.path.with_name("poll.sqlite"))
            try:
                runner.power("on")
                self.assertTrue(entered.wait(3))
                preview.return_value = []
                linear.read_current.return_value = None
                runner.sync_wake.set()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and runner.snapshot()["jobs"][0]["state"] != "held":
                    time.sleep(0.01)
                self.assertEqual(runner.snapshot()["jobs"][0]["state"], "held")
                release.set()
                self.assertTrue(runner.idle.wait(2))
                self.assertEqual(runner.snapshot()["jobs"][0]["state"], "held")
            finally:
                release.set()
                runner.close()

    def test_unavailable_preview_leaves_notification_pending(self):
        team = "11111111-1111-4111-8111-111111111111"
        item = {"issue": team, "receipt": "22222222-2222-4222-8222-222222222222"}
        batch = {"team": team, "repository": "owner/project", "items": [item]}
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project",
                        SAARANG_INTAKE_URL="https://control.example.org"), \
                patch.object(inbox, "request", return_value=batch) as exchange, \
                patch.object(linear, "run_preview", side_effect=linear.IntakeError("Unavailable")):
            with self.assertRaises(HTTPError):
                self.request("/linear/sync", {})
            self.assertEqual(exchange.call_count, 1)
            self.assertFalse(self.server.runner.snapshot()["jobs"])

    def test_linear_preview_is_private_and_does_not_enqueue(self):
        ticket = linear.Ticket("11111111-1111-4111-8111-111111111111", "id", "TEST-1", "Fix labels", "Description",
                               "https://linear.app/test/issue/TEST-1", "2026-12-01T12:00:00Z")
        node = {"id": ticket.id, "identifier": ticket.identifier, "title": ticket.title,
                "description": ticket.description, "url": ticket.url, "updatedAt": ticket.updated_at,
                "team": {"id": ticket.team}, "archivedAt": None, "state": {"type": "unstarted"},
                "labels": {"nodes": [{"name": "saarang"}], "pageInfo": {"hasNextPage": False}}}
        issues = {"nodes": [node], "pageInfo": {"hasNextPage": False}}
        response = {"data": {"team": {"id": ticket.team, "issues": issues}}}
        with patch.dict("os.environ", LINEAR_TEAM_ID=ticket.team), \
                patch.object(linear, "run_preview", linear.read_issues), \
                patch.object(linear, "api_key", return_value="private-key"), \
                patch("urllib.request.build_opener") as opener:
            for headers in ({"Authorization": ""}, {"Authorization": "Bearer bad"},
                            {"Origin": "https://other.example"}, {"Host": "other"}):
                with self.assertRaises(HTTPError) as denied:
                    self.request("/linear/preview", {}, **headers)
                self.assertEqual(denied.exception.code, 403)
            opener.assert_not_called()
            opener.return_value.open.return_value = io.BytesIO(json.dumps(response).encode())
            result = self.request("/linear/preview", {"team": "other"})
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(json.loads(request.data)["variables"]["team"], ticket.team)
            self.assertEqual(request.get_header("Authorization"), "private-key")
            self.assertEqual(result["tickets"], [{**vars(ticket), "fingerprint": ticket.fingerprint()}])
            self.assertNotIn("private-key", json.dumps(result))
            opener.return_value.open.side_effect = OSError("private-key")
            with self.assertRaises(HTTPError) as failure:
                self.request("/linear/preview", {})
            self.assertNotIn(b"private-key", failure.exception.read())
            snapshot = self.request("/snapshot")
            self.assertEqual(snapshot["jobs"], [])
            self.assertEqual(snapshot["mode"], "off")
            self.assertNotIn("private-key", json.dumps(snapshot))

    def test_import_rechecks_provider_and_deduplicates_across_restarts(self):
        team = "11111111-1111-4111-8111-111111111111"
        ticket = linear.Ticket(team, "alpha", "TEST-1", fixture.TASK, None,
                               "https://linear.app/test/issue/TEST-1", "2026-12-01T12:00:00Z")
        data = {"repository": "owner/project", "id": ticket.id, "fingerprint": ticket.fingerprint()}
        store = self.server.runner.store
        with patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project"), \
                patch.object(linear, "read_current", return_value=ticket) as current:
            with self.assertRaises(HTTPError) as denied:
                self.request("/linear/import", data, Authorization="Bearer bad")
            self.assertEqual(denied.exception.code, 403)
            current.assert_not_called()
            for invalid in ({"repository": "other/project"}, {"fingerprint": "stale"}):
                with self.assertRaises(HTTPError) as conflict:
                    self.request("/linear/import", {**data, **invalid})
                self.assertEqual(conflict.exception.code, 409)
            self.assertEqual(store.snapshot()["jobs"], [])
            self.assertEqual(self.request("/linear/import", data), self.request("/linear/import", data))
            reopened = type(store)(store.path)
            self.assertEqual(reopened.import_linear(ticket, "owner/project"), 1)
            job = reopened.snapshot()["jobs"][0]
            self.assertEqual((job["state"], job["revision"], job["executor"]), ("queued", 1, "repository"))
            self.assertEqual(job["linear"], vars(ticket))
            amended = replace(ticket, description="Add tests", updated_at="2026-12-01T13:00:00Z")
            current.return_value = amended
            with self.assertRaises(HTTPError):
                self.request("/linear/import", data)
            self.request("/linear/import", {**data, "fingerprint": amended.fingerprint()})
            self.assertEqual(reopened.snapshot()["jobs"][0]["revision"], 2)
            current.return_value = None
            with patch.object(fixture, "plan") as demo:
                reopened.run_claim(reopened.claim(reopened.power("on"), "repository"))
                demo.assert_not_called()
            self.assertEqual(reopened.snapshot()["jobs"][0]["state"], "failed")
            self.assertIn("no longer eligible", reopened.snapshot()["jobs"][0]["plan"]["error"])
            reopened.power("off")

    def test_invalid_linear_configuration_is_private(self):
        with patch.dict("os.environ", LINEAR_TEAM_ID="lin_api_mock_secret"):
            snapshot = self.request("/snapshot")
            self.assertFalse(snapshot["linear_configured"])
            self.assertNotIn("lin_api_mock_secret", json.dumps(snapshot))
            with self.assertRaises(HTTPError) as failure:
                self.request("/linear/preview", {})
            self.assertEqual(failure.exception.code, 400)

    def test_off_during_linear_preview(self):
        entered, release = threading.Event(), threading.Event()
        def pending(team):
            entered.set()
            release.wait(4)
            return []
        self.request("/power", {"mode": "on"})
        with patch.dict("os.environ", LINEAR_TEAM_ID="11111111-1111-4111-8111-111111111111"), \
                patch.object(linear, "preview", pending):
            worker = threading.Thread(target=self.request, args=("/linear/preview", {}))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.request("/power", {"mode": "off"})["mode"], "off")
                self.assertTrue(worker.is_alive())
            finally:
                release.set()
                worker.join(5)

    def test_duplicate_file_request(self):
        payload = {"task": fixture.TASK, "ticket": "ABC-1", "delivery": "request-1"}
        self.request("/file", payload)
        self.assertEqual(len(self.request("/file", payload)["jobs"]), 1)

    def test_assets(self):
        for path in ("/", "/app.js", "/app.css"):
            with urlopen(self.server.origin + path, timeout=4) as response:
                self.assertTrue(response.read())

    def test_single_runner(self):
        with self.assertRaises(RuntimeError):
            create_server(self.server.runner.store.path)

    def test_off_fences_stale_on(self):
        generation = self.request("/snapshot")["generation"]
        self.request("/power", {"mode": "off"})
        with self.assertRaises(HTTPError):
            self.request("/power", {"mode": "on", "generation": generation})
        self.assertEqual(self.request("/snapshot")["mode"], "off")
        with self.assertRaises(HTTPError):
            self.request("/power", {"mode": "on", "generation": None})

    def test_off_lock_timeout(self):
        runner = self.server.runner
        with patch.object(runner, "wait_worker", side_effect=RuntimeError("Busy")):
            with self.assertRaises(HTTPError):
                self.request("/power", {"mode": "off"})
            self.assertEqual(self.request("/snapshot")["mode"], "stopping")
        self.request("/power", {"mode": "off"})
        self.assertEqual(self.request("/snapshot")["mode"], "off")

    def test_offline_rejects_cloud(self):
        with self.assertRaises(HTTPError):
            self.request("/file", {"task": fixture.TASK, "executor": "cloud"})
        self.assertEqual(self.request("/snapshot")["jobs"], [])

    def test_incomplete_body_denied(self):
        payload = b'{"mode":"on","generation":1}'
        with socket.create_connection(self.server.server_address) as connection:
            headers = (f"POST /power HTTP/1.1\r\nHost: {self.server.host}\r\n"
                       f"Authorization: Bearer {self.server.token}\r\n"
                       f"Content-Type: application/json\r\nContent-Length: {len(payload)+1}\r\n\r\n")
            connection.sendall(headers.encode() + payload)
            connection.shutdown(socket.SHUT_WR)
            self.assertIn(b"400", connection.recv(1024))
        self.assertEqual(self.request("/snapshot")["mode"], "off")

    def test_startup_uses_one_recovery_deadline_and_releases_owner_on_failure(self):
        from saarang import project
        path = self.server.runner.store.path.with_name("startup.sqlite")
        store = type(self.server.runner.store)(path)
        name = "saarang-" + "a"*32
        store.track_worker(name, True, {"container": "b"*64})
        budgets = []
        def cleanup(*args):
            budgets.append(project.recovery_deadline.get())
            if len(budgets) == 2:
                with patch.object(project.time, "monotonic", return_value=budgets[0]):
                    project.docker_timeout(5)
        with patch.object(project, "cleanup", side_effect=cleanup):
            with self.assertRaisesRegex(project.PlanningError, "deadline"):
                Runner(path)
        self.assertEqual(len(budgets), 2)
        self.assertEqual(budgets[0], budgets[1])
        self.assertIsNone(project.recovery_deadline.get())
        self.assertEqual(store.pending_workers(), [name])
        store.track_worker(name, False)
        Runner(path).close()

    def test_relaunch_waits_for_orphan(self):
        path = self.server.runner.store.path.with_name("recovery.sqlite")
        ready = threading.Event()
        def launch():
            runner = Runner(path)
            ready.set()
            runner.close()
        with path.with_name(path.name + ".worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            thread = threading.Thread(target=launch)
            thread.start()
            self.assertFalse(ready.wait(0.15))
        self.assertTrue(ready.wait(2))
        thread.join()

    def test_unready_publication_returns_conflict(self):
        team = "11111111-1111-4111-8111-111111111111"
        ticket = linear.Ticket(team, "alpha", "TEST-1", "Fix labels", "",
                               "https://linear.app/test/issue/TEST-1", "2026-12-01T12:00:00Z")
        with patch.dict("os.environ", SAARANG_PUBLISH="1", SAARANG_GITHUB_BOT="saarang[bot]",
                        LINEAR_TEAM_ID=team, SAARANG_REPOSITORY="owner/project",
                        SAARANG_PLAN_FILES="labels.py", SAARANG_TEST_COMMAND="python3 -m unittest"), \
                patch.object(linear, "read_current", return_value=ticket) as read:
            store = self.server.runner.store
            store.import_linear(ticket, "owner/project")
            store.run_claim(store.claim(store.power("on"), "repository"))
            job = store.snapshot()["jobs"][0]
            self.assertEqual(job["state"], "blocked")
            read.reset_mock()
            for action, message in [("publish", "verified Linear candidate"), ("continue_draft", "pending draft")]:
                with self.assertRaises(HTTPError) as error:
                    self.request("/act", {"action": action, "id": job["id"], "approval": job["approval"]})
                self.assertEqual(error.exception.code, 409)
                self.assertIn(message, error.exception.read().decode())
            read.assert_not_called()

    def test_new_delivery_preserves_takeover(self):
        task = {"task": fixture.TASK, "ticket": "ABC-1"}
        job = self.request("/file", task)["jobs"][0]
        self.request("/act", {"action": "takeover", "id": job["id"], "approval": job["approval"]})
        self.request("/power", {"mode": "on"})
        revised = self.request("/file", {**task, "revision": 2})["jobs"][0]
        self.assertEqual(revised["state"], "held")
        self.assertNotEqual(job["approval"], revised["approval"])

    def test_failed_off_revokes_generation(self):
        runner = self.server.runner
        self.request("/power", {"mode": "on"})
        with patch.object(runner.store, "power", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(HTTPError):
                self.request("/power", {"mode": "off"})
            self.assertIsNone(runner.generation)
            self.assertFalse(runner.store.heartbeat(0))
        self.request("/file", {"task": fixture.TASK})
        for _ in range(20):
            result = self.request("/snapshot")
            if result["mode"] == "off":
                self.assertEqual(result["jobs"][0]["state"], "queued")
                return
            threading.Event().wait(0.1)
        self.fail("Off was not retried")

    def test_failed_off_blocks_publication(self):
        runner = self.server.runner
        store = runner.store
        generation = store.power("on")
        job_id = store.file(fixture.TASK)
        fixture.advance(store, generation)
        store.act(job_id, "approve", store.snapshot()["jobs"][0]["approval"])
        fixture.advance(store, generation)
        approval = store.snapshot()["jobs"][0]["approval"]
        with patch.object(store, "power", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                runner.power("off")
            with self.assertRaises(ValueError):
                store.act(job_id, "approve", approval)

    def test_expiry_reports_stopping_until_idle(self):
        runner = self.server.runner
        runner.idle.clear()
        try:
            runner.store.power("on")
            with patch("saarang.store.lease_time", return_value=10**12):
                self.assertEqual(runner.snapshot()["mode"], "stopping")
        finally:
            runner.idle.set()
        self.assertEqual(runner.snapshot()["mode"], "off")

    def test_close_on_database_failure(self):
        runner = self.server.runner
        with patch.object(runner, "shutdown_timeout", 0.2), \
                patch.object(runner.store, "power", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                runner.close()
        self.assertFalse(runner.thread.is_alive())
        self.assertTrue(runner.owner.closed)

    def test_partial_request_times_out(self):
        self.request("/power", {"mode": "on"})
        with socket.create_connection(self.server.server_address) as connection:
            connection.sendall(b"GET / HTTP/1.1\r\n")
            self.assertEqual(self.request("/power", {"mode": "off"})["mode"], "off")

    def test_slow_connection_cannot_block_off(self):
        self.request("/power", {"mode": "on"})
        with socket.create_connection(self.server.server_address) as connection:
            connection.sendall(b"GET / HTTP/1.1\r\nX-Test: ")
            stopped = threading.Event()
            def drip():
                while not stopped.wait(0.2):
                    try:
                        connection.sendall(b"x")
                    except OSError:
                        return
            thread = threading.Thread(target=drip)
            thread.start()
            try:
                self.assertEqual(self.request("/power", {"mode": "off"})["mode"], "off")
            finally:
                stopped.set()
                thread.join()

    def test_backlog_cannot_block_off(self):
        from contextlib import ExitStack
        self.request("/power", {"mode": "on"})
        with ExitStack() as sockets:
            for _ in range(8):
                connection = sockets.enter_context(socket.create_connection(self.server.server_address))
                connection.sendall(b"GET / HTTP/1.1\r\n")
            self.assertEqual(self.request("/power", {"mode": "off"})["mode"], "off")

    def test_quit_during_startup(self):
        previous = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        path = self.server.runner.store.path.with_name("startup.sqlite")
        with patch("builtins.print", side_effect=lambda *a, **kw: signal.raise_signal(signal.SIGTERM)):
            serve(path)
        replacement = Runner(path)
        replacement.close()

    def test_transient_database_error(self):
        runner = self.server.runner
        failed = threading.Event()
        def busy(_):
            failed.set()
            raise sqlite3.OperationalError("database is locked")
        with patch.object(runner.store, "heartbeat", side_effect=busy):
            self.request("/power", {"mode": "on"})
            self.assertTrue(failed.wait(2))
        self.request("/file", {"task": fixture.TASK})
        self.assertTrue(runner.thread.is_alive())
        for _ in range(20):
            if self.request("/snapshot")["jobs"][0]["state"] == "design":
                return
            threading.Event().wait(0.1)
        self.fail("Runner did not recover")

    def test_recovery_skips_live_repository_worker(self):
        runner = self.server.runner
        started, release, polled = threading.Event(), threading.Event(), threading.Event()
        original = runner.store.pending_cloud

        def worker():
            started.set()
            release.wait(5)

        def poll():
            polled.set()
            return original()

        runner.run_pool.submit("active", worker)
        self.addCleanup(release.set)
        self.assertTrue(started.wait(2))
        with patch.object(runner.store, "pending_workers", return_value=["running"]), \
                patch.object(runner, "cleanup_workers") as cleanup, \
                patch.object(runner.store, "pending_cloud", side_effect=poll):
            runner.wake.set()
            self.assertTrue(polled.wait(2))
            cleanup.assert_not_called()

    def test_stop_waits_for_worker(self):
        started, release, stopped = threading.Event(), threading.Event(), threading.Event()
        real_plan = fixture.plan
        def slow_plan(task):
            started.set()
            release.wait(3)
            return real_plan(task)
        def off():
            self.request("/power", {"mode": "off"})
            stopped.set()
        with patch.object(fixture, "plan", slow_plan):
            self.request("/file", {"task": fixture.TASK})
            self.request("/power", {"mode": "on"})
            self.assertTrue(started.wait(2))
            thread = threading.Thread(target=off)
            thread.start()
            self.assertFalse(stopped.wait(0.1))
            release.set()
            thread.join(4)
        self.assertTrue(stopped.is_set())
        result = self.request("/snapshot")
        self.assertEqual(result["mode"], "off")
        self.assertEqual(result["jobs"][0]["state"], "interrupted")
