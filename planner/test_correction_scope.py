"""Native two-AC reproducers; provider replies are local controlled fixtures."""
import copy
import json
import os
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from pathlib import Path
from unittest.mock import patch

from saarang.server import create_server

from . import tester, trace
from .__main__ import intake

from planner.workflow_fixture import DRAFT, EDITS, WorkflowFixture


class ScopeEval(WorkflowFixture):
    def two_checks(self):
        draft = copy.deepcopy(DRAFT)
        draft["acceptance"].append({**draft["acceptance"][0], "id":"A2", "test_case":"test_other"})
        draft["tasks"][0]["checks"].append("A2")
        draft["scenarios"][0]["checks"].append("A2")
        edits={**EDITS, "test_app.py":EDITS["test_app.py"]+
               "\n    def test_other(self):\n        self.assertIsInstance(value(), int)\n"}
        return draft,edits

    def test_targeted_fixture_correction_cannot_change_the_other_case(self):
        draft,edits=self.two_checks()
        respond=self.response
        reviews=[]
        def reply(schema,data):
            if schema=="NativeDraft":
                return draft
            result=respond(schema,data)
            if schema=="AcceptanceReview":
                reviews.append(data["fixtures"])
                if len(reviews)==1:
                    return {"status":"block","checks":["A1"],"findings":[
                        {"check_id":"A1","case":"case_a1","issue":"incorrect_expectation",
                         "reason":"Use an isolated positive default quantity case."}]}
            if schema=="AcceptancePlan" and "correction" in data:
                result["cases"][0].update(defect="Return a doubled cart default.",wrong_output=2)
                result["cases"][1].update(defect="Unrelated rewrite of the second case.",wrong_output=77)
            if schema=="Candidate":
                return {**result,"edits":edits}
            return result
        self.response=reply
        p=self.plan()
        self.approve(p["hash"])
        with self.assertRaisesRegex(ValueError,"correction limit|test design"):
            self.cli("build","repo",self.job,p["hash"],"--db",self.journal)
        self.assertEqual(len(reviews),1)
        self.assertFalse(any(s["step"]=="implement" for s in self.trace()["steps"]))

    def test_generic_review_repair_uses_exact_prior_source_and_keeps_other_test(self):
        draft,edits=self.two_checks()
        respond=self.response
        attempts=[]
        def reply(schema,data):
            if schema=="NativeDraft":
                return draft
            result=respond(schema,data)
            if schema=="Candidate":
                attempts.append(data)
                if len(attempts)==1:
                    return {**result,"edits":{**edits,"app.py":"def value(quantity=1): return 1\n"}}
                self.assertIn("quantity=1",data["source"]["app.py"])
                self.assertEqual(data["source"]["test_app.py"],edits["test_app.py"])
                return {"edits":{"app.py":"def value(): return 1\n"}}
            if schema=="Verdict" and len(attempts)==1:
                return {"findings":[{"check_id":"A1","path":"app.py","line":1,
                       "issue":"incorrect_result","defect":"Expose only the approved no-argument entry point."}]}
            return result
        self.response=reply
        p=self.plan()
        self.approve(p["hash"])
        result=self.cli("build","repo",self.job,p["hash"],"--db",self.journal)
        self.assertEqual(result["edits"],edits)
        self.assertEqual(len(attempts),2)
        self.assertEqual(len([s for s in self.trace()["steps"] if s["step"]=="sandbox"]),2)

    def test_reopen_reviewed_fixture_delta_and_authorized_item_ledger(self):
        draft,edits=self.two_checks()
        respond=self.response
        reviews=[]
        def reply(schema,data):
            if schema=="NativeDraft":
                return draft
            result=respond(schema,data)
            if schema=="AcceptanceReview":
                reviews.append(data["fixtures"]["cases"])
                if len(reviews)==1:
                    return {"status":"block","checks":["A1"],"accepted":["A2"],"findings":[
                        {"check_id":"A1","case":"case_a1","issue":"incorrect_expectation",
                         "reason":"Correct the default fixture counterexample."}]}
            if schema=="AcceptancePlan" and "correction" in data:
                result["cases"][0].update(defect="Double the cart quantity.",wrong_output=2)
            if schema=="Candidate":
                return {**result,"edits":edits}
            return result
        self.response=reply
        p=self.plan()
        self.approve(p["hash"])
        run=self.trace()["run_id"]
        design=tester.design_acceptance

        def interrupt(db,run_id,handoff,*args):
            if db.execute("""SELECT 1 FROM planner_steps WHERE run_id=%s
                             AND step='test_plan_review' AND status='blocked'""",(run_id,)).fetchone():
                raise RuntimeError("Fixture correction interruption")
            return design(db,run_id,handoff,*args)

        with patch.object(tester,"design_acceptance",side_effect=interrupt), \
                self.assertRaisesRegex(RuntimeError,"Fixture correction interruption"):
            self.cli("build","repo",self.job,p["hash"],"--db",self.journal)
        result=self.cli("build","repo",self.job,p["hash"],"--db",self.journal)
        self.assertEqual(result["status"],"verified")
        self.assertEqual(reviews[0][1],reviews[1][1])
        self.assertNotEqual(reviews[0][0],reviews[1][0])
        job=intake(self.journal,self.job)
        page=trace.event_page(self.db,"repo",job,run,0)
        serialized=json.loads(json.dumps(page))
        selected=[e for e in serialized if e["progress"].get("checklist_review")]
        self.assertTrue(all(e["revision"]==job["revision"] and e["event_digest"]
                            and e["timestamp"] and "turn" not in e["progress"] for e in selected))
        blocked=next(e for e in selected if e["agent"]=="reviewer" and e["progress"]["reason"]=="test_quality")
        report=blocked["progress"]["checklist_review"]
        self.assertEqual(report["target_cases"],{"A1":["case_a1"]})
        self.assertEqual([r["disposition"] for r in report["items"]],["flagged","reviewed"])
        repair=next(e["progress"]["checklist_review"] for e in selected
                    if e["progress"]["checklist_review"].get("retained_reviewed"))
        self.assertEqual(repair["retained_reviewed"],["A2"])
        self.assertNotEqual(repair["before"],repair["after"])
        self.assertEqual([row["disposition"] for row in repair["items"]],["reopened","unchanged"])
        child_before=report["children"][1]
        self.assertEqual(child_before["child"],repair["children"][1]["child"])
        self.assertEqual(child_before["case_digest"],repair["children"][1]["case_digest"])
        # The existing authenticated SSE route provides the same durable, redacted item event.
        with patch.dict(os.environ, SAARANG_PLANNER_SCOPE="repo"):
            server=create_server(self.journal)
        worker=threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            url=f"{server.origin}/planner/events?job={self.job}&run={run}"
            with self.assertRaises(HTTPError) as denied:
                urlopen(url,timeout=5)
            self.assertEqual(denied.exception.code,403)
            denied.exception.close()
            # IDs are global; use an actual prior event from this same run as the cursor.
            cursor=max(e["id"] for e in page if e["id"]<blocked["id"])
            headers={"Authorization":"Bearer "+server.token,"Last-Event-ID":str(cursor)}
            with urlopen(Request(url,headers=headers),timeout=5) as result:
                for line in result:
                    if line.startswith(b"data: "):
                        self.assertEqual(json.loads(line[6:]),blocked)
                        break
                else:
                    self.fail("Expected authorized checklist event")
        finally:
            server.shutdown()
            worker.join()
            server.server_close()
            server.runner.close()
        with self.assertRaises(PermissionError):
            trace.event_page(self.db,"repo",{**job,"revision":job["revision"]+1},run,0)
        with self.assertRaises(PermissionError):
            trace.event_page(self.db,"repo",{**job,"id":"story:another-job"},run,0)
        self.db.execute("""UPDATE planner_steps SET details=jsonb_set(details,'{review_inputs_digest}','"wrong"')
                         WHERE run_id=%s AND step='test_plan' AND details ? 'revises'""",(run,))
        h,=p["spec"]["execution"]["waves"][0]["handoffs"]
        with self.assertRaisesRegex(PermissionError,"Missing bound fixture correction"):
            tester.acceptance_snapshot(self.db,run,h,None)

    def test_restart_rejects_substituted_private_review_candidate(self):
        draft,edits=self.two_checks()
        respond=self.response
        def reply(schema,data):
            if schema=="NativeDraft":
                return draft
            if schema=="Candidate":
                return {"edits":{**edits,"app.py":"def value(quantity=1): return 1\n"}}
            if schema=="Verdict":
                return {"findings":[{"check_id":"A1","path":"app.py","line":1,
                       "issue":"incorrect_result","defect":"Use the contracted no-argument callable."}]}
            return respond(schema,data)
        self.response=reply
        p=self.plan()
        self.approve(p["hash"])
        from . import router
        choose=router.choose
        def interrupt(settings, context, task, source, attempt):
            if attempt>1:
                raise RuntimeError("Developer correction interruption")
            return choose(settings,context,task,source,attempt)
        with patch.object(router,"choose",side_effect=interrupt), self.assertRaisesRegex(RuntimeError,"Developer correction interruption"):
            self.cli("build","repo",self.job,p["hash"],"--db",self.journal)
        row=self.db.execute("SELECT details FROM planner_steps WHERE step='review' AND status='blocked'").fetchone()
        file=Path(os.environ["SAARANG_ARTIFACT_DIR"])/"diagnostics"/row["details"]["review_repair_file"]
        record=json.loads(file.read_text())
        record["task"]="foreign"
        file.write_text(json.dumps(record))
        self.calls.clear()
        with self.assertRaisesRegex(PermissionError,"candidate changed"):
            self.cli("build","repo",self.job,p["hash"],"--db",self.journal)
        self.assertNotIn("Candidate",[c for c,_ in self.calls])
        self.assertEqual(self.repo.writes,[])

    def test_new_independent_finding_is_visible_and_not_inherited_as_pass(self):
        draft,edits=self.two_checks()
        respond=self.response
        count=0
        def reply(schema,data):
            nonlocal count
            if schema=="NativeDraft":
                return draft
            if schema=="Candidate":
                if count==0:
                    return {"edits":{**edits,"app.py":"def value(quantity=1): return 1\n"}}
                return {"edits":{"app.py":edits["app.py"]}}
            if schema=="Verdict":
                count+=1
                return {"findings":[{"check_id":"A1" if count==1 else "A2","path":"app.py","line":1,
                       "issue":"incorrect_result" if count==1 else "privacy",
                       "defect":"Use exact scoped behavior and review this independently evidenced problem."}]}
            return respond(schema,data)
        self.response=reply
        p=self.plan()
        self.approve(p["hash"])
        with self.assertRaisesRegex(ValueError,"exhausted"):
            self.cli("build","repo",self.job,p["hash"],"--db",self.journal)
        audit=[e["progress"]["checklist_review"] for e in trace.event_page(
               self.db,"repo",intake(self.journal,self.job),self.trace()["run_id"],0)
               if e["agent"]=="reviewer" and e["progress"].get("reason")=="changes_required"]
        self.assertEqual([[i["check"] for i in a["items"] if i["disposition"]=="flagged"] for a in audit],
                         [["A1"],["A2"]])
        self.assertEqual(self.repo.writes,[])

    def test_native_plan_review_retains_other_ac_and_rejects_extra_edits(self):
        draft,_=self.two_checks()
        respond=self.response
        seen=[]
        def reply(schema,data):
            if schema=="Review" and "draft" in data:
                seen.append(data["draft"])
                if len(seen)==1:
                    return {"status":"repair","findings":["A1 uses an ambiguous empty cart setup."],
                            "targets":[{"finding":1,"path":["acceptance","A1","given"]}]}
            if schema=="NativeDraft":
                result=copy.deepcopy(draft)
                if seen:
                    result["acceptance"][0]["given"]="A newly created cart without a previous selection"
                return result
            return respond(schema,data)
        self.response=reply
        result=self.plan()
        self.assertIn("hash",result)
        self.assertEqual(len(seen),2)
        self.assertEqual(seen[0]["acceptance"][1],seen[1]["acceptance"][1])
        self.assertNotEqual(seen[0]["acceptance"][0],seen[1]["acceptance"][0])
        page=trace.event_page(self.db,"repo",intake(self.journal,self.job),self.trace()["run_id"],0)
        pair=[e["progress"]["checklist_review"] for e in page if e["progress"].get("checklist_review")]
        self.assertEqual([x["disposition"] for x in pair],["flagged","exact_delta_pending_review"])
        self.assertEqual(pair[0]["targets"][0]["path"],["acceptance","A1","given"])

    def test_native_plan_refuses_unrelated_acceptance_mutation(self):
        draft,_=self.two_checks()
        respond=self.response
        proposed=[]
        def reply(schema,data):
            if schema=="Review" and "draft" in data:
                proposed.append(data["draft"])
                return {"status":"repair","findings":["Make only the first check more specific."],
                        "targets":[{"finding":1,"path":["acceptance","A1","given"]}]}
            if schema=="NativeDraft":
                cloned=copy.deepcopy(draft)
                if proposed:
                    cloned["acceptance"][0]["given"]="A fresh cart with no previously selected products"
                    cloned["acceptance"][1]["given"]="An unrelated revised assumption for the second criterion"
                return cloned
            return respond(schema,data)
        self.response=reply
        result=self.plan()
        self.assertEqual(result["reason"],"unscoped_draft_correction")
        self.assertEqual(len(proposed),1)
        self.assertIsNone(self.db.execute("SELECT spec_hash FROM planner_runs").fetchone()["spec_hash"])

    def test_scoped_repair_with_actual_test_failure_does_not_redraft_or_replay(self):
        draft,edits=self.two_checks()
        native=self.response
        attempts=[]
        def reply(schema,data):
            if schema=="NativeDraft":
                return draft
            if schema=="Candidate":
                attempts.append(data)
                if len(attempts)==1:
                    return {"edits":{**edits,"app.py":"def value(quantity=1): return 1\n"}}
                return {"edits":{"app.py":"def value(): return 2\n"}}
            if schema=="Verdict":
                return {"findings":[{"check_id":"A1","path":"app.py","line":1,
                       "issue":"incorrect_result","defect":"Repair only the callable definition."}]}
            return native(schema,data)
        self.response=reply
        p=self.plan()
        self.approve(p["hash"])
        with self.assertRaisesRegex(ValueError,"Scoped review correction failed"):
            self.cli("build","repo",self.job,p["hash"],"--db",self.journal)
        steps=self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"]=="sandbox"],["passed","failed"])
        self.assertNotIn("integrate",[s["step"] for s in steps])
        with self.assertRaisesRegex(ValueError,"no verified restart checkpoint"):
            self.cli("build","repo",self.job,p["hash"],"--db",self.journal)
        self.assertEqual(len(attempts),2)
        self.assertEqual(self.repo.writes,[])
