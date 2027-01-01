import json
import fcntl
import sys
import sqlite3
import subprocess
import threading
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from saarang import cloud, fixture
from saarang.cloud import gh as cli
from saarang.server import Runner
from saarang.store import Conflict, Store, lease_time


class HostedFixture(unittest.TestCase):
    def setUp(self):
        provider = patch.object(cloud, "gh", side_effect=self.list_runs)
        provider.start()
        self.addCleanup(provider.stop)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(Path(root.name) / "test.sqlite", cloud_enabled=True)
        job = self.store.file(fixture.TASK, executor="cloud")
        self.generation = self.store.power("on")
        fixture.advance(self.store, self.generation)
        self.store.act(job, "approve", self.store.snapshot()["jobs"][0]["approval"])
        self.head = cloud.WORKER_SHA
        self.run_info = {"id": 123, "run_attempt": 1, "head_sha": self.head, "event": "workflow_dispatch",
                         "head_branch": cloud.REF, "path": ".github/workflows/fixture.yml",
                         "status": "completed", "conclusion": "success"}

    def list_runs(self, *args, **kwargs):
        self.assertIn("--paginate", args)
        if "branch=" in args[-1] and f"branch={self.run_info['head_branch']}&" not in args[-1]:
            return json.dumps([{"total_count": 0, "workflow_runs": []}])
        return json.dumps([{"total_count": 1, "workflow_runs": [self.run_info]}])

    def api(self, path, payload=None, lock_fd=None):
        if path.endswith("/commits/" + cloud.REF):
            return {"sha": self.head}
        if path.endswith("/dispatches"):
            self.assertEqual(set(payload), {"ref", "inputs"})
            self.assertEqual(payload["ref"], cloud.REF)
            self.assertEqual(set(payload["inputs"]), {"request"})
            self.assertRegex(payload["inputs"]["request"], "^[0-9a-f]{32}$")
            self.request = payload["inputs"]["request"]
            self.run_info["display_title"] = "Saarang " + self.request
            return {"workflow_run_id": 123}
        if path.endswith("/runs/123"):
            return self.run_info
        raise AssertionError(path)

    def artifact(self, *args):
        if "--paginate" in args:
            return self.list_runs(*args)
        payload = {"request": self.request, "head": self.head, "run": 123,
                   "evidence": fixture.build()}
        (Path(args[-1]) / "evidence.json").write_text(json.dumps(payload))

    def test_verified_result(self):
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", self.artifact):
            fixture.advance(self.store, self.generation)
        job = self.store.snapshot()["jobs"][0]
        self.assertEqual(job["state"], "review")
        self.assertEqual(job["evidence"]["cloud"]["run"], 123)
        self.assertIsNone(self.store.pending_cloud())

    def test_ambiguous_dispatch_does_not_retry(self):
        def lose_response(path, payload=None, lock_fd=None):
            if payload:
                raise TimeoutError("Lost response")
            return self.api(path)
        with patch.object(cloud, "api", lose_response):
            fixture.advance(self.store, self.generation)
        pending = Store(self.store.path).pending_cloud()
        self.assertIsNotNone(pending)
        self.store.power("off")
        with self.assertRaises(Conflict):
            self.store.power("on")

    def test_wrong_head_is_rejected(self):
        self.run_info["head_sha"] = "b" * 40
        with patch.object(cloud, "api", self.api):
            fixture.advance(self.store, self.generation)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")
        self.assertIsNotNone(self.store.pending_cloud())

    def test_mismatched_artifact(self):
        def tamper(*args):
            if "--paginate" in args:
                return self.list_runs(*args)
            self.artifact(*args)
            path = Path(args[-1]) / "evidence.json"
            value = json.loads(path.read_text())
            value["run"] = 345
            path.write_text(json.dumps(value))
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", tamper):
            fixture.advance(self.store, self.generation)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")
        self.assertIn("Evidence does not match", self.store.snapshot()["jobs"][0]["evidence"]["error"])

    def test_retry_recovers_artifact_without_redispatch(self):
        with patch.object(cloud, "api", self.api), patch.object(cloud, "download", side_effect=TimeoutError):
            fixture.advance(self.store, self.generation)
        job = self.store.snapshot()["jobs"][0]
        self.assertEqual(job["state"], "failed")
        self.store = Store(self.store.path, cloud_enabled=True)
        self.store.act(job["id"], "retry", job["approval"])
        fixture.advance(self.store, self.generation)
        self.store.act(job["id"], "approve", self.store.snapshot()["jobs"][0]["approval"])
        with patch.object(cloud, "api", side_effect=self.api) as api, patch.object(cloud, "gh", self.artifact):
            fixture.advance(self.store, self.generation)
            self.assertEqual(api.call_count, 2)
            self.assertTrue(api.call_args.args[0].endswith("runs/123"))
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "review")

    def test_expired_artifact_requires_explicit_fresh_run(self):
        with patch.object(cloud, "api", self.api), patch.object(cloud, "download", side_effect=FileNotFoundError):
            fixture.advance(self.store, self.generation)
        job = self.store.snapshot()["jobs"][0]
        self.assertEqual(job["state"], "failed")
        self.store.act(job["id"], "fresh", job["approval"])
        fresh = self.store.snapshot()["jobs"][0]
        self.assertEqual(fresh["revision"], 2)
        self.assertIsNone(self.store.recoverable_cloud(fresh))
        fixture.advance(self.store, self.generation)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "design")

    def test_slow_recovery_renews_claim(self):
        with patch.object(cloud, "api", self.api), patch.object(cloud, "download", side_effect=TimeoutError):
            fixture.advance(self.store, self.generation)
        job = self.store.snapshot()["jobs"][0]
        self.store.act(job["id"], "retry", job["approval"])
        fixture.advance(self.store, self.generation)
        self.store.act(job["id"], "approve", self.store.snapshot()["jobs"][0]["approval"])
        now = [lease_time()]
        def lookup(*args):
            now[0] += 12
            return self.api(*args)
        def evidence(*args):
            now[0] += 12
            return self.artifact(*args)
        with patch("saarang.store.lease_time", side_effect=lambda: now[0]), \
                patch.object(cloud, "api", lookup), patch.object(cloud, "gh", evidence):
            self.store.heartbeat(self.generation)
            fixture.advance(self.store, self.generation)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "review")

    def test_malformed_response(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        record = self.store.pending_cloud()
        with patch.object(cloud, "api", return_value={"path": None}):
            with self.assertRaises(cloud.CloudError):
                cloud.cancel(record)
        record["run"] = None
        with patch.object(cloud, "gh", return_value='[{"workflow_runs":null}]'):
            with self.assertRaises(cloud.CloudError):
                cloud.cancel(record)
        with patch.object(cloud, "gh", return_value='[{"total_count":1,"workflow_runs":[]}]'):
            with self.assertRaises(cloud.CloudError):
                cloud.cancel(record)

    def test_invalid_conclusion_does_not_erase_newer_attempt(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.run_info.update(display_title="Saarang abc")
        for attempt, fields in enumerate(({"conclusion": "invalid"}, {"status": None}), start=2):
            malformed = dict(self.run_info, run_attempt=attempt, **fields)
            pages = json.dumps([{"total_count": 1, "workflow_runs": [malformed]}])
            with patch.object(cloud, "gh", return_value=pages), patch.object(cloud, "api", self.api):
                self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            reopened = Store(self.store.path)
            self.assertFalse(reopened.observe_attempt(dict(self.run_info, run_attempt=attempt-1)))
            with patch.object(cloud, "api", self.api):
                self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))

    def test_legacy_secondary_without_ref_is_checked_across_worker_refs(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.observe_matches("abc", [], [456])
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        self.run_info.update(display_title="Saarang abc", head_branch="main")
        with patch.object(cloud, "api", return_value=self.run_info):
            cloud.resolve_legacy(self.store, self.store.pending_cloud(), 123)
        active = dict(self.run_info, id=456, head_branch=cloud.REF, status="queued", conclusion=None)
        reopened = Store(self.store.path)
        with patch.object(cloud, "api", side_effect=[self.run_info, active]), \
                patch.object(cloud, "request_cancellation") as cancel:
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))
            cancel.assert_called_once_with(456, reopened)
        self.assertEqual(reopened.observed_ref(456), cloud.REF)

    def test_invalid_direct_lookup_retains_newer_attempt(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.run_info.update(display_title="Saarang abc")
        malformed = dict(self.run_info, run_attempt=2, conclusion="invalid")
        with patch.object(cloud, "api", return_value=malformed):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
        reopened = Store(self.store.path)
        with patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))

    def test_exclusion_rejection_keeps_active_attempt(self):
        from saarang.__main__ import main
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.observe_matches("abc", [], [123])
        self.run_info.update(display_title="Saarang abc")
        active = dict(self.run_info, run_attempt=2, status="queued", conclusion=None)
        args = ["saarang", "exclude-unrelated", "--db", str(self.store.path), "--request", "abc", "--run", "123"]
        with patch.object(sys, "argv", args), patch.object(cloud, "api", return_value=active):
            with self.assertRaises(SystemExit):
                main()
        reopened = Store(self.store.path)
        with patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))
    def test_conflicting_cancellation_observations_keep_pending(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        record = self.store.pending_cloud()
        self.run_info.update(display_title="Saarang abc", run_attempt=2)
        with patch.object(cloud, "api", return_value=dict(self.run_info, run_attempt=1)):
            self.assertIsNone(cloud.cancel(record, self.store))

    def test_cancel_rejects_older_attempt_after_restart(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        record = self.store.pending_cloud()
        self.run_info.update(display_title="Saarang abc", run_attempt=2, status="queued", conclusion=None)
        with patch.object(cloud, "api", return_value={}):
            self.assertIsNone(cloud.cancel(record, self.store))
        self.run_info.update(run_attempt=1, status="completed", conclusion="success")
        with patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(record, Store(self.store.path)))

    def test_malformed_title_prevents_completion(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.run_info.update(display_title="Saarang abc")
        for title in (None, "", "  "):
            malformed = dict(self.run_info, id=456, display_title=title)
            pages = json.dumps([{"total_count": 2, "workflow_runs": [self.run_info, malformed]}])
            with patch.object(cloud, "gh", return_value=pages):
                with self.assertRaises(cloud.PartialListing):
                    cloud.find_run({**self.store.pending_cloud(), "run": None}, store=self.store)
            reopened = Store(self.store.path)
            self.assertIn(456, reopened.duplicate_ids("abc"))
            active = dict(self.run_info, id=456, status="queued", conclusion=None)
            with patch.object(cloud, "api", side_effect=[self.run_info, active]), \
                    patch.object(cloud, "request_cancellation") as cancel:
                self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))
                cancel.assert_called_once_with(456, reopened)

    def test_discovery_survives_failed_individual_lookup(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc")
        with patch.object(cloud, "api", side_effect=cloud.CloudError("unavailable")):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
        self.assertEqual(Store(self.store.path).pending_cloud()["run"], 123)

    def test_malformed_later_page_preserves_valid_target(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", status="in_progress", conclusion=None)
        pages = json.dumps([{"total_count": 1, "workflow_runs": [self.run_info]}, {"workflow_runs": None}])
        with patch.object(cloud, "gh", return_value=pages), patch.object(cloud, "api") as api:
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            self.assertTrue(api.call_args.args[0].endswith("/123/cancel"))
        self.assertEqual(self.store.pending_cloud()["run"], 123)

    def test_failed_page_fetch_preserves_partial_output(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", status="in_progress", conclusion=None)
        pages = json.dumps([{"total_count": 1, "workflow_runs": [self.run_info]}])
        with patch.object(cloud, "gh", side_effect=cloud.IncompletePages(pages)), \
                patch.object(cloud, "api") as api:
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            self.assertTrue(api.call_args.args[0].endswith("/123/cancel"))
        self.assertEqual(self.store.pending_cloud()["run"], 123)

    def test_timeout_preserves_complete_first_page(self):
        self.run_info.update(display_title="Saarang abc", status="in_progress", conclusion=None)
        raw = "[" + json.dumps({"total_count": 1, "workflow_runs": [self.run_info]}) + ',{"workflow'
        timeout = subprocess.TimeoutExpired("gh", 15, output=raw.encode())
        with patch.object(subprocess, "run", side_effect=timeout), \
                patch.object(cloud.shutil, "which", return_value="gh"), \
                patch.object(cloud, "gh", cli):
            # The fixture's default provider is replaced by the real CLI adapter below.
            with self.assertRaises(cloud.PartialListing) as error:
                cloud.matching_runs({"request":"abc","run":None,"head":self.head})
        self.assertEqual(error.exception.matches[0]["id"], 123)

    def test_legacy_discovery_requires_operator_selection(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", status="in_progress", conclusion=None)
        self.store.observe_matches("abc", [self.run_info])
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        with patch.object(cloud, "api", side_effect=[self.run_info, {}]) as api:
            with self.assertRaises(cloud.CloudError):
                cloud.cancel(self.store.pending_cloud(), self.store)
            self.assertTrue(api.call_args.args[0].endswith("/123/cancel"))
        self.assertIsNone(self.store.pending_cloud()["run"])

    def test_conflicting_listing_entries_do_not_confirm_stop(self):
        self.run_info.update(display_title="Saarang abc")
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        record = self.store.pending_cloud()
        active = dict(self.run_info, status="in_progress", run_attempt=2, conclusion=None)
        pages = json.dumps([{"total_count": 2, "workflow_runs": [active, self.run_info]}])
        with patch.object(cloud, "gh", return_value=pages), patch.object(cloud, "api", return_value={}):
            self.assertIsNone(cloud.cancel(record, self.store))

    def test_identical_repeated_entries_do_not_confirm_stop(self):
        self.run_info.update(display_title="Saarang abc")
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        record = self.store.pending_cloud()
        pages = json.dumps([{"total_count": 2, "workflow_runs": [self.run_info]}]*2)
        with patch.object(cloud, "gh", return_value=pages), patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(record, self.store))
            with self.assertRaises(cloud.PartialListing):
                cloud.matching_runs({**record, "run": None})

    def test_invalid_match_does_not_hide_active_run(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", status="queued", conclusion=None)
        invalid = dict(self.run_info, id=456, head_sha="a"*40)
        pages = json.dumps([{"total_count": 2, "workflow_runs": [self.run_info, invalid]}])
        with patch.object(cloud, "gh", return_value=pages), patch.object(cloud, "api", side_effect=[{}, invalid]) as api:
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            self.assertTrue(api.call_args_list[0].args[0].endswith("/123/cancel"))
        self.assertEqual(set(Store(self.store.path).duplicate_ids("abc")), {123, 456})

    def test_unverified_run_does_not_become_primary(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", head_sha="a"*40)
        with patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
        self.assertIsNone(self.store.pending_cloud()["run"])

    def test_legacy_recovery_does_not_ignore_candidate(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.store.record_candidate("abc", 456)
        self.store.finish_cloud("abc", "success")
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        self.run_info.update(display_title="Saarang abc", head_branch="main")
        other = dict(self.run_info, id=456, head_branch=cloud.REF, run_attempt=2, conclusion="invalid")
        record = self.store.recoverable_cloud(self.store.snapshot()["jobs"][0])
        with patch.object(cloud, "api", side_effect=[self.run_info, other]):
            with self.assertRaises(cloud.CloudError):
                cloud.recover(record, store=self.store)
        self.assertIn(456, self.store.duplicate_ids("abc"))
        self.assertFalse(Store(self.store.path).observe_attempt(dict(other, run_attempt=1)))
        self.assertIsNotNone(self.store.pending_cloud())

    def test_invalid_attempt_type(self):
        self.run_info.update(display_title="Saarang abc")
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        record = self.store.pending_cloud()
        for attempt in (True, 1.0, 0):
            with self.assertRaises(cloud.CloudError):
                cloud.checked_run(record, dict(self.run_info, run_attempt=attempt))

    def test_invalid_or_missing_counts_fail_closed(self):
        record = {"run": None, "head": self.head, "request": "abc", "sent": 1}
        self.run_info.update(display_title="Saarang abc")
        for item in ({"workflow_runs": [self.run_info]},
                     {"total_count": True, "workflow_runs": [self.run_info]}):
            with patch.object(cloud, "gh", return_value=json.dumps([item])):
                with self.assertRaises(cloud.PartialListing):
                    cloud.matching_runs(record)

    def test_legacy_recovery_checks_each_previously_observed_ref(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", head_branch="main")
        tagged = dict(self.run_info, id=456, head_branch=cloud.REF, conclusion="cancelled")
        self.store.observe_matches("abc", [self.run_info, tagged])
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        with patch.object(cloud, "api", self.api):
            cloud.resolve_legacy(self.store, self.store.pending_cloud(), 123)
        pages = [json.dumps([{"total_count": 1, "workflow_runs": [run]}]) for run in (self.run_info, tagged)]
        with patch.object(cloud, "gh", side_effect=pages), patch.object(cloud, "api", side_effect=[self.run_info, tagged]):
            self.assertEqual(cloud.cancel(self.store.pending_cloud(), self.store), "duplicate runs terminated")

    def test_malformed_candidate_not_discarded(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.record_candidate("abc", 123)
        self.run_info.update(display_title="Saarang abc")
        other = dict(self.run_info, id=456)
        pages = json.dumps([{"total_count": 1, "workflow_runs": [other]}])
        with patch.object(cloud, "gh", return_value=pages), \
                patch.object(cloud, "api", side_effect=[dict(self.run_info, head_branch=None), other]):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))

    def test_broken_sha_is_not_a_disproven_candidate(self):
        self.run_info.update(display_title="Saarang abc", head_sha="invalid")
        with self.assertRaises(cloud.CloudError) as failure:
            cloud.checked_run({"run": 123, "head": self.head, "request": "abc"}, self.run_info)
        self.assertNotIsInstance(failure.exception, cloud.IdentityMismatch)

    def test_failed_legacy_binding_retains_observation_without_link(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", head_branch="main", run_attempt=2)
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
            db.execute("""CREATE TRIGGER interrupt_binding BEFORE UPDATE OF ref ON dispatch_refs
                          BEGIN SELECT RAISE(ABORT,'failure'); END""")
        with patch.object(cloud, "api", self.api):
            with self.assertRaises(sqlite3.IntegrityError):
                cloud.resolve_legacy(self.store, self.store.pending_cloud(), 123)
        reopened = Store(self.store.path)
        self.assertIsNone(reopened.pending_cloud()["run"])
        self.assertEqual(reopened.observed_ref(123), "main")
        self.assertEqual(reopened.duplicate_ids("abc"), [123])

    def test_exclude_unrelated_requires_identity_mismatch(self):
        from saarang.__main__ import main
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.observe_matches("abc", [], [123])
        args = ["saarang", "exclude-unrelated", "--db", str(self.store.path), "--request", "abc", "--run", "123"]
        self.run_info.update(display_title="Saarang abc")
        with patch.object(sys, "argv", args), patch.object(cloud, "api", return_value=dict(
                self.run_info, run_attempt=2, conclusion="invalid")):
            with self.assertRaises(cloud.CloudError):
                main()
        self.assertFalse(Store(self.store.path).observe_attempt(self.run_info))
        with self.assertRaises(Conflict):
            self.store.retire_unverified("abc", 123)

    def test_exclude_unrelated_disproven_id(self):
        from saarang.__main__ import main
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.record_unresolved("abc", dict(self.run_info, display_title=None))
        args = ["saarang", "exclude-unrelated", "--db", str(self.store.path), "--request", "abc", "--run", "123"]
        with patch.object(sys, "argv", args), patch.object(cloud, "api", return_value=dict(
                self.run_info, display_title="Different job", status=None)):
            with self.assertRaises(cloud.CloudError):
                main()
        with patch.object(sys, "argv", args), patch.object(cloud, "api", return_value=dict(
                self.run_info, display_title="Different job")):
            main()
        self.assertEqual(self.store.duplicate_ids("abc"), [])
        self.assertEqual(self.store.snapshot()["events"][0]["kind"], "unrelated workflow excluded")
        self.assertEqual(Store(self.store.path).excluded_ids("abc"), {123})

    def test_recovery_retains_malformed_attempt(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.store.finish_cloud("abc", "success")
        self.run_info.update(display_title="Saarang abc")
        record = self.store.recoverable_cloud(self.store.snapshot()["jobs"][0])
        with patch.object(cloud, "api", return_value=dict(self.run_info, run_attempt=2, conclusion="bad")):
            with self.assertRaises(cloud.CloudError):
                cloud.recover(record, store=self.store)
        self.assertFalse(Store(self.store.path).observe_attempt(self.run_info))

    def test_prior_ref_survives_next_ref_failure(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", head_branch="main")
        tagged = dict(self.run_info, id=456, head_branch=cloud.REF, conclusion="cancelled")
        self.store.observe_matches("abc", [self.run_info, tagged])
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        with patch.object(cloud, "api", self.api):
            cloud.resolve_legacy(self.store, self.store.pending_cloud(), 123)
        active = dict(self.run_info, id=789, status="queued", conclusion=None)
        page = json.dumps([{"total_count": 2, "workflow_runs": [self.run_info, active]}])
        with patch.object(cloud, "gh", side_effect=[page, cloud.CloudError("outage")]), \
                patch.object(cloud, "api", side_effect=[self.run_info, tagged, {}]):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
        self.assertIn(789, Store(self.store.path).duplicate_ids("abc"))

    def test_cancellation_attempted_for_all_matches(self):
        record = {"run": None, "head": self.head, "request": "abc", "sent": 1}
        self.run_info.update(display_title="Saarang abc", status="in_progress", conclusion=None)
        pages = json.dumps([{"total_count": 2, "workflow_runs": [self.run_info, dict(self.run_info, id=456)]}])
        with patch.object(cloud, "gh", return_value=pages), \
                patch.object(cloud, "api", side_effect=[cloud.CloudError("failed"), {}]) as api:
            self.assertIsNone(cloud.cancel(record))
            self.assertEqual(api.call_count, 2)

    def test_listing_outage_cancels_known_run_but_does_not_confirm(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        record = self.store.pending_cloud()
        self.run_info.update(display_title="Saarang abc", status="in_progress", conclusion=None)
        with patch.object(cloud, "gh", side_effect=cloud.CloudError("listing failed")), \
                patch.object(cloud, "api", side_effect=[self.run_info, {}]) as api:
            self.assertIsNone(cloud.cancel(record, self.store))
            self.assertTrue(api.call_args.args[0].endswith("/123/cancel"))

    def test_missing_duplicate_does_not_block_other_cancellations(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", status="in_progress", conclusion=None)
        self.store.record_duplicates("abc", [self.run_info, dict(self.run_info, id=456)])
        with patch.object(cloud, "api", side_effect=[{}, cloud.CloudError("unavailable")]) as api:
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            self.assertTrue(api.call_args_list[0].args[0].endswith("/123/cancel"))
            self.assertTrue(api.call_args_list[1].args[0].endswith("/456"))

    def test_recovery_persists_uncertainty_before_lookup(self):
        with patch.object(cloud, "api", self.api), patch.object(cloud, "download", side_effect=TimeoutError):
            fixture.advance(self.store, self.generation)
        record = self.store.recoverable_cloud(self.store.snapshot()["jobs"][0])
        with patch.object(cloud, "api", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                cloud.recover(record, store=self.store)
        self.assertIsNotNone(Store(self.store.path).pending_cloud())

    def test_stop_during_dispatch(self):
        def stop(path, payload=None, lock_fd=None):
            result = self.api(path, payload)
            if payload:
                self.store.power("off")
            return result
        with patch.object(cloud, "api", stop):
            self.assertFalse(fixture.advance(self.store, self.generation))
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "interrupted")
        record = self.store.pending_cloud()
        self.assertEqual(Store(self.store.path).cloud_candidate(record["request"]), 123)
        self.run_info["status"] = "in_progress"
        record["run"] = 123
        with patch.object(cloud, "api", side_effect=[self.run_info, {}]) as api:
            self.assertFalse(cloud.cancel(record))
            self.assertTrue(api.call_args.args[0].endswith("/123/cancel"))
        self.run_info["status"] = "completed"
        with patch.object(cloud, "api", self.api):
            self.assertTrue(cloud.cancel(record))

    def test_stop_between_reservation_and_send(self):
        original = self.store.reserve_cloud
        def stop(*args):
            record = original(*args)
            self.store.power("off")
            return record
        with patch.object(self.store, "reserve_cloud", stop), patch.object(cloud, "api", self.api):
            self.assertFalse(fixture.advance(self.store, self.generation))
        self.assertFalse(hasattr(self, "request"))
        record = Store(self.store.path, cloud_enabled=True).pending_cloud()
        self.assertEqual(cloud.cancel(record), "not dispatched")

    def test_recovery_finds_second_page(self):
        record = {"run": None, "head": self.head, "request": "abc", "sent": 1}
        self.run_info["display_title"] = "Saarang abc"
        pages = [{"total_count": 1, "workflow_runs": []}, {"total_count": 1, "workflow_runs": [self.run_info]}]
        with patch.object(cloud, "gh", return_value=json.dumps(pages)) as gh, patch.object(cloud, "api", self.api):
            self.assertEqual(cloud.cancel(record), "success")
            self.assertIn("--paginate", gh.call_args.args)

    def test_cancel_wrong_head_rejected(self):
        record = {"run": 123, "head": "b"*40, "request": "abc", "sent": 1}
        self.run_info.update(display_title="Saarang abc", conclusion="cancelled")
        with patch.object(cloud, "api", self.api):
            with self.assertRaises(cloud.CloudError):
                cloud.find_run(record)
            with self.assertRaises(cloud.CloudError):
                cloud.cancel(record)

    def test_offline_local_work_after_cloud_job(self):
        self.store.power("off")
        local = Store(self.store.path)
        local.file(fixture.TASK)
        fixture.advance(local, local.power("on"))
        self.assertEqual(local.snapshot()["jobs"][0]["state"], "design")

    def test_quit_reconciles_pending_job(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.run_info.update(display_title="Saarang abc", conclusion="cancelled")
        with patch.object(cloud, "api", self.api):
            runner = Runner(self.store.path, cloud_enabled=True)
            runner.close()
        self.assertIsNone(self.store.pending_cloud())
        self.assertEqual(self.store.snapshot()["jobs"][0]["cloud"]["conclusion"], "cancelled")

    def test_replaced_worker_tag_rejected_before_dispatch(self):
        self.head = "a" * 40
        with patch.object(cloud, "api", self.api):
            fixture.advance(self.store, self.generation)
        self.assertFalse(hasattr(self, "request"))
        self.assertIsNone(self.store.pending_cloud())
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")

    def test_crash_after_send_marker_can_be_acknowledged(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.power("off")
        reopened = Store(self.store.path, cloud_enabled=True)
        with self.assertRaises(Conflict):
            reopened.power("on")
        job = reopened.snapshot()["jobs"][0]
        with self.assertRaises(Conflict):
            reopened.act(job["id"], "resume", job["approval"])
        reopened.acknowledge_missing("abc")
        self.assertIsNone(reopened.pending_cloud())
        self.assertEqual(reopened.snapshot()["events"][0]["kind"], "operator confirmed absent")
        self.assertIsNone(reopened.claim(reopened.power("on")))

    def test_repair_wrong_persisted_id(self):
        from saarang.__main__ import main
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 456)
        self.run_info.update(display_title="Saarang abc")
        self.store.observe_matches("abc", [self.run_info])
        args = ["saarang", "repair-run", "--db", str(self.store.path), "--request", "abc", "--run", "123"]
        wrong = dict(self.run_info, id=456, display_title="unrelated")
        with patch.object(sys, "argv", args), patch.object(cloud, "api", side_effect=[wrong, self.run_info]):
            main()
        record = self.store.pending_cloud()
        self.assertEqual(record["run"], 123)
        self.assertEqual(self.store.duplicate_ids("abc"), [123])
        with patch.object(cloud, "api", self.api):
            self.assertEqual(cloud.cancel(record, self.store), "success")
        self.assertEqual(self.store.snapshot()["events"][0]["kind"], "cloud link corrected")

    def test_repair_preserves_attempt_without_ref(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 456)
        with self.store.transaction() as db:
            db.execute("INSERT INTO observed_attempts VALUES (456,2)")
        self.run_info.update(display_title="Saarang abc")
        self.store.repair_cloud_link(self.store.pending_cloud(), self.run_info)
        reopened = Store(self.store.path)
        self.assertIn(456, reopened.duplicate_ids("abc"))
        with self.assertRaises(Conflict):
            reopened.retire_unverified("abc", 456)
        with patch.object(cloud, "api", side_effect=[self.run_info, cloud.CloudError("Unavailable")]):
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))

    def test_repair_rejects_active_run(self):
        from saarang.__main__ import main
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.run_info.update(display_title="Saarang abc", status="in_progress", conclusion=None, run_attempt=2)
        args = ["saarang", "repair-run", "--db", str(self.store.path), "--request", "abc", "--run", "456"]
        with patch.object(sys, "argv", args), patch.object(cloud, "api", self.api):
            with self.assertRaises(SystemExit):
                main()
        self.assertEqual(self.store.pending_cloud()["run"], 123)
        self.run_info.update(status="completed", conclusion="success", run_attempt=1)
        reopened = Store(self.store.path)
        with patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))

    def test_exclusion_is_scoped_to_the_current_dispatch(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "first", self.head)
        self.store.mark_sent(token, "first")
        self.store.link_cloud("first", 123)
        self.run_info.update(display_title="Saarang first")
        self.store.observe_matches("first", [self.run_info])
        self.store.finish_cloud("first", "success")
        self.store.reserve_cloud(token, "second", self.head)
        self.store.mark_sent(token, "second")
        self.store.link_cloud("second", 456)
        self.store.record_unresolved("second", dict(self.run_info, display_title=None))
        with self.store.transaction() as db:
            db.execute("DELETE FROM verified_runs")
            db.execute("PRAGMA user_version=2")
        reopened = Store(self.store.path)
        reopened.retire_unverified("second", 123)
        self.assertIn(123, reopened.duplicate_ids("first"))
        self.assertEqual(reopened.duplicate_ids("second"), [])

    def test_legacy_timeout_cancels_candidate_with_observed_ref(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.store.record_candidate("abc", 456)
        other = dict(self.run_info, id=456, display_title="Saarang abc", status="queued", conclusion=None)
        self.store.observe_attempt(other)
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        with patch.object(cloud, "api", side_effect=[TimeoutError(), other, {}]) as api:
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            self.assertTrue(api.call_args.args[0].endswith("/456/cancel"))

    def test_legacy_lookup_failure_does_not_prevent_duplicate_cancellation(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.run_info.update(display_title="Saarang abc", status="queued", conclusion=None)
        other = dict(self.run_info, id=456)
        self.store.record_unresolved("abc", dict(other, display_title=None))
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        with patch.object(cloud, "api", side_effect=[TimeoutError(), other, {}]) as api:
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            self.assertTrue(api.call_args.args[0].endswith("/456/cancel"))

    def test_duplicate_runs_wait_for_all_terminations(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc")
        active = dict(self.run_info, id=456, status="in_progress", conclusion=None)
        record = self.store.pending_cloud()
        with patch.object(cloud, "gh", return_value=json.dumps([{"total_count": 2, "workflow_runs": [self.run_info, active]}])), \
                patch.object(cloud, "api", side_effect=[self.run_info, {}]) as api:
            self.assertIsNone(cloud.cancel(record, self.store))
            self.assertTrue(api.call_args.args[0].endswith("/456/cancel"))
        with patch.object(cloud, "gh", return_value=json.dumps([{"total_count": 1, "workflow_runs": [self.run_info]}])), \
                patch.object(cloud, "api", side_effect=[self.run_info, active, {}]):
            self.assertIsNone(cloud.cancel(record, self.store))
        active.update(status="completed", conclusion="cancelled")
        self.store.power("off")
        with self.assertRaises(Conflict):
            self.store.acknowledge_missing("abc")
        with patch.object(cloud, "gh", return_value=json.dumps([{"total_count": 2, "workflow_runs": [self.run_info, active]}])), \
                patch.object(cloud, "api", side_effect=[self.run_info, active]):
            self.assertEqual(cloud.cancel(record, self.store), "duplicate runs terminated")

    def test_rerun_cannot_reuse_evidence(self):
        self.run_info["run_attempt"] = 2
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh") as gh:
            fixture.advance(self.store, self.generation)
            self.assertFalse(any("download" in call.args for call in gh.call_args_list))
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")

    def test_recovery_rejects_new_attempt_during_download(self):
        self.request = "abc"
        self.run_info["display_title"] = "Saarang abc"
        record = {"run": 123, "request": "abc", "head": self.head}
        with patch.object(cloud, "api", side_effect=[self.run_info, dict(self.run_info, run_attempt=2)]), \
                patch.object(cloud, "gh", self.artifact):
            with self.assertRaises(cloud.CloudError):
                cloud.recover(record)

    def test_cancel_discovers_late_duplicate_after_link(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.run_info.update(display_title="Saarang abc")
        active = dict(self.run_info, id=456, status="queued", conclusion=None)
        pages = json.dumps([{"total_count": 2, "workflow_runs": [self.run_info, active]}])
        with patch.object(cloud, "gh", return_value=pages), patch.object(cloud, "api", side_effect=[self.run_info, {}]) as api:
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            self.assertTrue(api.call_args.args[0].endswith("/456/cancel"))
        self.assertEqual(set(self.store.duplicate_ids("abc")), {123, 456})

    def test_takeover_serialized_with_dispatch(self):
        submitted, release, taken = threading.Event(), threading.Event(), threading.Event()
        def delay(path, payload=None, lock_fd=None):
            result = self.api(path, payload, lock_fd)
            if payload:
                submitted.set()
                release.wait(3)
            elif path.endswith("/runs/123"):
                taken.wait(2)
            return result
        def take():
            job = self.store.snapshot()["jobs"][0]
            self.store.act(job["id"], "takeover", job["approval"])
            taken.set()
        with patch.object(cloud, "api", delay):
            worker = threading.Thread(target=fixture.advance, args=(self.store, self.generation))
            worker.start()
            self.assertTrue(submitted.wait(2))
            operator = threading.Thread(target=take)
            operator.start()
            self.assertFalse(taken.wait(0.1))
            release.set()
            operator.join(3)
            worker.join(3)
        self.assertTrue(taken.is_set())
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "held")

    def test_off_retry_precedes_provider_recovery(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        with patch.object(cloud, "cancel", side_effect=cloud.CloudError("outage")):
            runner = Runner(self.store.path, cloud_enabled=True)
            runner.stopping = True
            runner.wake.set()
            deadline = time.monotonic() + 3
            while runner.stopping and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(runner.stopping)
        with patch.object(cloud, "cancel", return_value="cancelled"):
            runner.close()

    def test_active_duplicate_during_completion_keeps_pending(self):
        def listing(*args):
            if "--paginate" in args:
                duplicate = dict(self.run_info, id=456, status="queued", conclusion=None)
                return json.dumps([{"total_count": 2, "workflow_runs": [self.run_info, duplicate]}])
            return self.artifact(*args)
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", listing):
            fixture.advance(self.store, self.generation)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")
        self.assertIsNotNone(self.store.pending_cloud())

    def test_contradictory_listing_keeps_pending(self):
        def listing(*args):
            if "--paginate" in args:
                rerun = dict(self.run_info, run_attempt=2, status="in_progress", conclusion=None)
                return json.dumps([{"total_count": 1, "workflow_runs": [rerun]}])
            return self.artifact(*args)
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", listing):
            fixture.advance(self.store, self.generation)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")
        self.assertIsNotNone(self.store.pending_cloud())

    def test_partial_listing_retains_active_duplicate_across_restart(self):
        def listing(*args):
            if "--paginate" in args:
                duplicate = dict(self.run_info, id=456, status="queued", conclusion=None)
                return json.dumps([{"total_count": 3, "workflow_runs": [self.run_info, duplicate]}])
            return self.artifact(*args)
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", listing):
            fixture.advance(self.store, self.generation)
        reopened = Store(self.store.path, cloud_enabled=True)
        record = reopened.pending_cloud()
        self.assertEqual(set(reopened.duplicate_ids(record["request"])), {123, 456})
        duplicate = dict(self.run_info, id=456, status="queued", conclusion=None)
        with patch.object(cloud, "api", side_effect=[self.run_info, duplicate, {}]) as api:
            self.assertIsNone(cloud.cancel(record, reopened))
            self.assertTrue(api.call_args.args[0].endswith("/456/cancel"))

    def test_partial_listing_attempt_survives_restart(self):
        def listing(*args):
            if "--paginate" in args:
                rerun = dict(self.run_info, run_attempt=2, status="queued", conclusion=None)
                return json.dumps([{"total_count": 2, "workflow_runs": [rerun]}])
            return self.artifact(*args)
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", listing):
            fixture.advance(self.store, self.generation)
        reopened = Store(self.store.path, cloud_enabled=True)
        with patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))

    def test_missing_linked_run_is_not_terminal(self):
        self.run_info.update(display_title="Saarang abc")
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        record = self.store.pending_cloud()
        with patch.object(cloud, "gh", return_value='[{"total_count": 0, "workflow_runs": []}]'), \
                patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(record, self.store))

    def test_newly_observed_candidate_prevents_completion(self):
        from saarang.__main__ import main
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.record_candidate("abc", 456)
        self.run_info.update(display_title="Saarang abc")
        other = dict(self.run_info, id=456, head_sha="a"*40, run_attempt=2)
        with patch.object(cloud, "api", side_effect=[other, self.run_info]):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
        self.assertIn(456, Store(self.store.path).duplicate_ids("abc"))
        args = ["saarang", "exclude-unrelated", "--db", str(self.store.path), "--request", "abc", "--run", "456"]
        with patch.object(sys, "argv", args), patch.object(cloud, "api", return_value=other):
            main()
        reopened = Store(self.store.path)
        self.assertIsNone(reopened.cloud_candidate("abc"))
        with patch.object(cloud, "api", self.api):
            self.assertEqual(cloud.cancel(reopened.pending_cloud(), reopened), "success")

    def test_candidate_attempt_survives_wrong_title_and_restart(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.record_candidate("abc", 123)
        self.run_info.update(display_title="Saarang abc")
        wrong = dict(self.run_info, run_attempt=2, display_title="Other", status="queued", conclusion=None)
        pages = json.dumps([{"total_count": 1, "workflow_runs": [wrong]}])
        with patch.object(cloud, "gh", return_value=pages), patch.object(cloud, "api", return_value=wrong):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
        reopened = Store(self.store.path)
        with patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))

    def test_unbound_legacy_cancels_verified_candidate_without_linking(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.record_candidate("abc", 123)
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        self.run_info.update(display_title="Saarang abc", status="queued", conclusion=None)
        with patch.object(cloud, "api", self.api), patch.object(cloud, "request_cancellation") as cancel:
            with self.assertRaises(cloud.CloudError):
                cloud.cancel(self.store.pending_cloud(), self.store)
            cancel.assert_called_once_with(123, self.store)
        self.assertIsNone(self.store.pending_cloud()["run"])

    def test_missing_candidate_is_not_terminal(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.record_candidate("abc", 123)
        self.run_info.update(display_title="Saarang abc")
        with patch.object(cloud, "gh", return_value='[{"total_count": 0, "workflow_runs": []}]'), \
                patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))

    def test_candidate_observation_retained_across_restart(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.record_candidate("abc", 123)
        self.run_info.update(display_title="Saarang abc")
        with patch.object(cloud, "gh", return_value='[{"total_count": 0, "workflow_runs": []}]'), \
                patch.object(cloud, "api", side_effect=[dict(self.run_info, run_attempt=2), self.run_info]):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
        reopened = Store(self.store.path)
        with patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))

    def test_candidate_and_separate_listed_run_survive_restart(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.record_candidate("abc", 123)
        self.run_info.update(display_title="Saarang abc", status="queued", conclusion=None)
        pages = json.dumps([{"total_count": 1, "workflow_runs": [dict(self.run_info, id=456)]}])
        with patch.object(cloud, "gh", return_value=pages), \
                patch.object(cloud, "api", side_effect=[self.run_info, {}, {}]):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
        reopened = Store(self.store.path)
        self.assertEqual(set(reopened.duplicate_ids("abc")), {123, 456})

    def test_recovery_observes_active_attempt_before_rejecting(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.store.finish_cloud("abc", "success")
        self.run_info.update(display_title="Saarang abc")
        record = self.store.recoverable_cloud(self.store.snapshot()["jobs"][0])
        with patch.object(cloud, "api", return_value=dict(self.run_info, run_attempt=2, status="queued", conclusion=None)):
            with self.assertRaises(cloud.CloudError):
                cloud.recover(record, store=self.store)
        reopened = Store(self.store.path)
        with patch.object(cloud, "api", self.api):
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))

    def test_earlier_attempt_after_initial_probe_is_rejected(self):
        def api(path, payload=None, lock_fd=None):
            result = self.api(path, payload)
            if path.endswith("/runs/123") and not hasattr(self, "seen_first"):
                self.seen_first = True
                return dict(result, run_attempt=2)
            return result
        with patch.object(cloud, "api", api), patch.object(cloud, "gh", self.artifact):
            fixture.advance(self.store, self.generation)
        self.assertIsNotNone(self.store.pending_cloud())
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")

    def test_ambiguous_discovery_persists_ids(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc")
        duplicate = dict(self.run_info, id=456, status="queued", conclusion=None)
        pages = json.dumps([{"total_count": 2, "workflow_runs": [self.run_info, duplicate]}])
        with patch.object(cloud, "gh", return_value=pages):
            with self.assertRaises(cloud.CloudError):
                cloud.find_run(self.store.pending_cloud(), store=self.store)
        self.assertEqual(set(self.store.duplicate_ids("abc")), {123, 456})

    def test_rerun_during_download_keeps_pending(self):
        def download(*args):
            self.artifact(*args)
            self.run_info.update(status="in_progress", conclusion=None, run_attempt=2)
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", download):
            fixture.advance(self.store, self.generation)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")
        self.assertIsNotNone(self.store.pending_cloud())

    def test_unbound_legacy_requires_operator_run_selection(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        with self.store.transaction() as db:
            db.execute("DROP TABLE dispatch_refs")
            db.execute("PRAGMA user_version=1")
        reopened = Store(self.store.path, cloud_enabled=True)
        record = reopened.pending_cloud()
        self.run_info.update(display_title="Saarang abc", head_branch="main")
        with patch.object(cloud, "gh", return_value=json.dumps([{"total_count": 1, "workflow_runs": [self.run_info]}])):
            with self.assertRaises(cloud.CloudError):
                cloud.cancel(record, reopened)
        self.assertIsNone(reopened.pending_cloud()["run"])
        with patch.object(cloud, "api", self.api):
            cloud.resolve_legacy(reopened, record, 123)
            self.assertEqual(cloud.cancel(reopened.pending_cloud(), reopened), "success")

    def test_legacy_absence_acknowledged_through_cli(self):
        from saarang.__main__ import main
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "old", self.head)
        with self.store.transaction() as db:
            db.execute("DROP TABLE dispatch_refs")
            db.execute("PRAGMA user_version=0")
        params = ["saarang", "acknowledge-missing", "--db", str(self.store.path), "--request", "old"]
        with patch.object(sys, "argv", params), patch.object(cloud, "gh", return_value='[{"total_count": 0, "workflow_runs": []}]'):
            main()
        self.assertIsNone(self.store.pending_cloud())
        self.assertEqual(self.store.snapshot()["mode"], "off")

    def test_operator_discovery_is_durable_before_rejection(self):
        from saarang.__main__ import main
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", status="queued", conclusion=None)
        args = ["saarang", "acknowledge-missing", "--db", str(self.store.path), "--request", "abc"]
        with patch.object(sys, "argv", args), patch.object(cloud, "gh", self.list_runs):
            with self.assertRaises(SystemExit):
                main()
        reopened = Store(self.store.path)
        self.assertEqual(reopened.duplicate_ids("abc"), [123])
        with self.assertRaises(Conflict):
            reopened.acknowledge_missing("abc")

    def test_offline_exit_reports_pending_cloud_job(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        with patch.object(cloud, "gh") as gh:
            runner = Runner(self.store.path)
            with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                runner.close()
            gh.assert_not_called()
        self.assertIsNotNone(self.store.pending_cloud())

    def test_shutdown_retries_after_database_and_provider_errors(self):
        runner = Runner(self.store.path, cloud_enabled=True)
        runner.closed.set()
        runner.wake.set()
        runner.thread.join()
        token = self.store.claim(self.store.power("on"))
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        errors = [subprocess.TimeoutExpired("gh", 15), cloud.CloudError("temporary"), "cancelled"]
        power = runner.store.power
        def fail_once(mode):
            if not hasattr(self, "failed"):
                self.failed = True
                raise sqlite3.OperationalError("busy")
            return power(mode)
        with patch.object(runner.store, "power", side_effect=fail_once), \
                patch.object(cloud, "cancel", side_effect=errors), patch("saarang.server.time.sleep"):
            runner.close()
        self.assertIsNone(self.store.pending_cloud())
        self.assertTrue(runner.owner.closed)
        self.assertEqual(self.store.snapshot()["mode"], "off")
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "interrupted")

    def test_timeout_does_not_kill_recovery_thread(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", conclusion="cancelled")
        with patch.object(cloud, "api", self.api), \
                patch.object(cloud, "gh", side_effect=[subprocess.TimeoutExpired("gh", 15),
                          json.dumps([{"total_count": 1, "workflow_runs": [self.run_info]}])]):
            runner = Runner(self.store.path, cloud_enabled=True)
            try:
                deadline = time.monotonic() + 4
                while self.store.pending_cloud() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(runner.thread.is_alive())
                self.assertIsNone(self.store.pending_cloud())
                self.assertEqual(self.store.snapshot()["jobs"][0]["cloud"]["run"], 123)
            finally:
                runner.close()

    def test_migration_preserves_pending_dispatch(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "old", self.head)
        with self.store.transaction() as db:
            db.execute("DROP TABLE sent_dispatches")
            db.execute("DROP TABLE dispatch_inputs")
            db.execute("DROP TABLE dispatch_refs")
            db.execute("PRAGMA user_version=0")
        for _ in range(2):
            reopened = Store(self.store.path, cloud_enabled=True)
            self.assertEqual(reopened.pending_cloud()["sent"], 1)
        reopened.finish_cloud("old", "success")
        with self.assertRaises(Conflict):
            reopened.recoverable_cloud(reopened.snapshot()["jobs"][0])
        reopened.power("off")
        job = reopened.snapshot()["jobs"][0]
        reopened.act(job["id"], "resume", job["approval"])
        generation = reopened.power("on")
        fixture.advance(reopened, generation)
        failed = reopened.snapshot()["jobs"][0]
        self.assertEqual(failed["state"], "failed")
        reopened.act(failed["id"], "fresh", failed["approval"])
        self.assertIsNone(reopened.recoverable_cloud(reopened.snapshot()["jobs"][0]))

    def test_invalid_dispatch_id_retains_correlation_recovery(self):
        for identifier in (2**63, "invalid", True, -1):
            with self.assertRaises(cloud.CloudError):
                cloud.check_run_id(identifier)
        def invalid(path, payload=None, lock_fd=None):
            if payload:
                return {"workflow_run_id": "invalid"}
            return self.api(path)
        with patch.object(cloud, "api", invalid):
            fixture.advance(self.store, self.generation)
        self.assertIsNone(self.store.pending_cloud()["run"])

    def test_wrong_run_id_recovers_by_correlation(self):
        def misroute(path, payload=None, lock_fd=None):
            if payload:
                self.api(path, payload)
                return {"workflow_run_id": 456}
            if path.endswith("/runs/456"):
                return dict(self.run_info, id=456, display_title="other")
            return self.api(path)
        with patch.object(cloud, "api", misroute):
            fixture.advance(self.store, self.generation)
        record = self.store.pending_cloud()
        self.assertIsNone(record["run"])
        with patch.object(cloud, "gh", return_value=json.dumps([{"total_count": 1, "workflow_runs": [self.run_info]}])), \
                patch.object(cloud, "api", misroute):
            self.assertEqual(cloud.cancel(record, self.store), "success")
        self.assertEqual(self.store.pending_cloud()["run"], 123)

    def test_legacy_main_run_reconciles(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "old", self.head)
        self.store.mark_sent(token, "old")
        self.store.link_cloud("old", 123)
        with self.store.transaction() as db:
            db.execute("DROP TABLE dispatch_refs")
            db.execute("PRAGMA user_version=1")
        self.run_info.update(display_title="Saarang old", head_branch="main",
                             head_sha=self.head, conclusion="cancelled")
        with patch.object(cloud, "api", self.api):
            runner = Runner(self.store.path, cloud_enabled=True)
            runner.close()
        self.assertIsNone(self.store.pending_cloud())
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT ref FROM dispatch_refs").fetchone()[0], "main")

    def test_historical_evidence_detects_other_ref(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        self.run_info.update(display_title="Saarang abc", head_branch="main")
        with patch.object(cloud, "api", return_value=self.run_info):
            cloud.resolve_legacy(self.store, self.store.pending_cloud(), 123)
        self.store.finish_cloud("abc", "success")
        reopened = Store(self.store.path)
        record = reopened.recoverable_cloud(reopened.snapshot()["jobs"][0])
        other = dict(self.run_info, id=456, head_branch=cloud.REF, status="queued", conclusion=None)
        pages = [json.dumps([{"total_count": 1, "workflow_runs": [item]}]) for item in (self.run_info, other)]
        with patch.object(cloud, "gh", side_effect=pages), patch.object(cloud, "api", self.api), \
                patch.object(cloud, "download", return_value={}):
            with self.assertRaises(cloud.CloudError):
                cloud.recover(record, lambda: True, reopened)
        self.assertIsNotNone(reopened.pending_cloud())
        self.assertIn(456, reopened.duplicate_ids("abc"))

    def test_recover_main_evidence_uses_persisted_ref(self):
        token = self.store.claim(self.generation)
        self.request = "historical"
        self.store.reserve_cloud(token, self.request, self.head)
        self.store.mark_sent(token, self.request)
        self.store.link_cloud(self.request, 123)
        self.store.finish_cloud(self.request, "success")
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='main'")
        self.run_info.update(display_title="Saarang historical", head_branch="main")
        record = self.store.recoverable_cloud(self.store.snapshot()["jobs"][0])
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", self.artifact):
            self.assertTrue(cloud.recover(record)["passed"])

    def test_active_build_shutdown_is_bounded(self):
        started, release = threading.Event(), threading.Event()
        def delay(*args):
            started.set()
            release.wait(3)
            return {}
        with patch.object(cloud, "dispatch", side_effect=delay):
            runner = Runner(self.store.path, cloud_enabled=True)
            runner.shutdown_timeout = 0.15
            runner.power("on")
            self.assertTrue(started.wait(2))
            start = time.monotonic()
            try:
                with self.assertRaises(RuntimeError):
                    runner.close()
                self.assertLess(time.monotonic() - start, 1)
                self.assertFalse(runner.owner.closed)
            finally:
                release.set()
                runner.thread.join(3)
            self.assertEqual(self.store.snapshot()["mode"], "off")
            self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "interrupted")

    def test_invalid_terminal_conclusion_stays_pending(self):
        self.run_info["conclusion"] = ""
        with patch.object(cloud, "api", self.api):
            fixture.advance(self.store, self.generation)
        self.assertIsNotNone(self.store.pending_cloud())

    def test_tagged_dispatch_cannot_cancel_unverified_main_run(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.observe_attempt(dict(self.run_info, id=456, head_branch="main"))
        self.store.observe_matches("abc", [], [456])
        reopened = Store(self.store.path)
        other = dict(self.run_info, display_title="Saarang abc", id=456, head_branch="main",
                     status="queued", conclusion=None)
        with patch.object(cloud, "gh", return_value='[{"total_count":0,"workflow_runs":[]}]'), \
                patch.object(cloud, "api", return_value=other), \
                patch.object(cloud, "request_cancellation") as cancel:
            self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))
            cancel.assert_not_called()
        self.assertIsNone(reopened.pending_cloud()["run"])

    def test_unrelated_main_run_cannot_clear_tagged_dispatch(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.run_info.update(display_title="Saarang abc", head_branch="main")
        with patch.object(cloud, "gh", return_value=json.dumps([{"total_count": 1, "workflow_runs": [self.run_info]}])):
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
        self.assertIsNotNone(self.store.pending_cloud())

    def test_missing_title_retains_known_attempt(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.run_info.update(display_title="Saarang abc")
        for attempt, fields in enumerate(({"display_title": None}, {"head_sha": "invalid"},
                                         {"display_title": "Unexpected title"}), start=2):
            malformed = dict(self.run_info, run_attempt=attempt, **fields)
            pages = json.dumps([{"total_count": 1, "workflow_runs": [malformed]}])
            with patch.object(cloud, "gh", return_value=pages), patch.object(cloud, "api", side_effect=cloud.CloudError):
                self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            reopened = Store(self.store.path)
            self.assertFalse(reopened.observe_attempt(dict(self.run_info, run_attempt=attempt-1)))
            with patch.object(cloud, "api", self.api):
                self.assertIsNone(cloud.cancel(reopened.pending_cloud(), reopened))

    def test_stopped_supervisor_cannot_leave_cli_holding_lock(self):
        root = self.store.path.parent
        script = root / "fake-gh"
        script.write_text("#!" + sys.executable + "\nimport os, time, signal\n"
                          "os.kill(os.getppid(), signal.SIGSTOP)\ntime.sleep(60)\n")
        script.chmod(0o700)
        lock = self.store.path.with_name(self.store.path.name + ".worker.lock")
        with lock.open("a") as handle, patch.object(cloud.shutil, "which", return_value=str(script)):
            fcntl.flock(handle, fcntl.LOCK_EX)
            token = cloud.shutdown_deadline.set(time.monotonic() + 1)
            start = time.monotonic()
            try:
                with self.assertRaisesRegex(cloud.CloudError, "timed out"):
                    cli("api", "test", payload={}, lock_fd=handle.fileno())
            finally:
                cloud.shutdown_deadline.reset(token)
            self.assertLess(time.monotonic() - start, 3)
        with lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_orphaned_dispatch_cli_retains_worker_lock(self):
        root = self.store.path.parent
        script = root / "fake-gh"
        script.write_text("#!" + sys.executable + "\nimport time\nfrom pathlib import Path\n"
                          "Path(__file__).with_name('ready').touch()\ntime.sleep(60)\n")
        script.chmod(0o700)
        lock = self.store.path.with_name(self.store.path.name + ".worker.lock")
        host = """
import fcntl, sys
import time
from saarang import cloud
from unittest.mock import patch
with open(sys.argv[1], "a") as handle, patch.object(cloud.shutil, "which", return_value=sys.argv[2]):
    fcntl.flock(handle, fcntl.LOCK_EX)
    cloud.shutdown_deadline.set(time.monotonic() + 2)
    cloud.api("test", {}, lock_fd=handle.fileno())
"""
        process = subprocess.Popen([sys.executable, "-c", host, str(lock), str(script)])
        try:
            deadline = time.monotonic() + 15
            while not (root / "ready").exists() and time.monotonic() < deadline and process.poll() is None:
                time.sleep(0.01)
            self.assertTrue((root / "ready").exists())
        finally:
            process.kill()
            process.wait()
        with lock.open("a") as handle:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deadline = time.monotonic() + 4
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)

    def test_shutdown_cancels_until_confirmed(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.run_info.update(display_title="Saarang abc", status="in_progress", conclusion=None)
        terminal = dict(self.run_info, status="completed", conclusion="cancelled")
        pages = [json.dumps([{"total_count": 1, "workflow_runs": [item]}]) for item in (self.run_info, terminal)]
        with patch.object(cloud, "gh", side_effect=pages), \
                patch.object(cloud, "api", side_effect=[{}, terminal]) as api:
            runner = Runner(self.store.path, cloud_enabled=True)
            runner.close()
        self.assertTrue(api.call_args_list[0].args[0].endswith("/cancel"))
        self.assertIsNone(self.store.pending_cloud())
        self.assertEqual(self.store.snapshot()["jobs"][0]["cloud"]["conclusion"], "cancelled")

    def test_shutdown_deadline_retains_pending_dispatch(self):
        runner = Runner(self.store.path, cloud_enabled=True)
        runner.closed.set()
        runner.wake.set()
        runner.thread.join()
        token = self.store.claim(self.store.power("on"))
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        runner.shutdown_timeout = 0.2
        with patch.object(cloud, "cancel", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                runner.close()
        deadline = time.monotonic() + 1
        while not runner.owner.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(runner.owner.closed)
        reopened = Store(self.store.path, cloud_enabled=True)
        with self.assertRaises(Conflict):
            reopened.power("on")
        with patch.object(cloud, "cancel", return_value="cancelled"):
            recovery = Runner(self.store.path, cloud_enabled=True)
            recovery.close()
        self.assertIsNone(reopened.pending_cloud())

    def test_shutdown_retains_ownership_while_worker_is_active(self):
        started, release = threading.Event(), threading.Event()
        def delay(*args):
            started.set()
            release.wait(3)
            return None
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        with patch.object(cloud, "cancel", side_effect=delay):
            runner = Runner(self.store.path, cloud_enabled=True)
            runner.shutdown_timeout = 0.15
            self.assertTrue(started.wait(2))
            try:
                with self.assertRaises(RuntimeError):
                    runner.close()
                with self.assertRaises(RuntimeError):
                    Runner(self.store.path, cloud_enabled=True)
            finally:
                release.set()
                runner.thread.join(3)
            deadline = time.monotonic() + 1
            while not runner.owner.closed and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(runner.owner.closed)
        self.assertIsNotNone(self.store.pending_cloud())

    def test_desktop_pipe_closes_during_dispatch(self):
        root = self.store.path.parent
        fixture_cli = root / "fake_cli.py"
        fixture_cli.write_text(f"""import json, sys, time
from pathlib import Path
root = Path({str(root)!r})
if "/commits/" in sys.argv[2]:
    print(json.dumps({{"sha": "{self.head}"}}))
elif "/dispatches" in sys.argv[2]:
    request = json.load(sys.stdin)["inputs"]["request"]
    with (root / "requests").open("a") as log:
        print(request, file=log)
    while not (root / "release").exists():
        time.sleep(0.02)
else:
    run = {self.run_info!r}
    run["display_title"] = "Saarang " + (root / "requests").read_text().strip()
    if "--paginate" in sys.argv:
        print(json.dumps([{{"total_count": 1, "workflow_runs": [run]}}]))
    else:
        print(json.dumps(run))
""")
        host = """
import sys, subprocess
from pathlib import Path
from unittest.mock import patch
from saarang import server
run = subprocess.Popen
def launch(command, **kwargs):
    if "fixture-gh" in command:
        index = command.index("fixture-gh")
        command[index:index+1] = [sys.executable, sys.argv[2]]
    return run(command, **kwargs)
server.Runner.shutdown_timeout = 0.5
start = server.create_server
def create(*args):
    instance = start(*args)
    if sys.argv[3] == "on":
        store = instance.runner.store
        job = store.file(server.fixture.TASK, executor="cloud")
        generation = store.power("on")
        server.fixture.advance(store, generation)
        store.act(job, "approve", store.snapshot()["jobs"][0]["approval"])
        instance.runner.power("on")
    return instance
with patch.object(server, "create_server", create), patch("shutil.which", return_value="fixture-gh"), \
        patch("subprocess.Popen", launch):
    server.serve(Path(sys.argv[1]), desktop=True, cloud_enabled=True)
"""
        journal = root / "desktop.sqlite"
        command = [sys.executable, "-c", host, str(journal), str(fixture_cli)]
        with subprocess.Popen([*command, "on"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE) as process:
            try:
                deadline = time.monotonic() + 15
                while not (root / "requests").exists() and time.monotonic() < deadline:
                    if process.poll() is not None:
                        self.fail(process.stderr.read().decode())
                    time.sleep(0.02)
                if not (root / "requests").exists():
                    self.fail("Desktop process did not dispatch the fixture")
                process.stdin.close()
                self.assertNotEqual(process.wait(4), 0)
                self.assertIn(b"unconfirmed", process.stderr.read())
                self.assertIsNotNone(Store(journal).pending_cloud())
                lock_path = journal.with_name(journal.name + ".worker.lock")
                with lock_path.open("a") as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                (root / "release").touch()
                if process.poll() is None:
                    process.kill()
        subprocess.run([*command, "off"], input=b"", capture_output=True, timeout=10, check=True)
        self.assertEqual(len((root / "requests").read_text().splitlines()), 1)
        self.assertIsNone(Store(journal).pending_cloud())
        self.assertEqual(Store(journal).snapshot()["mode"], "off")

    def test_restart_after_shutdown_during_dispatch(self):
        submitted, release = threading.Event(), threading.Event()
        calls = []
        def delay(path, payload=None, lock_fd=None):
            result = self.api(path, payload, lock_fd)
            if payload:
                calls.append(path)
                submitted.set()
                release.wait(3)
            return result
        with patch.object(cloud, "api", delay):
            runner = Runner(self.store.path, cloud_enabled=True)
            runner.shutdown_timeout = 0.2
            runner.power("on")
            self.assertTrue(submitted.wait(2))
            try:
                with self.assertRaises(RuntimeError):
                    runner.close()
                self.assertFalse(runner.owner.closed)
                self.assertIsNotNone(self.store.pending_cloud())
            finally:
                release.set()
                runner.thread.join(3)
            deadline = time.monotonic() + 2
            while not runner.owner.closed and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(runner.owner.closed)
            pages = json.dumps([{"total_count": 1, "workflow_runs": [self.run_info]}])
            with patch.object(cloud, "gh", return_value=pages):
                recovered = Runner(self.store.path, cloud_enabled=True)
                recovered.close()
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self.store.pending_cloud())
        self.assertEqual(self.store.snapshot()["mode"], "off")
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "interrupted")

    def test_legacy_candidate_is_checked_before_binding_ref(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.store.record_candidate("abc", 456)
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        self.run_info.update(display_title="Saarang abc", head_branch="main")
        other = dict(self.run_info, id=456, head_branch=cloud.REF, status="queued", conclusion=None)
        pages = [json.dumps([{"total_count": 1, "workflow_runs": [item]}]) for item in (self.run_info, other)]
        with patch.object(cloud, "gh", side_effect=pages), \
                patch.object(cloud, "api", side_effect=[other, self.run_info, self.run_info, {}]) as api:
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            self.assertTrue(api.call_args.args[0].endswith("/456/cancel"))

    def test_legacy_candidate_outage_still_cancels_known_match(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.link_cloud("abc", 123)
        self.store.record_candidate("abc", 456)
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        self.run_info.update(display_title="Saarang abc", status="queued", conclusion=None)
        with patch.object(cloud, "api", side_effect=[TimeoutError(), self.run_info, TimeoutError(), {}]) as api:
            self.assertIsNone(cloud.cancel(self.store.pending_cloud(), self.store))
            self.assertTrue(api.call_args.args[0].endswith("/123/cancel"))
        self.assertEqual(Store(self.store.path).pending_cloud()["ref"], "legacy")

    def test_link_legacy_preserves_candidate_on_other_ref(self):
        token = self.store.claim(self.generation)
        self.store.reserve_cloud(token, "abc", self.head)
        self.store.mark_sent(token, "abc")
        self.store.record_candidate("abc", 456)
        with self.store.transaction() as db:
            db.execute("UPDATE dispatch_refs SET ref='legacy'")
        self.run_info.update(display_title="Saarang abc", head_branch="main")
        other = dict(self.run_info, id=456, head_branch=cloud.REF, status="queued", conclusion=None)
        with patch.object(cloud, "api", side_effect=[self.run_info, other]):
            cloud.resolve_legacy(self.store, self.store.pending_cloud(), 123)
        self.assertEqual(self.store.observed_ref(456), cloud.REF)
        self.assertIn(456, Store(self.store.path).duplicate_ids("abc"))

    def test_truncated_page_retains_complete_run(self):
        self.run_info.update(display_title="Saarang abc", status="queued", conclusion=None)
        raw = '[{"workflow_runs":[' + json.dumps(self.run_info) + ',{"id":'
        with patch.object(cloud, "gh", return_value=raw):
            with self.assertRaises(cloud.PartialListing) as failure:
                cloud.matching_runs({"request": "abc", "run": None, "head": self.head})
        self.assertEqual(failure.exception.matches, [self.run_info])
