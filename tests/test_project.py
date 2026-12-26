import base64
import subprocess
import sys
import threading
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from saarang import fixture, linear, project
from saarang.store import Conflict, Store


class RepositoryWorkflow(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(Path(root.name) / "jobs.sqlite")
        self.team = "11111111-1111-4111-8111-111111111111"
        self.repository = "owner/project"
        self.config = patch.dict("os.environ", LINEAR_TEAM_ID=self.team, SAARANG_REPOSITORY=self.repository,
                                 SAARANG_PLAN_FILES="labels.py", SAARANG_TEST_COMMAND="python3 -m unittest")
        self.config.start()
        self.addCleanup(self.config.stop)
        self.ticket = linear.Ticket(self.team, "alpha", "TEST-1", fixture.TASK, "Trim and case-fold labels",
                                    "https://linear.app/test/issue/TEST-1", "2026-12-01T12:00:00Z")
        self.job = self.store.import_linear(self.ticket, self.repository)
        self.sha = "a"*40
        self.source = b"def normalize(label):\n    return label\n"
        self.responses = [{"full_name": self.repository, "default_branch": "main", "archived": False},
                          {"sha": self.sha},
                          {"type": "file", "path": "labels.py", "encoding": "base64",
                           "size": len(self.source), "content": base64.b64encode(self.source).decode()}]
        self.plan = {"change": "Trim and case-fold labels", "checks": ["Mixed case", "Leading spaces"],
                     "files": ["labels.py"]}

    def claim(self):
        return self.store.claim(self.store.power("on"), "repository")

    def test_repository_plan_is_pinned_and_never_uses_demo(self):
        generation = self.store.power("on")
        self.assertIsNone(self.store.claim(generation))
        with patch.object(linear, "read_current", return_value=self.ticket), \
                patch.object(project.cloud, "api", side_effect=self.responses) as api, \
                patch.object(project, "model", return_value=(self.plan, {"output_tokens": 10})), \
                patch.object(fixture, "plan") as demo:
            token = self.store.claim(generation, "repository")
            self.assertTrue(self.store.run_claim(token))
            demo.assert_not_called()
        self.assertEqual(api.call_args.args[0], f"repos/owner/project/contents/labels.py?ref={self.sha}")
        job = self.store.snapshot()["jobs"][0]
        self.assertEqual(job["state"], "design")
        self.assertEqual(job["plan"]["commit"], self.sha)
        self.assertEqual(job["plan"]["usage"], {"output_tokens": 10})
        self.store.act(self.job, "approve", job["approval"])
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "approved")
        self.assertIsNone(self.store.snapshot()["jobs"][0]["pr"])

    def test_updated_issue_revokes_approval_and_preserves_history(self):
        old = self.store.snapshot()["jobs"][0]["approval"]
        amended = replace(self.ticket, updated_at="2026-12-01T13:00:00Z", description="Updated")
        self.store.import_linear(amended, self.repository)
        with self.assertRaises(Conflict):
            self.store.act(self.job, "approve", old)
        for stale in (self.ticket, replace(amended, title="Conflicting")):
            with self.assertRaises(Conflict):
                self.store.import_linear(stale, self.repository)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM linear_inputs").fetchone()[0], 2)

    def test_missing_source_never_executes_demo(self):
        with self.store.transaction() as db:
            db.execute("DELETE FROM linear_inputs")
        with patch.object(fixture, "plan") as demo:
            self.store.run_claim(self.claim())
            demo.assert_not_called()
        job = self.store.snapshot()["jobs"][0]
        self.assertEqual(job["state"], "failed")
        self.assertIn("Missing Linear", job["plan"]["error"])

    def test_model_must_stay_within_selected_files(self):
        with patch.object(project.cloud, "api", side_effect=self.responses), \
                patch.object(project, "model", return_value=({**self.plan, "files": ["other.py"]}, {})):
            with self.assertRaises(project.PlanningError):
                project.plan(self.ticket, self.repository, lambda: True, 0)

    def test_changed_mapping_stops_before_provider_access(self):
        with patch.dict("os.environ", SAARANG_REPOSITORY="other/project"), \
                patch.object(linear, "read_current") as read:
            self.store.run_claim(self.claim())
            read.assert_not_called()
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")

    def test_off_stops_revalidation_with_preview_in_progress(self):
        started = threading.Event()
        launch = subprocess.Popen
        def slow_provider(args, **kwargs):
            started.set()
            return launch([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        token = self.claim()
        with linear.preview_lock, patch.object(subprocess, "Popen", slow_provider):
            thread = threading.Thread(target=self.store.run_claim, args=(token,))
            thread.start()
            try:
                self.assertTrue(started.wait(2))
            finally:
                self.store.power("off")
                thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "interrupted")

    def test_revalidation_renews_repository_claim(self):
        from saarang import store
        now = [100.0]
        def refresh(issue, active):
            for _ in range(3):
                now[0] += 10
                self.assertTrue(active())
            return self.ticket
        with patch.object(store, "lease_time", side_effect=lambda: now[0]), \
                patch.object(linear, "read_current", refresh), \
                patch.object(project, "plan", return_value={"question": "Clarify"}):
            self.store.run_claim(self.claim())
            snapshot = self.store.snapshot()
        self.assertEqual(snapshot["mode"], "on")
        self.assertEqual(snapshot["jobs"][0]["state"], "blocked")
