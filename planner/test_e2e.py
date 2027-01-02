"""Global CLI and persisted lifecycle checks across all agents."""
import json
import os
import subprocess
import sys
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from collections import Counter
from datetime import datetime
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from . import policy, spec, tester, tools, trace
from .workflow_fixture import DRAFT, EDITS, REPO, WorkflowFixture


class Lifecycle(WorkflowFixture):
    def test_catalog_skill_is_registered_before_it_is_granted(self):
        from saarang import auth, configurables

        admin = auth.Principal("operator", "admin", "test")
        data = configurables.configure(self.store, "repo", admin)
        data = configurables.configure(self.store, "repo", admin, {
            "action": "create_skill", "revision": data["revision"],
            "yaml": "name: edge-cases\ninstructions: |-\n  Check boundary conditions.",
        })
        grants = policy.resolve(self.db, "repo", REPO)
        self.assertNotIn("edge-cases", grants["grants"])
        configurables.configure(self.store, "repo", admin, {
            "action": "assign", "scope": "project", "name": "edge-cases", "agent": "planner",
            "stages": ["all"], "revision": data["revision"],
        })
        grants = policy.resolve(self.db, "repo", REPO)
        self.assertIn("edge-cases", policy.route(policy.Request(kind="feature"), grants)["skills"])
        self.assertEqual(policy.require(grants, "edge-cases", "skill"), "Check boundary conditions.")

    def test_configurables_write_versioned_grants_to_the_bound_lineage(self):
        from saarang import auth, configurables

        admin = auth.Principal("operator", "admin", "test")
        data = configurables.configure(self.store, "repo", admin)
        capability = next(item for item in data["catalog"] if item["name"] == "review_api")
        assignment = {"scope": "project", "name": "review_api", "agent": "reviewer", "action": "assign",
                      "version": capability["versions"][0], "stages": ["api"], "revision": data["revision"]}
        saved = configurables.configure(self.store, "repo", admin, assignment)
        resolved = policy.resolve(self.db, "repo", REPO, agent="reviewer")
        self.assertEqual(resolved["grants"]["review_api"]["version"], assignment["version"])
        self.assertIn({"capability": "review_api", "stage": "api"}, resolved["skills"])
        with self.assertRaises(ValueError):
            configurables.configure(self.store, "repo", admin, {
                **assignment, "revision": saved["revision"], "scope": "unrelated",
            })
        configurables.configure(self.store, "repo", admin, {
            **assignment, "revision": saved["revision"], "action": "reset",
        })
        resolved = policy.resolve(self.db, "repo", REPO, agent="reviewer")
        self.assertEqual(resolved["skills"], [])
        self.assertTrue(resolved["grants"]["review_api"]["enabled"])

    def test_event_stream_resumes_within_the_current_ticket(self):
        from saarang.server import create_server
        self.plan()
        run = self.trace()["run_id"]
        with patch.dict(os.environ, SAARANG_PLANNER_SCOPE="repo"):
            server = create_server(self.journal)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.runner.close)
        self.addCleanup(server.shutdown)
        url = f"{server.origin}/planner/events?job={self.job}&run={run}"
        auth = {"Authorization": "Bearer " + server.token}

        def read(after):
            request = Request(url, headers={**auth, "Last-Event-ID": str(after)})
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                self.assertEqual(response.readline(), b"retry: 1000\n")
                response.readline()
                event_id = int(response.readline().split(b": ")[1])
                phase = response.readline().decode().strip().split(": ")[1]
                data = json.loads(response.readline().split(b": ", 1)[1])
                self.assertEqual((data["run_id"], data["id"], data["phase"]), (run, event_id, phase))
                self.assertNotIn("turn", data["progress"])
                return event_id

        events = self.db.execute("SELECT id FROM agent_events WHERE run_id=%s ORDER BY id", (run,)).fetchall()
        self.assertEqual(read(0), events[0]["id"])
        self.assertEqual(read(events[0]["id"]), events[1]["id"])
        with self.assertRaises(HTTPError) as rejected:
            read(events[-1]["id"] + 1)
        self.assertEqual(rejected.exception.code, 403)
        with self.assertRaises(HTTPError) as unauthorized:
            urlopen(url, timeout=5)
        self.assertEqual(unauthorized.exception.code, 403)

    def test_lifecycle(self):
        self.clarify = self.retry = True
        respond = self.response
        feeds = {}
        conversations = {}
        contexts = {}

        def capture(schema, data):
            contexts[schema] = data
            if schema in ("AcceptancePlan", "AcceptanceReview", "Candidate", "Verdict", "Scenarios"):
                feed = data["task_feeds"][0] if schema == "Scenarios" else data["task_feed"]
                feeds[schema] = feed
                conversations[schema] = {e.get("schema"): e for e in data["conversation"]}
            return respond(schema, data)

        self.response = capture
        question = self.plan()
        self.assertEqual(question["questions"], ["Which default quantity should be used?"])
        result = self.plan("--answer", "Use one item.")
        checksum = result["hash"]
        with self.assertRaises(PermissionError):
            self.build(checksum)
        with self.assertRaisesRegex(ValueError, "Spec hash mismatch"):
            self.approve("0"*64)
        self.assertEqual(self.approve(checksum)["approved"], checksum)
        build = self.build(checksum)
        self.assertEqual(build["status"], "verified")
        self.assertEqual(build["delivery"]["status"], "awaiting_review")
        self.assertEqual(build["edits"], EDITS)
        self.assertTrue(build["metrics"][0]["passed"])
        self.assertEqual(self.db.execute("SELECT handoff_protocol FROM planner_runs").fetchone()["handoff_protocol"], 1)
        self.assertIsNone(result["spec"].get("intake_requirements"))
        self.assertEqual(contexts["Review"]["run_envelope"]["run_id"], build["run_id"])
        self.assertEqual(contexts["Review"]["draft_envelope"]["digest"],
                         policy.digest(spec.NativeDraft.model_validate(DRAFT).model_dump(mode="json")))
        self.assertEqual(contexts["NativeDraft"]["run_envelope"]["revision"], 1)
        fixture = contexts["AcceptanceReview"]["fixture_envelope"]
        design = self.db.execute("SELECT step,details FROM planner_steps WHERE id=%s", (fixture["step_id"],)).fetchone()
        self.assertEqual((design["step"], design["details"]["suite_digest"]), ("test_plan", fixture["digest"]))
        for context in contexts.values():
            self.assertTrue(all("reply" not in event for event in context["conversation"]))
        for consumer, producer in (("Candidate", "NativeDraft"), ("Verdict", "Candidate"), ("Scenarios", "Verdict")):
            event = conversations[consumer][producer]
            durable = self.db.execute("SELECT payload FROM agent_events WHERE id=%s", (event["id"],)).fetchone()
            self.assertEqual(event["reply_digest"], policy.digest(durable["payload"]["turn"]["reply"]))
        self.assertEqual(contexts["Candidate"]["approved_task_context"]["decisions"], DRAFT["decisions"])
        self.assertEqual(contexts["Verdict"]["edits"], EDITS)
        self.assertEqual(contexts["Scenarios"]["contracts"][0]["checks"], DRAFT["acceptance"])
        for schema, action in (("Candidate", "implement"), ("Verdict", "sandbox"), ("Scenarios", "review")):
            self.assertIn(action, [e["action"] for e in feeds[schema]["episodes"]])
        for feed in feeds.values():
            self.assertEqual((feed["run_id"], feed["spec_hash"], feed["task_id"]),
                             (build["run_id"], checksum, "T1"))
            self.assertEqual(feed["revision"], 1)
            self.assertEqual(feed["checklist_id"], result["spec"]["execution"]["checklist"]["id"])
            self.assertEqual(set(feed["parent_ids"]), {"A1"})
            self.assertNotIn("requirements", feed)
        self.assertEqual({model for schema, model in self.calls if schema in ("Candidate", "Verdict", "Scenarios")},
                         {"gpt-6.1-terra"})
        self.assertEqual([model for schema, model in self.calls if schema == "Candidate"],
                         ["gpt-6.1-terra", "gpt-6.1-terra"])
        self.assertEqual(len(self.repo.writes), 4)
        self.repo.comments = [{"id": 31, "user": {"login": "reviewer", "type": "User"},
                               "body": "/saarang recheck"}]
        self.cli("watch", "--once", "--run", build["run_id"])
        self.repo.reviews = [{"id": 42, "user": {"login": "reviewer", "type": "User"},
                              "body": "", "commit_id": self.repo.head, "state": "APPROVED"}]
        self.cli("watch", "--once", "--run", build["run_id"])
        self.repo.pull.update(state="closed", merged_at="2026-01-01T00:00:00Z")
        self.cli("watch", "--once", "--run", build["run_id"])
        self.assertIsNone(self.cli("watch", "--once", "--run", build["run_id"]))
        history = self.trace()
        self.assertEqual(history["run_id"], build["run_id"])
        self.assert_inventory(history)
        from saarang import dashboard
        runs = dashboard.read_planner_runs("repo", self.store.snapshot()["jobs"])
        self.assertEqual([run["run_id"] for run in runs], [history["run_id"]])
        self.assertEqual(runs[0]["job_id"], self.job)
        self.assertEqual(runs[0]["state"], "merged")
        self.assertEqual(runs[0]["work"]["acceptance"][0]["id"], "A1")
        self.assertEqual(runs[0]["status"], "passed")
        self.assertTrue(any(event["status"] == "failed" for event in runs[0]["agent_work"]))
        if os.getenv("SAARANG_TEST_BROWSER"):
            # Observe terminal delivery before the replay adds newer build steps.
            self.browser()
        calls = list(self.calls)
        again = self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.assertEqual(again["candidate"], build["candidate"])
        self.assertEqual(self.calls, calls)

    def assert_inventory(self, history):
        # Steps are ordered by start, including nested model and QA work.
        expected = """
            preflight recall intake_review:waiting model clarify:waiting
            preflight clarify intake_review model prepare context repo_read graphify_index memory_read
            triage model draft model check_draft handoff_review model validate dispatch handoff:scheduled
            preflight approve:failed preflight approve
            build test_plan test_plan_review route_model implement:failed route_model implement sandbox
            test_acceptance review_static review
            integrate security_scan test_wave test_acceptance test_design test_scenarios measure publish
            watch recheck security_scan test_wave test_acceptance test_design test_scenarios measure watch watch
        """.split()
        steps = history["steps"]
        self.assertEqual([s["step"] + (":" + s["status"] if s["status"] != "passed" else "")
                          for s in steps], expected)
        self.assertEqual([s["reason"] for s in steps if s["status"] == "failed"],
                         ["ValueError", "invalid_model_response"])
        self.assertEqual([s["details"]["decision"] for s in steps if s["step"] == "model"
                          and "decision" in s["details"]], ["clarify", "pass", "ready", "pass"])
        attempts = Counter()
        for step in steps:
            key = (step["step"], step["task_id"])
            attempts[key] += 1
            self.assertEqual(step["attempt"], attempts[key])
            self.assertTrue(step["exit_criteria"])
            self.assertGreaterEqual(step["duration_ms"], 0)
            if step["step"] in ("handoff", "route_model", "implement", "sandbox", "review_static", "review"):
                self.assertEqual(step["task_id"], "T1")
        self.assertEqual(len({s["id"] for s in steps}), len(expected))
        logs = self.db.execute("SELECT id,event,created_at FROM run_log WHERE run_id=%s ORDER BY id",
                               (history["run_id"],)).fetchall()
        self.assertEqual([row["event"] for row in logs], """
            build_verified publication_prepared branch_intent pull_request_intent awaiting_review
            feedback recheck_passed feedback approved merged learning_proposed
        """.split())
        timeline = history["timeline"]
        self.assertEqual(len(timeline), 2*len(steps) + len(logs))
        entries = {entry["id"]: entry for entry in timeline}
        self.assertEqual(len(entries), len(timeline))
        self.assertEqual({entry["agent"] for entry in timeline},
                         {"planner", "owner", "developer", "reviewer", "tester", "delivery"})
        dates = [datetime.fromisoformat(entry["timestamp"]) for entry in timeline]
        self.assertEqual(dates, sorted(dates))
        for entry in timeline:
            self.assertEqual((entry["job"], entry["request_id"], entry["revision"], entry["run_id"]),
                             (self.job, self.store.snapshot()["jobs"][0]["ticket"], 1, history["run_id"]))
        for step in steps:
            start = entries[f"step:{step['id']}:start"]
            end = entries[f"step:{step['id']}:end"]
            self.assertEqual((start["status"], end["status"]), ("running", step["status"]))
            self.assertEqual((start["timestamp"], end["timestamp"]), (step["started_at"], step["finished_at"]))
            self.assertLess(timeline.index(start), timeline.index(end))
        for log in logs:
            event = entries[f"log:{log['id']}"]
            self.assertEqual((event["stage"], event["status"]), ("delivery", log["event"]))
            self.assertEqual(datetime.fromisoformat(event["timestamp"]), log["created_at"])
        self.assertEqual(self.trace(), history)
        self.assertEqual(len(self.repo.writes), 4)

    def test_pause_during_fixture_review_reuses_design_before_development(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        run_id = self.trace()["run_id"]
        respond = self.response
        paused = False

        def reply(schema, data):
            nonlocal paused
            if schema == "AcceptanceReview" and not paused:
                paused = True
                trace.control(self.db, run_id, True)
            return respond(schema, data)

        self.response = reply
        with self.assertRaises(trace.Paused):
            self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.assertFalse(any(s["step"] == "implement" for s in self.trace()["steps"]))
        self.cli("resume", run_id)
        self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        steps = self.trace()["steps"]
        self.assertEqual(sum(s["step"] == "test_plan" for s in steps), 1)
        self.assertEqual([s["status"] for s in steps if s["step"] == "test_plan_review"], ["waiting", "passed"])
        self.assertEqual(sum(s["step"] == "implement" for s in steps), 1)

    def test_pause_between_sandbox_and_review_then_resume(self):
        self.resume_tested_checkpoint(legacy=False)

    def test_legacy_approved_checkpoint_keeps_original_wire_protocol(self):
        self.resume_tested_checkpoint(legacy=True)

    def resume_tested_checkpoint(self, *, legacy):
        checksum = self.plan()["hash"]
        run_id = self.trace()["run_id"]
        if legacy:
            # Seed the same schema-default marker as a persisted pre-upgrade run.
            self.db.execute("UPDATE planner_runs SET handoff_protocol=DEFAULT WHERE id=%s", (run_id,))
        self.approve(checksum)
        respond = self.response

        def review_after_restart(schema, data):
            if schema == "Verdict":
                prior = next(event for event in data["conversation"] if event.get("schema") == "Candidate")
                self.assertEqual("reply" in prior, legacy)
                self.assertEqual("checklist_id" in data["task_feed"], not legacy)
            return respond(schema, data)

        self.response = review_after_restart
        verify = tester.run_acceptance

        def pause_after_sandbox(*args, **kwargs):
            result = verify(*args, **kwargs)
            with psycopg.connect(os.environ["SAARANG_PLANNER_DB"], autocommit=True, row_factory=dict_row) as db:
                trace.control(db, run_id, True)
            return result

        with patch.object(tester, "run_acceptance", pause_after_sandbox), self.assertRaises(trace.Paused):
            self.build(checksum)
        self.assertFalse(self.cli("pause", run_id)["changed"])
        self.assertEqual(self.repo.writes, [])
        self.assertEqual(self.trace()["steps"][-1]["step"], "test_acceptance")
        self.assertEqual(self.trace()["timeline"][-1]["reason"], "operator_pause")
        with self.assertRaises(trace.Paused):
            self.build(checksum)
        self.assertTrue(self.cli("resume", run_id)["changed"])
        self.assertFalse(self.cli("resume", run_id)["changed"])
        self.assertEqual(self.build(checksum)["delivery"]["status"], "awaiting_review")
        steps = [step["step"] for step in self.trace()["steps"]]
        for name in ("implement", "sandbox", "restore", "review", "publish"):
            self.assertEqual(steps.count(name), 1)
        self.assertEqual([e["status"] for e in self.trace()["timeline"] if e["stage"] == "control"],
                         ["paused", "resumed"])
        self.assertEqual(len(self.repo.writes), 4)
        bound = self.db.execute("SELECT handoff_protocol,spec_hash FROM planner_runs WHERE id=%s",
                                (run_id,)).fetchone()
        self.assertEqual((bound["handoff_protocol"], bound["spec_hash"]), (0 if legacy else 1, checksum))

    def test_unverified_writer_fixture_never_reaches_reviewer(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        reopen = tester.acceptance_snapshot

        def corrupt_on_handoff(db, run_id, handoff, browser, **options):
            db.execute("""UPDATE agent_events SET digest='wrong'
                          WHERE run_id=%s AND phase='finished' AND payload->>'step'='test_plan'""", (run_id,))
            return reopen(db, run_id, handoff, browser, **options)

        with patch.object(tester, "acceptance_snapshot", corrupt_on_handoff),                 self.assertRaisesRegex(PermissionError, "Unverified independent test evidence"):
            self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.assertIn("AcceptancePlan", [schema for schema, _ in self.calls])
        self.assertNotIn("AcceptanceReview", [schema for schema, _ in self.calls])

    def test_recover_interrupted_step_and_refuse_modified_checkpoint(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        with patch("planner.reviewer.review", side_effect=RuntimeError("Interrupted reviewer")), \
                self.assertRaisesRegex(RuntimeError, "Interrupted reviewer"):
            self.build(checksum)
        run_id = self.trace()["run_id"]
        self.db.execute("""INSERT INTO planner_steps(run_id,step,task_id,attempt,exit_criteria)
                           VALUES (%s,'review','T1',2,'Finish review')""", (run_id,))
        self.db.execute("UPDATE build_checkpoints SET digest='invalid' WHERE run_id=%s", (run_id,))
        with self.assertRaisesRegex(PermissionError, "checkpoint changed"):
            self.build(checksum)
        steps = self.trace()["steps"]
        self.assertEqual([(s["step"], s["status"]) for s in steps[-3:]],
                         [("review", "stopped"), ("build", "blocked"), ("restore", "blocked")])
        self.assertEqual(steps[-3]["reason"], "interrupted_process")
        self.assertEqual(self.repo.writes, [])

    def test_metrics_count_actual_calls_and_unknown_cost(self):
        checksum = self.plan()["hash"]
        self.assertIsNone(self.trace()["metrics"]["success_rate"])
        self.approve(checksum)
        self.build(checksum)
        metrics = self.trace()["metrics"]
        self.assertEqual((metrics["attempted"], metrics["completed"], metrics["verified"]), (1, 1, 1))
        self.assertEqual(metrics["success_rate"], 1.0)
        self.assertEqual(metrics["calls"], len(self.calls))
        self.assertEqual(metrics["input_tokens"], len(self.calls)*10)
        self.assertEqual(metrics["output_tokens"], len(self.calls)*20)
        self.assertIsNone(metrics["cost"])
        self.assertEqual(metrics["interventions"], 1)
        self.assertGreater(metrics["elapsed_ms"], 0)

    def test_parallel_tickets_have_separate_runs_checkpoints_and_workspaces(self):
        from threading import Barrier

        first = self.plan()["hash"]
        self.approve(first)
        first_run = self.trace()["run_id"]
        self.job = self.store.file_story(str(uuid4()), REPO, "New cart quantity",
                                         "Return one item. Verify it with a separate test.")
        original = self.response
        barrier = Barrier(2)

        def response(schema, data):
            result = original(schema, data)
            if schema == "NativeDraft":
                return json.loads(json.dumps(result).replace("T1", "T2").replace("test_value", "test_second"))
            if schema == "Candidate":
                barrier.wait(10)
                if data["handoff"]["task"] == "T2":
                    return json.loads(json.dumps(result).replace("test_value", "test_second"))
            if schema == "Scenarios" and data["contracts"][0]["task"] == "T2":
                return {**result, "cases": {"T2": ["test_default"]}}
            return result

        self.response = response
        second = self.plan()["hash"]
        self.approve(second)
        second_run = self.trace()["run_id"]
        batch = ["build-batch", "repo", "--db", self.journal, "--job", "1", first, "--job", "2", second]
        with self.assertRaises(ValueError):
            self.cli(*batch, "--job", "1", first)
        with self.assertRaises(ValueError):
            self.cli(*batch, "--workers", "5")
        results = self.cli(*batch)
        self.assertEqual([(r["job"], r["run_id"], r["status"]) for r in results],
                         [(1, first_run, "verified"), (2, second_run, "verified")])
        self.assertIn("test_value", results[0]["edits"]["test_app.py"])
        self.assertNotIn("test_second", results[0]["edits"]["test_app.py"])
        self.assertIn("test_second", results[1]["edits"]["test_app.py"])
        self.assertNotIn("test_value", results[1]["edits"]["test_app.py"])
        self.assertEqual({(row["run_id"], row["task_id"]) for row in self.db.execute(
            "SELECT run_id,task_id FROM build_checkpoints")}, {(first_run, "T1"), (second_run, "T2")})
        calls = list(self.calls)
        self.assertEqual(self.cli(*batch), results)
        self.assertEqual(self.calls, calls)
        self.assertEqual(self.repo.writes, [])

    def test_changed_revision_invalidates_approval_and_trace(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        job = self.store.snapshot()["jobs"][0]
        self.store.act(self.job, "takeover", job["approval"])
        job = self.store.snapshot()["jobs"][0]
        self.store.act(self.job, "revise", job["approval"], "Cart quantity\n\nUse a different quantity.")
        with self.assertRaises(PermissionError):
            self.build(checksum)
        self.assertIsNone(self.trace()["run_id"])
        self.assertEqual(self.repo.writes, [])

    def two_wave_plan(self):
        """T2 must consume the verified T1 snapshot and keep its tests intact."""
        draft = json.loads(json.dumps(DRAFT))
        draft["requirements"].append({"id": "R2", "source": "description",
                                      "statement": "Add a method returning twice the quantity."})
        draft["acceptance"].append({**draft["acceptance"][0], "id": "A2", "covers": ["R2"],
                                    "test_case": "test_total", "expect": "The doubled quantity equals two."})
        draft["tasks"].append({**draft["tasks"][0], "id": "T2", "covers": ["R2"], "checks": ["A2"],
                               "depends_on": ["T1"], "action": "Double the verified quantity in total().",
                               "steps": ["Implement total using the verified quantity", "Assert the new total in test_app.py"],
                               "deliverable": "A total of twice the default quantity."})
        draft["scenarios"][0]["checks"].append("A2")
        final = {
            "app.py": EDITS["app.py"] + "\ndef total(): return value() * 2\n",
            "test_app.py": EDITS["test_app.py"] + """
    def test_total(self):
        from app import total
        self.assertEqual(total(), 2)

    def test_total_type(self):
        from app import total
        self.assertIsInstance(total(), int)
""",
        }
        respond = self.response
        self.handoffs = []

        def reply(schema, data):
            if schema == "NativeDraft":
                return draft
            if schema == "Candidate":
                self.handoffs.append(data["handoff"])
                if data["handoff"]["task"] == "T2":
                    self.assertEqual(data["source"], EDITS)
                    return {"edits": final, "unit_tests": [{"test_file": "test_app.py", "test_case": "test_total_type"}]}
            if schema == "Scenarios":
                return {"source": """import unittest
from app import value, total

class Cart(unittest.TestCase):
    def test_default(self):
        self.assertEqual(value(), 1)
    def test_total(self):
        self.assertEqual(total(), 2)
""", "cases": {"T1": ["test_default"], "T2": ["test_total"]}}
            return respond(schema, data)

        self.response = reply
        plan = self.plan()
        self.approve(plan["hash"])
        return plan, final

    def test_dependent_task_receives_verified_handoff_in_order(self):
        plan, final = self.two_wave_plan()
        waves = plan["spec"]["execution"]["waves"]
        self.assertEqual([w["pattern"] for w in waves], ["sequence", "sequence"])
        self.assertEqual([w["handoffs"][0]["depends_on"] for w in waves], [[], ["T1"]])
        result = self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        self.assertEqual(self.handoffs, [w["handoffs"][0] for w in waves])
        self.assertEqual(result["edits"], final)
        rows = self.db.execute("SELECT wave,edits,receipts FROM build_waves ORDER BY wave").fetchall()
        self.assertEqual([(r["wave"], r["edits"]) for r in rows], [(1, EDITS), (2, final)])
        self.assertEqual([r["receipts"][-1]["acceptance_ids"] for r in rows], [["A1"], ["A1", "A2"]])
        self.assertEqual(rows[1]["receipts"][-1]["unit_count"], 2)
        self.assertEqual(rows[1]["receipts"][-1]["independent_cases"], {"T1": ["test_default"], "T2": ["test_total"]})
        steps = self.trace()["steps"]
        self.assertEqual([(s["step"], s["task_id"]) for s in steps if s["step"] in
                          ("handoff", "implement", "sandbox", "review", "integrate", "test_wave")], [
            ("handoff", "T1"), ("handoff", "T2"),
            ("implement", "T1"), ("sandbox", "T1"), ("review", "T1"), ("integrate", None), ("test_wave", None),
            ("implement", "T2"), ("sandbox", "T2"), ("review", "T2"), ("integrate", None), ("test_wave", None)])
        first = next(s for s in steps if s["step"] == "integrate")
        second = next(s for s in steps if s["step"] == "implement" and s["task_id"] == "T2")
        self.assertLessEqual(datetime.fromisoformat(first["finished_at"]), datetime.fromisoformat(second["started_at"]))
        self.assertEqual(self.repo.writes, [])

    def test_failed_first_wave_blocks_dependent_task_and_delivery(self):
        plan, _ = self.two_wave_plan()
        self.unsafe = True
        with patch.object(tools, "sandbox", self.scan), self.assertRaisesRegex(ValueError, "Combined wave blocked"):
            self.build(plan["hash"])
        self.assertEqual([h["task"] for h in self.handoffs], ["T1"])
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM build_waves").fetchone()["n"], 0)
        self.assertFalse(any(s["task_id"] == "T2" and s["step"] != "handoff" for s in self.trace()["steps"]))
        self.assertEqual(self.repo.writes, [])

    def test_process_exit_after_checkpoint_recovers_without_duplicate_work(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        # Child uses only the same fixture transport as the parent. A hard exit
        # bypasses the context managers, including the database trace finalizer.
        script = """
import os, sys
from pathlib import Path
from unittest.mock import patch
from saarang import project
from planner import developer, tools
from planner.build import Build
from planner.workflow_fixture import REPO, Repository, WorkflowFixture

fixture = WorkflowFixture()
fixture.journal = Path(sys.argv[1])
fixture.job = 1
fixture.calls = []
fixture.clarify = fixture.retry = fixture.defect = fixture.unsafe = False
fixture.repo = Repository(REPO)
def stop_after_checkpoint(*args):
    save(*args)
    os._exit(73)

save = Build.checkpoint
with patch.object(project, "github_request", lambda path, active, body=None: fixture.repo(path, body)), \
     patch.object(project.shutil, "which", return_value="codex"), \
     patch.object(project, "run", fixture.codex), \
     patch.object(developer, "sandbox", fixture.local_suite), \
     patch.object(tools, "sandbox", fixture.scan), \
     patch.object(Build, "checkpoint", stop_after_checkpoint):
    fixture.cli("build", "repo", 1, sys.argv[2], "--db", fixture.journal)
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.journal), checksum],
                                capture_output=True, timeout=45)
        self.assertEqual(result.returncode, 73, result.stderr.decode()[-500:])
        self.assertEqual(self.trace()["steps"][-1]["step"], "test_acceptance")
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM build_checkpoints").fetchone()["n"], 1)
        self.assertEqual(self.repo.writes, [])
        self.assertEqual(self.build(checksum)["delivery"]["status"], "awaiting_review")
        steps = self.trace()["steps"]
        self.assertEqual([(s["step"], s["status"], s["reason"]) for s in steps if s["step"] == "build"],
                         [("build", "stopped", "interrupted_process"), ("build", "passed", "complete")])
        for name in ("implement", "sandbox", "restore", "review", "publish"):
            self.assertEqual([s["step"] for s in steps].count(name), 1)
        self.assertEqual(len(self.repo.writes), 4)
        self.assertEqual(self.build(checksum)["delivery"]["status"], "awaiting_review")
        self.assertEqual(len(self.repo.writes), 4)
