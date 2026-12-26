import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from saarang import fixture
from saarang.store import Conflict, Store


class Workflow(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "jobs.sqlite"
        self.store = Store(self.path)
        self.job = self.store.file(fixture.TASK, ticket="ABC-1")

    def current(self):
        return self.store.snapshot()["jobs"][0]

    def accept(self):
        self.store.act(self.job, "approve", self.current()["approval"])

    def test_happy_path(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.assertEqual(self.current()["state"], "design")
        self.accept()
        fixture.advance(self.store, generation)
        result = self.current()
        self.assertEqual(result["state"], "review")
        self.assertNotEqual(result["evidence"]["before"]["exit"], 0)
        self.assertEqual(result["evidence"]["after"]["exit"], 0)
        with self.assertRaises(Conflict):
            self.store.act(self.job, "approve", "stale")
        self.accept()
        self.store.power("off")
        self.assertEqual(Store(self.path).snapshot()["jobs"][0]["pr"], "demo-pr/1")
        with self.assertRaises(Conflict):
            self.accept()

    def test_unknown_ticket_blocks(self):
        self.store.file("Some other ticket", ticket="ABC-1", revision=2)
        fixture.advance(self.store, self.store.power("on"))
        self.assertEqual(self.current()["state"], "blocked")
        with self.assertRaises(Conflict):
            self.accept()

    def test_failed_verification_blocks_publication(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        with patch.object(fixture, "AFTER", fixture.BEFORE):
            fixture.advance(self.store, generation)
        self.assertEqual(self.current()["state"], "failed")
        with self.assertRaises(Conflict):
            self.accept()

    def test_duplicate_deliveries_and_revisions(self):
        for _ in range(100):
            self.store.file(fixture.TASK, "ABC-1", delivery="abc")
        self.assertEqual(len(self.store.snapshot()["events"]), 1)
        self.store.file("changed", "ABC-1", 3, "def")
        self.store.file("older", "ABC-1", 2, "ghi")
        self.assertEqual(self.current()["task"], "changed")

    def test_only_one_claim_and_resume_after_stop(self):
        self.store.file(fixture.TASK, "ABC-2")
        generation = self.store.power("on")
        with ThreadPoolExecutor(2) as pool:
            claims = list(pool.map(self.store.claim, [generation, generation]))
        active = [claim for claim in claims if claim]
        self.assertEqual(len(active), 1)
        self.store.power("off")
        self.assertFalse(self.store.run_claim(active[0]))
        interrupted = self.store.snapshot()["jobs"][1]
        self.assertEqual(interrupted["state"], "interrupted")
        new = self.store.power("on")
        self.assertIsNone(self.store.claim(generation))
        self.store.act(self.job, "resume", interrupted["approval"])
        self.assertTrue(fixture.advance(self.store, new))

    def test_revision_invalidates_approval(self):
        fixture.advance(self.store, self.store.power("on"))
        previous = self.current()["approval"]
        self.store.file("new", "ABC-1", 2)
        with self.assertRaises(Conflict):
            self.store.act(self.job, "approve", previous)

    def test_expired_machine_rejects_late_result(self):
        generation = self.store.power("on")
        claim = self.store.claim(generation)
        with patch("saarang.store.lease_time", return_value=10**12):
            self.assertFalse(self.store.heartbeat(generation))
            self.assertFalse(self.store.run_claim(claim))
            self.assertEqual(self.store.snapshot()["mode"], "off")

    def test_pause_allows_inflight_only(self):
        generation = self.store.power("on")
        claim = self.store.claim(generation)
        self.store.power("pause")
        self.assertTrue(self.store.run_claim(claim))
        self.accept()
        self.assertIsNone(self.store.claim(generation))

    def test_incomplete_evidence_cannot_publish(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        with patch.object(fixture, "build", return_value={"passed": True}):
            fixture.advance(self.store, generation)
        self.assertEqual(self.current()["state"], "failed")
        with self.assertRaises(Conflict):
            self.accept()

    def test_baseline_crash_is_not_a_regression(self):
        with patch.object(fixture, "BEFORE", "raise RuntimeError('broken')"):
            self.assertFalse(fixture.build()["passed"])

    def test_superseded_claim_holds_slot_until_return(self):
        generation = self.store.power("on")
        claim = self.store.claim(generation)
        self.store.file("new", "ABC-1", 2)
        self.assertIsNone(self.store.claim(generation))
        self.assertFalse(self.store.run_claim(claim))
        self.assertTrue(fixture.advance(self.store, generation))
        self.assertEqual(self.current()["state"], "blocked")

    def test_invalid_action_preserves_expiry(self):
        self.store.claim(self.store.power("on"))
        with patch("saarang.store.lease_time", return_value=10**12):
            with self.assertRaises(Conflict):
                self.store.act(self.job, "approve", "stale")
        self.assertEqual(self.current()["state"], "interrupted")

    def test_concurrent_delivery_survives_restart(self):
        def receive(_):
            return self.store.file(fixture.TASK, "ABC-2", delivery="abc")
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(len(set(pool.map(receive, range(12)))), 1)
        self.store = Store(self.path)
        self.assertEqual(receive(0), self.current()["id"])
        self.assertEqual(len(self.store.snapshot()["events"]), 2)

    def test_tracker_names_cannot_collide(self):
        with self.assertRaises(ValueError):
            self.store.file("task", "c", source="a:b")

    def test_conflicting_delivery(self):
        self.store.file("one", "ABC-2", delivery="abc")
        with self.assertRaises(Conflict):
            self.store.file("two", "ABC-3", delivery="abc")

    def test_machine_expiry_without_claim(self):
        generation = self.store.power("on")
        with patch("saarang.store.lease_time", return_value=10**12):
            self.assertFalse(self.store.heartbeat(generation))
            self.assertIsNone(self.store.claim(generation))

    def test_review_approval_is_revision_bound(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        fixture.advance(self.store, generation)
        approval = self.current()["approval"]
        self.store.power("pause")
        with self.assertRaises(Conflict):
            self.accept()
        self.store.power("on")
        self.store.file("changed", "ABC-1", 2)
        with self.assertRaises(Conflict):
            self.store.act(self.job, "approve", approval)

    def test_revision_during_build_rejects_result(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        build = fixture.build
        def revise(lock_fd, active):
            self.store.file("changed", "ABC-1", 2)
            self.assertIsNone(self.store.claim(generation))
            return build(lock_fd, active)
        with patch.object(fixture, "build", revise):
            self.assertFalse(fixture.advance(self.store, generation))
        self.assertEqual(self.current()["state"], "queued")

    def test_publication_rollback_and_retry(self):
        import sqlite3
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        fixture.advance(self.store, generation)
        with self.store.transaction() as db:
            db.execute("""CREATE TRIGGER fail BEFORE UPDATE OF pr ON jobs
                          BEGIN SELECT RAISE(ABORT, 'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.accept()
        self.store = Store(self.path)
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER fail")
        self.accept()
        self.assertEqual(self.current()["state"], "draft")

    def test_invalid_identifiers(self):
        for value in (0, "", " ", False):
            with self.assertRaises(ValueError):
                self.store.file("new", ticket=value)

    def test_changed_suite_blocks_publication(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        fixture.advance(self.store, generation)
        with patch.object(fixture, "TEST", "raise AssertionError"):
            with self.assertRaises(Conflict):
                self.accept()

    def test_invalid_evidence_types(self):
        result = fixture.build()
        result["after"]["checks"] = [1] * 5
        self.assertFalse(fixture.valid(result))

    def test_worker_exception_releases_slot(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        with patch.object(fixture, "build", side_effect=RuntimeError("failure")):
            fixture.advance(self.store, generation)
        self.assertEqual(self.current()["state"], "failed")
        self.store.file(fixture.TASK)
        self.assertTrue(fixture.advance(self.store, generation))

    def test_planner_exception(self):
        with patch.object(fixture, "plan", side_effect=RuntimeError("failure")):
            fixture.advance(self.store, self.store.power("on"))
        self.assertEqual(self.current()["state"], "failed")

    def test_stop_between_checks(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        def stop(source, lock_fd):
            self.store.power("off")
            return {}
        with patch.object(fixture, "verify", side_effect=stop) as verify:
            self.assertFalse(fixture.advance(self.store, generation))
            self.assertEqual(verify.call_count, 1)
        self.assertEqual(self.current()["state"], "interrupted")

    def test_expiry_during_validation(self):
        now = [100]
        with patch("saarang.store.lease_time", side_effect=lambda: now[0]):
            generation = self.store.power("on")
            fixture.advance(self.store, generation)
            self.accept()
            def validate(_):
                now[0] = 121
                return True
            with patch.object(fixture, "valid", side_effect=validate):
                self.assertFalse(fixture.advance(self.store, generation))
        self.assertEqual(self.current()["state"], "interrupted")

    def test_new_review_rejects_original_approval(self):
        generation = self.store.power("on")
        for revision in (1, 2):
            self.store.file(fixture.TASK, "ABC-1", revision)
            fixture.advance(self.store, generation)
            self.accept()
            fixture.advance(self.store, generation)
            self.assertEqual(self.current()["state"], "review")
            if revision == 1:
                old = self.current()["approval"]
        with self.assertRaises(Conflict):
            self.store.act(self.job, "approve", old)

    def test_no_overlap_after_stop(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        started, release, second = threading.Event(), threading.Event(), threading.Event()
        build = fixture.build
        def hold(lock_fd, active):
            if started.is_set():
                second.set()
            else:
                started.set()
                release.wait(3)
            return build(lock_fd, active)
        with patch.object(fixture, "build", hold), ThreadPoolExecutor(2) as pool:
            old = pool.submit(fixture.advance, self.store, generation)
            self.assertTrue(started.wait(2))
            self.store.power("off")
            new = self.store.power("on")
            self.store.act(self.job, "resume", self.current()["approval"])
            other = pool.submit(fixture.advance, Store(self.path), new)
            self.assertFalse(second.wait(0.1))
            release.set()
            self.assertFalse(old.result())
            self.assertTrue(other.result())
            self.assertTrue(second.is_set())

    def test_duplicate_run_claim(self):
        token = self.store.claim(self.store.power("on"))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.store.run_claim, [token, token]))
        self.assertEqual(sum(results), 1)

    def test_takeover_and_handback(self):
        generation = self.store.power("on")
        token = self.store.claim(generation)
        self.store.act(self.job, "takeover", self.current()["approval"])
        self.assertFalse(self.store.run_claim(token))
        self.assertIsNone(self.store.claim(generation))
        self.store.act(self.job, "handback", self.current()["approval"])
        self.assertTrue(fixture.advance(self.store, generation))
        self.assertEqual(self.current()["state"], "design")

    def test_revision_after_takeover(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        old = self.current()["approval"]
        self.store.act(self.job, "takeover", old)
        self.store.act(self.job, "revise", self.current()["approval"], "new task")
        self.assertEqual(self.current()["revision"], 2)
        self.assertEqual(self.current()["state"], "held")
        self.assertIsNone(self.store.claim(generation))
        with self.assertRaises(Conflict):
            self.store.act(self.job, "approve", old)

    def test_abandoned_claim_recovery(self):
        self.store.claim(self.store.power("on"))
        self.store = Store(self.path)
        with patch("saarang.store.lease_time", return_value=10**12):
            self.assertEqual(self.current()["state"], "interrupted")
        self.store.act(self.job, "resume", self.current()["approval"])
        self.assertTrue(fixture.advance(self.store, self.store.power("on")))

    def test_invalid_revisions(self):
        for value in (True, 1.5, float("inf"), 0, 2**63):
            with self.assertRaises(ValueError):
                self.store.file("changed", "ABC-1", revision=value)
        self.store.file("new", "ABC-1", revision=2)
        self.assertEqual(self.current()["task"], "new")

    def test_reboot_revokes_lease(self):
        generation = self.store.power("on")
        with patch("saarang.store.boot_id", return_value="new-boot"):
            reopened = Store(self.path)
            self.assertFalse(reopened.heartbeat(generation))

    def test_expiry_during_approval(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        fixture.advance(self.store, generation)
        approval = self.current()["approval"]
        with patch("saarang.store.lease_time", side_effect=[1, 10**12, 10**12]):
            with self.assertRaises(Conflict):
                self.store.act(self.job, "approve", approval)
        self.assertEqual(self.store.snapshot()["mode"], "off")
        self.assertIsNone(self.current()["pr"])

    def test_claim_expiry_during_approval(self):
        with patch("saarang.store.lease_time", return_value=100):
            generation = self.store.power("on")
            fixture.advance(self.store, generation)
            self.accept()
            fixture.advance(self.store, generation)
            approval = self.current()["approval"]
            self.store.file("another")
            self.store.claim(generation)
        with patch("saarang.store.lease_time", side_effect=[119, 121, 121]):
            with self.assertRaises(Conflict):
                self.store.act(self.job, "approve", approval)
        self.assertIsNone(self.store.snapshot()["jobs"][1]["pr"])

    def test_heartbeat_uses_one_lease_timestamp(self):
        with patch("saarang.store.lease_time", return_value=100):
            generation = self.store.power("on")
        with patch("saarang.store.lease_time", side_effect=[129, 131]) as clock:
            self.assertTrue(self.store.heartbeat(generation))
            self.assertEqual(clock.call_count, 1)
        with patch("saarang.store.lease_time", return_value=159):
            self.assertFalse(self.store.heartbeat(generation))

    def test_same_task_new_revision(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        approval = self.current()["approval"]
        self.store.file(fixture.TASK, "ABC-1", revision=2)
        fixture.advance(self.store, generation)
        with self.assertRaises(Conflict):
            self.store.act(self.job, "approve", approval)

    def test_stale_resume(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        self.store.claim(generation)
        self.store.power("off")
        old = self.current()["approval"]
        self.store.act(self.job, "resume", old)
        self.store.claim(self.store.power("on"))
        self.store.power("off")
        with self.assertRaises(Conflict):
            self.store.act(self.job, "resume", old)

    def test_new_revision_preserves_interruption(self):
        self.store.act(self.job, "interrupt", self.current()["approval"])
        self.store.file("changed", "ABC-1", 2)
        self.assertEqual(self.current()["state"], "interrupted")
        self.assertIsNone(self.store.claim(self.store.power("on")))

    def test_wall_clock_rollback_cannot_extend_lease(self):
        with patch("saarang.store.lease_time", return_value=100):
            generation = self.store.power("on")
        with patch("saarang.store.time.time", return_value=0), \
                patch("saarang.store.lease_time", return_value=131):
            self.assertFalse(self.store.heartbeat(generation))

    def test_duplicate_while_running_and_mid_build_expiry(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        token = self.store.claim(generation)
        def run(lock_fd, active):
            self.assertFalse(self.store.run_claim(token))
            self.assertEqual(self.current()["state"], "building")
            with patch("saarang.store.lease_time", return_value=10**12):
                self.assertFalse(self.store.heartbeat(generation))
            return {"passed": True}
        with patch.object(fixture, "build", run):
            self.assertFalse(self.store.run_claim(token))
        self.assertEqual(self.current()["state"], "interrupted")

    def test_concurrent_publication(self):
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        self.accept()
        fixture.advance(self.store, generation)
        approval = self.current()["approval"]
        def publish(_):
            try:
                self.store.act(self.job, "approve", approval)
                return True
            except Conflict:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(publish, range(2))), 1)
        self.assertEqual(self.current()["state"], "draft")

    def test_orphaned_subprocess_retains_lock(self):
        import fcntl
        import subprocess
        import sys
        import time
        lock = self.path.with_name(self.path.name + ".worker.lock")
        ready = self.path.with_name("child-ready")
        script = """
from saarang import fixture
from saarang.store import Store
import sys
store = Store(sys.argv[1])
fixture.TEST = 'import time; open(' + repr(sys.argv[2]) + ', "w").close(); time.sleep(1)'
generation = store.power("on")
fixture.advance(store, generation)
job = store.snapshot()["jobs"][0]
store.act(job["id"], "approve", job["approval"])
fixture.advance(store, generation)
"""
        worker = subprocess.Popen([sys.executable, "-c", script, str(self.path), str(ready)])
        try:
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
        finally:
            worker.kill()
            worker.wait()
        with lock.open("a") as handle:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle, fcntl.LOCK_EX)
        self.store.power("off")
        self.assertEqual(self.current()["state"], "interrupted")
