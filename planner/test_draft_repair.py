"""Actual CLI replay on disposable scopes; all provider answers are fixture data."""
import copy
import json
import os
from pathlib import Path
from unittest.mock import patch

from langgraph.checkpoint.postgres import PostgresSaver

from . import draft_repair, images, policy
from .__main__ import intake
from .delivery import Delivery
from .workflow_fixture import DRAFT, REPO, SOURCE, WorkflowFixture


class DraftRepair(WorkflowFixture):
    def repair_verdict(self, data, status="pass", findings=(), outcome="resolved"):
        return {"status":status,"findings":list(findings),
                "resolutions":[{"finding":key,"status":outcome,
                                "reason":"The exact linked fixture field and its expected value were checked."}
                               for key in ([item["original"] for item in data["draft_repair"]["dispositions"]]
                                           + [item["finding"] for item in data["draft_repair"]["retained_resolutions"]])]}

    def response(self, schema, data):
        if schema == "RepairReview":
            return self.repair_verdict(data)
        return super().response(schema, data)


    def reject_cart(self):
        original = copy.deepcopy(DRAFT)
        moved = {**original["acceptance"][0], "id": "A2", "test_case": "test_cart_host"}
        original["acceptance"].append(moved)
        original["tasks"][0]["checks"].append("A2")
        original["scenarios"][0]["checks"].append("A2")
        self.cli("register-tool", "repo_read", "--settings", json.dumps({"local": True, "commit": "c"*40}))
        self.enterContext(patch.object(images, "read_snapshot", return_value=("c"*40, SOURCE)))
        response = self.response
        findings = ["Specify an exact quantity assertion.", "Separate host observations from scheduled QA."]

        def reject(schema, data):
            if schema == "Review" and "draft" in data:
                return {"status": "repair", "findings": findings}
            if schema == "NativeDraft":
                return original
            return response(schema, data)

        with patch.object(self, "response", reject):
            self.assertEqual(self.plan()["reason"], "review_repair_limit")

        job = intake(self.journal, self.job)
        old = self.db.execute("SELECT id FROM planner_runs").fetchone()["id"]
        cp = PostgresSaver(self.db).get_tuple({"configurable": {"thread_id": old, "checkpoint_ns": ""}})
        draft = cp.checkpoint["channel_values"]["draft"]
        schema = self.db.execute("SELECT current_schema() AS name").fetchone()["name"]
        self.store.file(self.store.story_task(job["title"], job["description"]), job["id"].split(":",1)[1],
                        revision=2, source="story")
        corrected = copy.deepcopy(draft)
        corrected["acceptance"][0]["expect"] = "The cart fixture returns exactly the integer one."
        corrected["acceptance"].pop()
        corrected["tasks"][0]["checks"] = ["A1"]
        corrected["scenarios"][0]["checks"] = ["A1"]

        def edit(n,path,before,after):
            return {"finding":n,"path":path,"before":policy.digest(before),
                    "after":after,"result":policy.digest(after)}

        packet = {"version":1, "predecessor":{"catalog":schema,"run":old,
                  "checkpoint":cp.config["configurable"]["checkpoint_id"],"draft":policy.digest(draft)},
                  "target":{"scope":"repo","repository":REPO,"ticket":job["id"],"revision":2,"source":"c"*40,
                            "profiles":draft_repair.profiles(self.db,"repo",REPO)},
                  "corrected":policy.digest(corrected),
                  "dispositions":[{"finding":i,"original":policy.digest(item),
                                   "resolution":"Review exact scoped Cart corrections against the current source."}
                                  for i,item in enumerate(findings,1)],
                  "changes":[edit(1,["acceptance","A1","expect"],draft["acceptance"][0]["expect"],
                                  corrected["acceptance"][0]["expect"]),
                             edit(2,["acceptance","A2"],draft["acceptance"][1],None),
                             edit(2,["tasks","T1","checks"],["A1","A2"],["A1"]),
                             edit(2,["scenarios",0,"checks"],["A1","A2"],["A1"])],
                  "host_checks":[{"id":"H01","covers":["R1"],"procedure":["Observe the exact approved cart in the disposable host."],
                                  "from_checks":["A2"]}]}
        return packet, old, findings

    def repaired_plan(self, packet):
        path=self.journal.with_name("repair.json")
        path.write_text(json.dumps(packet))
        return self.plan("--draft-repair", path)

    def test_native_ingress_fresh_intake_review_approval_and_host_hold(self):
        packet,old,findings=self.reject_cart()
        before=self.db.execute("SELECT * FROM planner_runs WHERE id=%s",(old,)).fetchone()
        previously=list(PostgresSaver(self.db).list({"configurable":{"thread_id":old,"checkpoint_ns":""}}))
        self.calls.clear()
        native=self.response
        reviewed=[]

        def capture(schema, data):
            if schema=="RepairReview":
                reviewed.append(data)
                self.assertEqual(data["draft_repair"]["findings"],findings)
                self.assertEqual(policy.digest(data["draft"]),packet["corrected"])
                self.assertEqual(data["draft_repair"]["changes"][0]["previous"],
                                 DRAFT["acceptance"][0]["expect"])
            return native(schema,data)

        with patch.object(self,"response",capture):
            plan=self.repaired_plan(packet)
        self.assertEqual([kind for kind,_ in self.calls],["Review","Triage","RepairReview"])
        self.assertEqual(len(reviewed),1)
        run=self.trace()["run_id"]
        self.assertNotEqual(run,old)
        self.assertEqual([c["id"] for c in plan["spec"]["acceptance"]],["A1"])
        self.assertEqual(plan["spec"]["required_host_acceptance"][0]["id"],"H01")
        self.assertIsNone(self.db.execute("SELECT approved_by FROM planner_runs WHERE id=%s",(run,)).fetchone()["approved_by"])
        with self.assertRaisesRegex(PermissionError,"approved spec"):
            self.cli("build","repo",self.job,plan["hash"],"--db",self.journal)
        # New invocation reconstructs and checks the packet; it cannot redraft or rereview.
        prior_calls=list(self.calls)
        self.assertEqual(self.repaired_plan(packet)["hash"],plan["hash"])
        self.assertEqual(self.calls,prior_calls)
        self.cli("approve","repo",self.job,self.request,plan["hash"],"fixture owner","--db",self.journal,
                 "--draft-repair",self.journal.with_name("repair.json"))
        result=self.cli("build","repo",self.job,plan["hash"],"--db",self.journal)
        self.assertEqual(result["status"],"human_review")
        self.assertEqual(result["host_acceptance"][0]["status"],"NOT TESTED")
        self.assertEqual(result["host_acceptance"][0]["candidate"],result["candidate"])
        self.assertEqual(self.repo.writes,[])
        claimed={"id":"H01","status":"PASS","run":run,"revision":2,"candidate":result["candidate"],
                 "plan":plan["hash"],"source":plan["spec"]["commit"]}
        for claim in ([], [claimed], [{**claimed,"status":"FAIL"}], [{**claimed,"run":old}],
                      [{**claimed,"revision":1}], [{**claimed,"candidate":"0"*64}],
                      [{**claimed,"plan":"0"*64}], [{**claimed,"source":"0"*40}],
                      result["verification"]):
            # Matching claimed IDs are not a trusted host observation. Ordinary QA receipts are real but not H01.
            with self.subTest(claim=bool(claim)), self.assertRaisesRegex(PermissionError,"host acceptance"):
                Delivery(self.db,run).verified({**result,"status":"verified","host_acceptance":claim})
        self.assertEqual(self.db.execute("SELECT * FROM planner_runs WHERE id=%s",(old,)).fetchone(),before)
        self.assertEqual(list(PostgresSaver(self.db).list({"configurable":{"thread_id":old,"checkpoint_ns":""}})),previously)

    def test_reject_invalid_packets_before_new_run(self):
        packet,old,_=self.reject_cart()
        checkpoints=list(PostgresSaver(self.db).list({"configurable":{"thread_id":old,"checkpoint_ns":""}}))
        self.assertGreater(len(checkpoints),1)
        older=checkpoints[-1].config["configurable"]["checkpoint_id"]
        mutations=[
            ("stale checkpoint", lambda p:p["predecessor"].update(checkpoint=older)),
            ("foreign scope", lambda p:p["target"].update(scope="foreign")),
            ("foreign ticket", lambda p:p["target"].update(ticket="story:foreign")),
            ("wrong finding text", lambda p:p["dispositions"][0].update(original="5"*64)),
            ("foreign predecessor", lambda p:p["predecessor"].update(run="2"*64)),
            ("changed profile", lambda p:p["target"]["profiles"].update(tester="3"*64)),
            ("omitted", lambda p:p["dispositions"].pop()),
            ("duplicate disposition", lambda p:p["dispositions"].append(p["dispositions"][0])),
            ("duplicate field", lambda p:p["changes"].append(p["changes"][0])),
            ("changed preimage", lambda p:p["changes"][0].update(before="4"*64)),
            ("tampered result", lambda p:p["changes"][0].update(after="A fabricated wrong cart assertion.")),
            ("missing host check", lambda p:p["host_checks"].clear()),
            ("forged host status", lambda p:p["host_checks"][0].update(status="PASS")),
        ]
        for name,change in mutations:
            with self.subTest(name=name):
                bad=copy.deepcopy(packet)
                change(bad)
                with self.assertRaises((PermissionError,ValueError)):
                    self.repaired_plan(bad)
                self.assertEqual(self.db.execute("SELECT id FROM planner_runs").fetchall(),[{"id":old}])

    def test_fresh_reviewer_can_block_the_exact_draft_without_redrafting(self):
        packet,_,_=self.reject_cart()
        native=self.response
        self.calls.clear()

        def reject(schema,data):
            if schema=="RepairReview":
                return self.repair_verdict(data,"repair",["The host fixture lacks one newly discovered check."])
            return native(schema,data)

        with patch.object(self,"response",reject):
            result=self.repaired_plan(packet)
        self.assertEqual(result["reason"],"unresolved_draft_repair")
        self.assertEqual([kind for kind,_ in self.calls],["Review","Triage","RepairReview"])
        row=self.db.execute("SELECT spec_hash,approved_by FROM planner_runs WHERE revision=2").fetchone()
        self.assertEqual(row,{"spec_hash":None,"approved_by":None})

    def test_fresh_intake_can_deny_before_draft_or_handoff(self):
        packet,_,_=self.reject_cart()
        native=self.response
        self.calls.clear()

        def block_intake(schema,data):
            if schema=="Review":
                self.assertNotIn("draft",data)
                return {"status":"block","findings":["Current intake is not authorized."]}
            return native(schema,data)

        with patch.object(self,"response",block_intake):
            self.assertEqual(self.repaired_plan(packet)["status"],"blocked")
        self.assertEqual([kind for kind,_ in self.calls],["Review"])

    def test_tampered_predecessor_evidence_is_not_an_authenticated_finding(self):
        packet,old,_=self.reject_cart()
        self.db.execute("""UPDATE agent_events SET digest=%s WHERE run_id=%s AND phase='finished'
                           AND step_id=(SELECT max(id) FROM planner_steps WHERE run_id=%s)""",
                        ("0"*64,old,old))
        self.calls.clear()
        with self.assertRaisesRegex(PermissionError,"Invalid sealed trace evidence"):
            self.repaired_plan(packet)
        self.assertEqual(self.calls,[])
        self.assertEqual(self.db.execute("SELECT id FROM planner_runs").fetchall(),[{"id":old}])


    def followup(self, prior, new_finding, edit_field="given"):
        row=self.db.execute("SELECT id,revision FROM planner_runs ORDER BY revision DESC LIMIT 1").fetchone()
        cp=PostgresSaver(self.db).get_tuple({"configurable":{"thread_id":row["id"],"checkpoint_ns":""}})
        state=cp.checkpoint["channel_values"]
        self.assertEqual(state["result"]["reason"],"unresolved_draft_repair")
        current=copy.deepcopy(state["draft"])
        check=current["acceptance"][0]
        old=check[edit_field]
        check[edit_field]="A new cart contains no prior selection or stored quantity."
        packet=copy.deepcopy(prior)
        packet["predecessor"].update(run=row["id"],checkpoint=cp.config["configurable"]["checkpoint_id"],
                                     draft=policy.digest(state["draft"]))
        packet["target"]["revision"]=row["revision"]+1
        packet["corrected"]=policy.digest(current)
        packet["dispositions"]=[{"finding":1,"original":policy.digest(new_finding),
                                 "resolution":"Specify the empty initial cart for the new fixture finding."}]
        packet["changes"]=[{"finding":1,"path":["acceptance","A1",edit_field],"before":policy.digest(old),
                            "after":check[edit_field],"result":policy.digest(check[edit_field])}]
        packet["host_checks"]=[]
        job=intake(self.journal,self.job)
        self.store.file(self.store.story_task(job["title"],job["description"]),job["id"].split(":",1)[1],
                        revision=row["revision"]+1,source="story")
        return packet,row["id"],cp.config["configurable"]["checkpoint_id"]

    def test_followup_preserves_reviewed_fields_and_host_checks(self):
        first,_,_=self.reject_cart()
        new="Specify a known empty initial cart."
        native=self.response
        with patch.object(self,"response",lambda s,d:self.repair_verdict(d,"repair",[new])
                          if s=="RepairReview" else native(s,d)):
            self.assertEqual(self.repaired_plan(first)["reason"],"unresolved_draft_repair")
        second,predecessor,checkpoint=self.followup(first,new)
        illegal=copy.deepcopy(second)
        original=PostgresSaver(self.db).get_tuple({"configurable":{"thread_id":predecessor,"checkpoint_ns":""}})
        draft=copy.deepcopy(original.checkpoint["channel_values"]["draft"])
        value=draft["acceptance"][0]["expect"]
        draft["acceptance"][0]["expect"]="Alter the exact result that the prior review accepted."
        illegal["corrected"]=policy.digest(draft)
        illegal["changes"]=[{"finding":1,"path":["acceptance","A1","expect"],"before":policy.digest(value),
                             "after":draft["acceptance"][0]["expect"],"result":policy.digest(draft["acceptance"][0]["expect"])}]
        with self.assertRaisesRegex(PermissionError,"previously resolved"):
            self.repaired_plan(illegal)
        self.calls.clear()
        plan=self.repaired_plan(second)
        self.assertEqual([s for s,_ in self.calls],["Review","Triage","RepairReview"])
        self.assertEqual(plan["spec"]["draft_repair"]["lineage"]["generation"],2)
        self.assertEqual(len(plan["spec"]["draft_repair"]["lineage"]["reviewed_resolutions"]),2)
        self.assertEqual(len(plan["spec"]["draft_repair"]["reviewed_resolutions"]),3)
        self.assertEqual(plan["spec"]["acceptance"][0]["expect"],value)
        self.assertEqual(plan["spec"]["required_host_acceptance"][0]["original_checks"][0]["id"],"A2")
        self.assertEqual(self.db.execute("SELECT approved_by FROM planner_runs WHERE revision=3").fetchone()["approved_by"],None)
        archived=PostgresSaver(self.db).get_tuple({"configurable":{"thread_id":predecessor,"checkpoint_ns":""}})
        self.assertEqual(archived.config["configurable"]["checkpoint_id"],checkpoint)

    def test_repeated_reviewer_finding_stops_with_no_progress(self):
        packet,_,findings=self.reject_cart()
        native=self.response
        with patch.object(self,"response",lambda s,d:self.repair_verdict(
                d,"repair",[findings[0].upper().rstrip(".")+"!"]) if s=="RepairReview" else native(s,d)):
            self.assertEqual(self.repaired_plan(packet)["reason"],"draft_repair_no_progress")
        self.assertIsNone(self.db.execute("SELECT spec_hash FROM planner_runs WHERE revision=2").fetchone()["spec_hash"])

    def test_second_rejection_exhausts_followup_budget(self):
        packet,_,_=self.reject_cart()
        native=self.response
        new="Specify a known empty initial cart."
        with patch.object(self,"response",lambda s,d:self.repair_verdict(d,"repair",[new])
                          if s=="RepairReview" else native(s,d)):
            self.assertEqual(self.repaired_plan(packet)["reason"],"unresolved_draft_repair")
        second,_,_=self.followup(packet,new)
        with patch.object(self,"response",lambda s,d:self.repair_verdict(d,"repair",["A separate unmet observation is still required."])
                          if s=="RepairReview" else native(s,d)):
            self.assertEqual(self.repaired_plan(second)["reason"],"draft_repair_followup_limit")
        self.assertIsNone(self.db.execute("SELECT spec_hash FROM planner_runs WHERE revision=3").fetchone()["spec_hash"])


    def test_a_claimed_pass_with_unresolved_original_finding_does_not_seal(self):
        packet,_,_=self.reject_cart()
        native=self.response
        with patch.object(self,"response",lambda s,d:self.repair_verdict(d,outcome="unresolved")
                          if s=="RepairReview" else native(s,d)):
            self.assertEqual(self.repaired_plan(packet)["reason"],"draft_repair_no_progress")
        self.assertIsNone(self.db.execute("SELECT spec_hash FROM planner_runs WHERE revision=2").fetchone()["spec_hash"])

    def test_unchanged_field_and_tampered_successor_lineage_fail_closed(self):
        packet,_,_=self.reject_cart()
        bad=copy.deepcopy(packet)
        change=bad["changes"][0]
        change.update(after=DRAFT["acceptance"][0]["expect"],result=change["before"])
        with self.assertRaisesRegex(PermissionError,"unchanged"):
            self.repaired_plan(bad)
        finding="Specify the initial cart inputs explicitly."
        native=self.response
        with patch.object(self,"response",lambda s,d:self.repair_verdict(d,"repair",[finding])
                          if s=="RepairReview" else native(s,d)):
            self.assertEqual(self.repaired_plan(packet)["reason"],"unresolved_draft_repair")
        second,ancestor,_=self.followup(packet,finding)
        self.db.execute("""UPDATE agent_events SET digest=%s WHERE run_id=%s AND phase='finished'
                           AND step_id=(SELECT max(id) FROM planner_steps WHERE run_id=%s)""",
                        ("0"*64,ancestor,ancestor))
        self.calls.clear()
        with self.assertRaisesRegex(PermissionError,"Invalid sealed trace evidence"):
            self.repaired_plan(second)
        self.assertEqual(self.calls,[])
