"""Product-free native contract tests with disposable PostgreSQL and fixture providers."""
from dataclasses import replace
import os

import psycopg
from psycopg.rows import dict_row

from . import checklist, native_evidence, policy, tester, trace
from .workflow_fixture import EDITS, REPO, SOURCE, WorkflowFixture


class EvidenceLifecycle(WorkflowFixture):
    def test_native_reads_all_stages_and_rejects_cross_binding(self):
        plan = self.plan()
        self.approve(plan["hash"])
        manifest = plan["spec"]["execution"]["native_evidence"]
        self.assertEqual(manifest["checks"][0]["runtime_status"], "not_tested")
        result = self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        self.assertEqual(result["status"], "verified")
        self.assertFalse(self.repo.writes)
        run = result["run_id"]
        task, = plan["spec"]["execution"]["waves"][0]["handoffs"]
        history = self.trace()["steps"]
        wave = next(s for s in history if s["step"] == "test_wave")
        scenario = next(s for s in history if s["step"] == "test_scenarios")
        self.assertEqual(wave["details"]["native_qa_handoff"]["T1"]["status"], "checked")
        self.assertEqual(scenario["details"]["native_design_handoff"]["status"], "checked")
        calls = len(self.calls)
        self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(self.trace()["steps"][-1]["details"]["native_reload"]["1"]["status"], "checked")

        with psycopg.connect(os.environ["SAARANG_PLANNER_DB"], row_factory=dict_row) as db:
            db.execute("SET TRANSACTION READ ONLY")
            grants = policy.resolve(db, "repo", REPO, agent="tester")
            actual = native_evidence.scope(db, run, SOURCE, {**SOURCE, **EDITS}, grants)
            suite = tester.acceptance_snapshot(db, run, task, None)
            record = result["verification"][0]["independent_acceptance"][0]
            def replay(binding, stage):
                return native_evidence.acceptance(db, stage, binding, task, suite, record["candidate"],
                                                  record["step_id"], "passed", stage)
            self.assertEqual(set(replay(actual, "wave_qa").values()), {"passed"})
            for wrong in (replace(actual, runtime="a"*64), replace(actual, snapshot="b"*64),
                          replace(actual, patch="c"*64), replace(actual, run="foreign")):
                with self.assertRaises(PermissionError):
                    replay(wrong, "wave_qa")
            with self.assertRaises(PermissionError):
                replay(actual, "developer")

    def test_failed_observation_and_scoped_recovery_are_not_passes(self):
        plan = self.plan()
        self.approve(plan["hash"])
        result = self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        run = result["run_id"]
        task, = plan["spec"]["execution"]["waves"][0]["handoffs"]
        grants = policy.resolve(self.db, "repo", REPO, agent="tester")
        bad = dict(SOURCE, **{"app.py": "def value():\n    return 0\n"})
        receipt = tester.run_acceptance(self.db, run, grants, task, bad, policy.digest(bad), "qa", evidence_base=SOURCE)
        current = native_evidence.scope(self.db, run, SOURCE, bad, grants)
        suite = tester.acceptance_snapshot(self.db, run, task, None)
        self.assertEqual(set(native_evidence.acceptance(self.db, "wave_qa", current, task, suite,
            receipt["candidate"], receipt["step_id"], "failed", "wave_qa").values()), {"failed"})

        saved = self.db.execute("SELECT digest,payload FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                                (run, task["task"])).fetchone()
        original = native_evidence.scope(self.db, run, SOURCE, {**SOURCE, **EDITS}, grants)
        bound = checklist.load(self.db, run, task)
        successor = policy.digest("synthetic successor pin")
        packet = policy.digest(["runtime-review-v1", run, task["task"], bound["plan"], bound["id"],
                                policy.digest(task), original.runtime, successor, saved["digest"], original.patch])
        with trace.Trace(self.db, run).step("review_runtime",task_id=task["task"],review_inputs_digest=packet) as step:
            review = step.step_id
        amended = native_evidence.amended_scope(self.db, original, task, saved["digest"], successor, review)
        self.assertNotEqual(amended.runtime, original.runtime)
        old = saved["payload"]["receipt"]["independent_acceptance"]
        with self.assertRaises(PermissionError):
            native_evidence.acceptance(self.db, "developer", amended, task, suite,
                                       old["candidate"], old["step_id"], "passed", "developer")
        with self.assertRaises(PermissionError):
            native_evidence.amended_scope(self.db, original, task, saved["digest"], "1"*64, review)
        self.assertEqual(self.db.execute("SELECT digest FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                                        (run, task["task"])).fetchone()["digest"], saved["digest"])
