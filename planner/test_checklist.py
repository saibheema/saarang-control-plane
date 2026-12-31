"""Product-free native prerequisite tests; the provider and GitHub use existing local stubs."""

import os

import psycopg
from psycopg.rows import dict_row

from . import checklist, fixture_continuation, policy, trace
from .workflow_fixture import WorkflowFixture


class ChecklistLifecycle(WorkflowFixture):
    def test_native_roles_resume_and_reject_unsealed_marks(self):
        plan = self.plan()
        self.approve(plan["hash"])
        result = self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.repo.writes, [])
        run_id = result["run_id"]
        task, = plan["spec"]["execution"]["waves"][0]["handoffs"]
        bound = checklist.load(self.db, run_id, task)
        calls = len(self.calls)
        self.assertEqual(self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)["status"], "verified")
        self.assertEqual(len(self.calls), calls)
        with psycopg.connect(os.environ["SAARANG_PLANNER_DB"], row_factory=dict_row) as reopened:
            reopened.execute("SET TRANSACTION READ ONLY")
            marks = []
            for stage, role in (("test_plan", "tester"), ("test_plan_review", "reviewer"),
                                ("test_acceptance", "tester")):
                row = reopened.execute("""SELECT id FROM planner_steps WHERE run_id=%s AND step=%s
                                        AND task_id=%s ORDER BY id LIMIT 1""",
                                       (run_id,stage,task["task"])).fetchone()
                event = trace.finished_evidence(reopened, run_id, row["id"], stage, task["task"], role)
                marks.append(event["payload"]["checklist"])
                with self.assertRaises(PermissionError):
                    trace.finished_evidence(reopened, run_id, row["id"], stage, task["task"], "foreign-role")
            self.assertEqual(marks[0], marks[1])
            self.assertEqual(marks[1], marks[2])
            self.assertEqual(marks[0]["id"], bound["id"])
        self.db.execute("""UPDATE planner_steps SET details = details - 'checklist'
                           WHERE run_id=%s AND step='test_acceptance'""", (run_id,))
        with self.assertRaisesRegex(PermissionError, "Execution checklist attestation changed"):
            self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)

    def test_runtime_review_is_exact_and_never_changes_the_checkpoint(self):
        plan = self.plan()
        self.approve(plan["hash"])
        result = self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        self.assertEqual(result["status"], "verified")
        run_id = result["run_id"]
        task, = plan["spec"]["execution"]["waves"][0]["handoffs"]
        bound = checklist.load(self.db, run_id, task)
        saved = self.db.execute("SELECT payload,digest FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                                (run_id,task["task"])).fetchone()
        original = saved["payload"]["runtime_pin"]
        installed = policy.digest("isolated successor runtime fixture")
        pin = policy.digest(["runtime-review-v1",run_id,task["task"],bound["plan"],bound["id"],
                            policy.digest(task),original,installed,saved["digest"],
                            saved["payload"]["receipt"]["candidate"]])
        with trace.Trace(self.db,run_id).step("review_runtime",task_id=task["task"],review_inputs_digest=pin) as step:
            review = step.step_id
        verify = fixture_continuation.reviewed_runtime
        with psycopg.connect(os.environ["SAARANG_PLANNER_DB"],row_factory=dict_row) as reopened:
            reopened.execute("SET TRANSACTION READ ONLY")
            proof = verify(reopened,run_id,task,saved["digest"],original=original,installed=installed,review_step=review)
            self.assertEqual(proof["candidate"], saved["payload"]["receipt"]["candidate"])
            for wrong in (original, "a"*64):
                with self.assertRaises(PermissionError):
                    verify(reopened,run_id,task,saved["digest"],original=original,installed=wrong,review_step=review)
            with self.assertRaises(PermissionError):
                verify(reopened,run_id,task,"b"*64,original=original,installed=installed,review_step=review)
        self.assertEqual(saved,self.db.execute(
            "SELECT payload,digest FROM build_checkpoints WHERE run_id=%s AND task_id=%s",(run_id,task["task"])).fetchone())
        self.db.execute("UPDATE agent_events SET digest=%s WHERE step_id=%s AND phase='finished'", ("0"*64,review))
        with self.assertRaisesRegex(PermissionError, "Invalid sealed trace evidence"):
            verify(self.db,run_id,task,saved["digest"],original=original,installed=installed,review_step=review)

    def test_stable_case_id_is_not_fixture_credit(self):
        handoff = {"checks":[{"id":"A1"}],"task":"T1"}
        pin = checklist.seal("run",2,{"waves":[{"handoffs":[handoff]}]},handoff["checks"])
        bound={"id":pin["id"],"plan":"plan","parents":{"A1":pin["parents"]["A1"]["parent"]}}
        case={"check_id":"A1","name":"first","expected":1}
        original=checklist.mark(bound,[case],"suite")
        changed=checklist.mark(bound,[{**case,"expected":2}],"new suite")
        self.assertEqual(original["children"].keys(), changed["children"].keys())
        self.assertNotEqual(original,changed)
        for cases in ([],[case,case],[{**case,"check_id":"foreign"}]):
            with self.assertRaises(PermissionError):
                checklist.mark(bound,cases,"suite")
