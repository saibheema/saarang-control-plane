"""Platform-independent entry point, journal, ownership and audit checks."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from saarang import fixture, linear, project, providers, runtime
from saarang.store import Conflict, Store


class Portable(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="saarang tests ")
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "queue.sqlite"
        self.store = Store(self.path)

    def test_demo_cli_audit(self):
        result = subprocess.run([sys.executable, "-m", "saarang", "demo"], check=True,
                                capture_output=True, timeout=20)
        data = json.loads(result.stdout)
        events = data["events"][::-1]
        self.assertEqual([(e["kind"], e["stage"], e["status"]) for e in events], [
            ("filed", "intake", "accepted"), ("on", "runner", "on"),
            ("planning", "planner", "running"), ("design", "approval", "waiting"),
            ("approved", "approval", "approved"), ("building", "developer", "running"),
            ("review", "approval", "waiting"), ("draft", "delivery", "draft"), ("off", "runner", "off")])
        self.assertEqual([e["id"] for e in events], list(range(1, 10)))
        self.assertEqual([e["created"] for e in events], sorted(e["created"] for e in events))
        job_events = [event for event in events if event["job"] == 1]
        self.assertEqual(len({e["run_id"] for e in job_events}), 1)
        self.assertRegex(job_events[0]["run_id"], r"^[a-f0-9]{64}$")
        self.assertEqual([e["attempt"] for e in job_events], [0, 1, 1, 1, 1, 1, 1])
        self.assertEqual(data["jobs"][0]["pr"], "demo-pr/1")

    def test_stop_resume_and_restart_preserve_order(self):
        job = self.store.file(fixture.TASK, "fixture-1")
        generation = self.store.power("on")
        claim = self.store.claim(generation)
        self.store.power("off")
        self.assertFalse(self.store.run_claim(claim))
        self.store = Store(self.path)
        current = self.store.snapshot()["jobs"][0]
        self.assertEqual(current["state"], "interrupted")
        generation = self.store.power("on")
        self.store.act(job, "resume", current["approval"])
        self.assertTrue(fixture.advance(self.store, generation))
        self.store.power("off")
        events = Store(self.path).snapshot()["events"][::-1]
        self.assertEqual([e["kind"] for e in events],
                         ["filed", "on", "planning", "interrupted", "off", "on", "queued", "planning", "design", "off"])
        self.assertEqual([e["attempt"] for e in events if e["job"]], [0, 1, 1, 1, 2, 2])
        self.assertEqual(len({e["run_id"] for e in events if e["job"]}), 1)
        self.assertEqual(events[6]["detail"]["action"], "resume")
        self.assertEqual(events[3]["detail"], "off")

    def test_revision_changes_correlation_and_rejects_stale_approval(self):
        job = self.store.file(fixture.TASK, "fixture-1")
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        old = self.store.snapshot()["jobs"][0]["approval"]
        self.store.file("Different request", "fixture-1", revision=2)
        with self.assertRaises(Conflict):
            self.store.act(job, "approve", old)
        fixture.advance(self.store, generation)
        data = self.store.snapshot()
        self.assertEqual(data["jobs"][0]["state"], "blocked")
        events = [e for e in data["events"][::-1] if e["job"]]
        self.assertEqual([(e["kind"], e["revision"]) for e in events],
                         [("filed", 1), ("planning", 1), ("design", 1),
                          ("revised", 2), ("planning", 2), ("blocked", 2)])
        self.assertNotEqual(events[0]["run_id"], events[-1]["run_id"])

    def test_legacy_events_survive_migration(self):
        path = self.path.with_name("legacy.sqlite")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY,job INTEGER,created REAL,kind TEXT,detail TEXT)")
            db.execute("INSERT INTO events VALUES (1,NULL,100,'off','null')")
        store = Store(path)
        store.file(fixture.TASK)
        events = Store(path).snapshot()["events"]
        self.assertEqual([e["kind"] for e in events], ["filed", "off"])
        self.assertIsNone(events[1]["run_id"])
        self.assertEqual(events[0]["stage"], "intake")

    def test_owner_lock_is_exclusive_and_released(self):
        path = self.path.with_suffix(".lock")
        with path.open("a") as first, path.open("a") as second:
            runtime.lock_exclusive(first)
            with self.assertRaises(BlockingIOError):
                runtime.lock_exclusive(second)
        with path.open("a") as third:
            runtime.lock_exclusive(third)

    def test_process_output_timeout_and_cancellation(self):
        code = [sys.executable, "-I", "-c", "import sys; sys.stdout.write(sys.stdin.read())"]
        result = project.run(code, lambda: True, 10, payload="example " * 17000)
        self.assertEqual(result.stdout, "example " * 17000)
        with self.assertRaisesRegex(project.PlanningError, "output limit"):
            project.run([sys.executable, "-c", "print('x'*1100000)"], lambda: True, 10)
        wait = [sys.executable, "-c", "import time; time.sleep(30)"]
        with self.assertRaisesRegex(project.PlanningError, "timed out"):
            project.run(wait, lambda: True, 0.2)
        with self.assertRaisesRegex(project.PlanningError, "revoked"):
            project.run(wait, iter([True, False]).__next__, 10)

    def test_provider_defaults_to_codex_and_rejects_unknown(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(providers.coding_provider().name, "codex")
            os.environ["SAARANG_CODING_PROVIDER"] = "unknown"
            with self.assertRaisesRegex(ValueError, "codex"):
                providers.coding_provider()
            os.environ["SAARANG_CODING_PROVIDER"] = "codex"
            self.assertEqual(providers.coding_provider().name, "codex")

    def test_pipe_inheritance_and_lifetime(self):
        reader, writer = os.pipe()
        try:
            with runtime.inherit(reader) as (descriptor, options):
                child = subprocess.Popen([sys.executable, "-c",
                    "import os,sys; from saarang.runtime import pipe_fd; print(os.read(pipe_fd(sys.argv[1]),1).hex())",
                    descriptor], stdout=subprocess.PIPE, **options)
            with child:
                os.write(writer, b"x")
                self.assertTrue(runtime.readable(child.stdout, 10))
                self.assertEqual(child.communicate(timeout=10)[0].strip(), b"78")
        finally:
            os.close(reader)
            os.close(writer)

    def test_non_mac_credential_files_and_missing_key(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(sys, "platform", "linux"), \
                patch.object(subprocess, "check_output") as command:
            with self.assertRaises(linear.IntakeError):
                linear.api_key()
            key = self.path.with_suffix(".key")
            key.write_text("synthetic-key")
            os.environ["SAARANG_LINEAR_READ_FILE"] = str(key)
            self.assertEqual(linear.api_key(), "synthetic-key")
            with self.assertRaises(linear.IntakeError):
                linear.api_key(writer=True)
            command.assert_not_called()
