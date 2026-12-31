"""Exercise the supported approval command with isolated approval histories."""
import json
import os
import unittest
from unittest.mock import patch

from . import continuity, images, policy
from .workflow_fixture import EDITS, REPO, SOURCE, WorkflowFixture, isolated_database


class FailureHistory(unittest.TestCase):
    def test_terminal_invalid_json_requires_the_preceding_test_failure_and_timeout(self):
        task = {"task": "T1", "base_commit": "a"*40, "max_attempts": 3}
        records = []
        for i, reason in enumerate(("test_failed", "TimeoutExpired"), 1):
            details = {"base": task["base_commit"], "candidate": str(i)*64}
            records.extend([dict(step="implement", task_id="T1", status="passed", attempt=i, details=details),
                            dict(step="sandbox", task_id="T1", status="failed", reason=reason, details=details)])
        records.extend([dict(step="implement", task_id="T1", status="failed", attempt=3,
                             reason="invalid_model_response", details={"validation": [{"code": "invalid_json"}]}),
                        dict(step="route_model", task_id="T1", status="failed", reason="ValueError",
                             details={"attempt_number": 4})])
        self.assertTrue(continuity.exhausted_response(records, task))
        for pos in (0, 1, 3, 4, 5):
            self.assertFalse(continuity.exhausted_response(records[:pos]+records[pos+1:], task))
        self.assertFalse(continuity.exhausted_response(records, dict(task, max_attempts=2)))

    def test_terminal_review_failure_requires_the_exact_unreviewed_checkpoint(self):
        task = {"task": "T1", "base_commit": "a"*40, "max_attempts": 2, "checks": [{"id": "A1"}]}
        edits = {"app.py": "value = 1"}
        candidate = policy.digest(edits)
        receipt = dict(candidate=candidate, passed=True, task="T1", base=task["base_commit"], acceptance_ids=["A1"])
        payload = dict(edits=edits, receipt=receipt)
        checkpoint = dict(payload=payload, digest=policy.digest(payload))
        steps = [dict(step=name, task_id="T1", status="passed", attempt=2, details=dict(candidate=candidate))
                 for name in ("implement", "sandbox", "review_static", "review")]
        steps[-1].update(status="failed", reason="ValueError")
        steps.insert(0, dict(steps[0], attempt=1))
        self.assertTrue(continuity.exhausted_review(steps, task, checkpoint))
        self.assertFalse(continuity.exhausted_review(steps[1:], task, checkpoint))
        self.assertFalse(continuity.exhausted_review(steps, task, dict(checkpoint, digest="wrong")))
        for change in ({"status": "blocked"}, {"reason": "TimeoutError"}, {"details": {"candidate": "wrong"}}):
            self.assertFalse(continuity.exhausted_review([*steps[:-1], dict(steps[-1], **change)], task, checkpoint))

    def test_exhaustion_must_be_the_terminal_failure_of_the_same_task_and_candidate(self):
        task = {"task": "T1", "base_commit": "a"*40, "max_attempts": 2}
        proposal = dict(step="implement", task_id="T1", status="passed", attempt=2, details={"candidate": "b"*64})
        failed = dict(step="sandbox", task_id="T1", status="failed", reason="test_failed",
                      details={"base": "a"*40, "candidate": "b"*64})
        stop = dict(step="route_model", task_id="T1", status="failed", reason="ValueError",
                    details={"attempt_number": 3})
        history = [dict(proposal, attempt=1, status="failed", details={}), proposal, failed, stop]
        self.assertTrue(continuity.exhausted_checks(history, task))
        for altered in (history[1:], history[:-1], history + [dict(stop, step="review", status="blocked")],
                        [*history[:2], dict(failed, task_id="T2"), stop],
                        [*history[:2], dict(failed, details={"base": "a"*40, "candidate": "c"*64}), stop],
                        [*history[:2], dict(failed, reason="timeout"), stop],
                        [*history[:3], dict(stop, details={"attempt_number": 2})]):
            with self.subTest(altered=altered):
                self.assertFalse(continuity.exhausted_checks(altered, task))


class ApprovalContinuity(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.old_db = self.db
        self.old_schema = self.db.execute("SELECT current_schema() AS name").fetchone()["name"]
        self.enterContext(patch.object(images, "read_snapshot",
                                        side_effect=lambda repo, paths, settings, image, active:
                                            (settings["commit"], {k: SOURCE[k] for k in paths})))
        self.db.execute("DELETE FROM agent_grants WHERE capability='github_publish'")
        self.cli("register-tool", "repo_read", "--settings", json.dumps({"local": True, "commit": "a"*40}))
        self.old = self.plan()
        self.old_run = self.trace()["run_id"]
        self.approve(self.old["hash"])
        respond = self.response

        def rejected(schema, data):
            reply = respond(schema, data)
            if schema == "Candidate":
                tests = EDITS["test_app.py"].replace("self.assertEqual(value(), 1)",
                                                     "return\n        self.assertEqual(value(), 1)")
                return {**reply, "edits": {**EDITS, "test_app.py":tests}}
            return reply

        self.response = rejected
        # The integrity finding is terminal without an authenticated line-scoped correction.
        # Continuity still requires the same failed build and explicit fresh owner decision.
        with self.assertRaisesRegex(ValueError, "No authenticated line-scoped review correction"):
            self.cli("build", "repo", self.job, self.old["hash"], "--db", self.journal)
        self.response = respond
        self.db = isolated_database(self, self.journal.parent / "second")
        self.cli("init", REPO, "org", "division", "project", "repo", *SOURCE, "--research")
        self.cli("enable-agents", "org")
        self.cli("register-image", "repo", self.old["spec"]["execution"]["developer_image"]["image"])
        for tool, settings in (("safe_anything", {"image": os.getenv("SAARANG_TEST_SCANNER_IMAGE", "sha256:"+"2"*64),
                                                  "fail_on": "high"}),
                               ("dev_test", {"test_file":"protected.py","metric_file":"probe.py"}),
                               ("qa_test", {"test_file":"protected.py","metric_file":"probe.py","browser":"job_export"}),
                               ("repo_read", {"local":True,"commit":"b"*40})):
            self.cli("register-tool", tool, "--settings", json.dumps(settings))
        self.db.execute("""INSERT INTO agent_grants VALUES
                        ('repo','developer','dev_test',true),('repo','tester','qa_test',true)""")
        self.new = self.plan()
        self.proof = self.journal.parent / "proof.json"
        self.proof.write_text("{}")
        self.enterContext(patch.object(continuity, "proof_for", return_value={"planner/build.py"}))

    def retry_approval(self):
        return self.cli("approve", "repo", self.job, self.request, self.new["hash"], "owner",
                        "--db", self.journal, "--continuation", self.old_schema, self.old_run, self.old["hash"],
                        "--repair-proof", self.proof)

    def test_single_use_binds_history_and_new_hash(self):
        result = self.retry_approval()
        row = self.db.execute("SELECT * FROM approval_continuity").fetchone()
        self.assertEqual(result["continuity"], policy.digest(row["decision"]))
        self.assertEqual(row["decision"]["source_hash"], self.old["hash"])
        self.assertEqual(row["decision"]["target_hash"], self.new["hash"])
        self.assertEqual(row["decision"]["owner"], "owner")
        self.assertEqual(row["decision"]["mode"], "explicit_owner_retry")
        self.assertEqual(self.old_db.execute("SELECT count(*) AS n FROM run_log").fetchone()["n"], 1)
        with self.assertRaises(PermissionError):
            self.retry_approval()
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM approval_continuity").fetchone()["n"], 1)
        self.assertEqual(self.repo.writes, [])

    def test_revoked_stale_or_tampered_records_never_authorize(self):
        for change in ["approved_by=NULL", "paused=true", "approved_by='different'", "spec_hash='tampered'"]:
            with self.subTest(change=change):
                self.old_db.execute("UPDATE planner_runs SET "+change+" WHERE id=%s", (self.old_run,))
                try:
                    with self.assertRaises(PermissionError):
                        self.retry_approval()
                    self.assertIsNone(self.db.execute("SELECT approved_by FROM planner_runs").fetchone()["approved_by"])
                finally:
                    self.old_db.execute("UPDATE planner_runs SET approved_by='owner',paused=false,spec_hash=%s "
                                        "WHERE id=%s", (self.old["hash"], self.old_run))
        self.assertFalse(self.db.execute("SELECT * FROM approval_continuity").fetchall())

    def test_changed_scope_checks_and_cap_are_not_equivalent(self):
        from copy import deepcopy
        original = self.old["spec"]
        expected = continuity.contract(original)
        for change in ("requirements", "check", "exclusions", "cap", "write", "external"):
            new = deepcopy(original)
            handoff = new["execution"]["waves"][0]["handoffs"][0]
            if change == "requirements":
                new["requirements"][0]["statement"] += " New behavior."
                handoff["requirements"] = new["requirements"]
            if change == "check":
                new["acceptance"][0]["expect"] += " Different result."
                handoff["checks"] = new["acceptance"]
            if change == "exclusions":
                new["exclusions"].append("Different scope")
            if change == "cap":
                handoff["max_attempts"] = 3
            if change == "write":
                handoff["write_paths"].append("probe.py")
            if change == "external":
                new["github_issue"] = 1
            with self.subTest(change=change):
                try:
                    actual = continuity.contract(new)
                except PermissionError:
                    continue
                self.assertNotEqual(expected, actual)

    def test_added_permission_denies_continuity(self):
        self.old_db.execute("INSERT INTO agent_grants VALUES ('repo','delivery','github_publish',true)")
        with self.assertRaises(PermissionError):
            self.retry_approval()
        self.assertIsNone(self.db.execute("SELECT approved_by FROM planner_runs").fetchone()["approved_by"])

    def test_missing_review_fails_closed(self):
        self.db.execute("UPDATE planner_steps SET status='blocked' WHERE step='model' "
                        "AND details->>'capability'='handoff_review'")
        with self.assertRaises(PermissionError):
            self.retry_approval()
        self.assertIsNone(self.db.execute("SELECT approved_by FROM planner_runs").fetchone()["approved_by"])

    def test_missing_proof_never_approves(self):
        with patch.object(continuity, "proof_for", side_effect=PermissionError("Unverified repair")):
            with self.assertRaisesRegex(PermissionError, "Unverified repair"):
                self.retry_approval()
        self.assertIsNone(self.db.execute("SELECT approved_by FROM planner_runs").fetchone()["approved_by"])
        self.assertEqual(self.repo.writes, [])
