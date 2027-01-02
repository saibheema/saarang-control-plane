import hashlib
import json
from pathlib import Path
import subprocess
import os
import unittest
from unittest.mock import patch

from . import build, router, tester, tools
from .workflow_fixture import EDITS, SOURCE, WorkflowFixture


class TesterTests(unittest.TestCase):
    def test_optional_evidence_and_recursive_privacy(self):
        case = tester.AcceptanceCase(check_id="A02", name="held", driver="download", inputs={},
                                     absent_or_null=["evidence"], forbidden_text=["sentinel"],
                                     expected={"outcome": "held"}, defect="Leak another result",
                                     wrong_output={"outcome": "held", "evidence": {"after": {}}})
        self.assertTrue(tester.accepts(case, case.expected))
        self.assertTrue(tester.accepts(case, dict(case.expected, evidence=None)))
        self.assertFalse(tester.accepts(case, case.wrong_output))
        for nested in ({"sentinel_key": 1}, [{"label": "ticket:sentinel"}]):
            self.assertFalse(tester.accepts(case, dict(case.expected, events=[nested])))

    @unittest.skipUnless(os.getenv("SAARANG_TEST_DEVELOPER_IMAGE"), "Requires a local developer image")
    def test_store_and_serializer_observations_in_docker(self):
        from .test_execution import READ_ONLY, UI
        grants, files, _ = self.browser_inputs()
        files.update({path: Path(path).read_text() for path in READ_ONLY})
        grants["paths"] = list(files)
        task = {"read_paths": list(files), "write_paths": [UI],
                "checks": [{"id": "A03", "test_file": "test.py"}]}
        case = tester.AcceptanceCase(check_id="A03", name="store", driver="serializer",
                                     inputs={"store_fixture": "filed"}, expected={"state": "queued", "attempt": 0},
                                     defect="Skip filed jobs", wrong_output={"state": "held"})

        def observe(body):
            files[UI] = ("// BEGIN JOB EXPORT\nfunction serializeJobExport(input) {" + body +
                         "}\n// END JOB EXPORT")
            tester.validate_acceptance(tester.AcceptancePlan(cases=[case]), task, "job_export")
            return tester.observe_acceptance(grants, task, files, case)

        self.assertTrue(tester.accepts(case, observe("return input.jobs[0]")))
        case.inputs = {"store_fixture": "review"}
        case.expected = {"state": "review", "attempt": 1, "evidence": {
            "before": {"checks": [False]*4 + [True]}, "after": {"checks": [True]*5}}}
        self.assertTrue(tester.accepts(case, observe("return input.jobs[0]")))
        case.inputs = tester.export_contract()["snapshot_example"]
        case.expected = {"error": True}
        self.assertTrue(tester.accepts(case, observe("throw Error()")))
        for body in ("return {error:true}", "input.events.reverse(); throw Error()"):
            with self.assertRaisesRegex(ValueError, "did not complete"):
                observe(body)

    def test_export_document_comparison_can_require_absence_and_exact_keys(self):
        case = tester.AcceptanceCase(check_id="A08", name="without_planner", driver="download",
                                     inputs={}, expected={"job_id": 41}, absent=["planner"],
                                     defect="Export a partial timeline", wrong_output={"job_id": 41, "planner": {}})
        self.assertTrue(tester.accepts(case, {"job_id": 41, "revision": 2}))
        self.assertFalse(tester.accepts(case, case.wrong_output))
        case.exact = True
        self.assertFalse(tester.accepts(case, {"job_id": 41, "extra": True}))
        self.assertTrue(tester.accepts(case, {"job_id": 41}))

    def test_python_driver_uses_matches_fields_and_respects_exact_flag(self):
        case = tester.AcceptanceCase(
            check_id="AC-1", name="subset_with_sentinel", driver="python",
            inputs={"module": "saarang.dashboard", "function": "project", "args": [], "kwargs": {}},
            expected={"runs": [{"why": "__nonempty_str__"}]},
            exact=False, defect="Blank why string", wrong_output={"runs": [{"why": ""}]},
        )
        self.assertTrue(tester.accepts(case, {"summary": {"total": 1}, "runs": [{"why": "waiting", "extra": 1}]}))
        self.assertFalse(tester.accepts(case, {"summary": {"total": 1}, "runs": [{"why": "   "}]}))
        case.exact = True
        self.assertFalse(tester.accepts(case, {"summary": {"total": 1}, "runs": [{"why": "waiting"}]}))
        self.assertTrue(tester.accepts(case, {"runs": [{"why": "waiting"}]}))

    def test_negative_control_must_fail_the_actual_comparison(self):
        handoff = {"checks": [{"id": "A1", "test_file": "test.py"}], "read_paths": ["saarang/ui/app.js"]}
        case = tester.AcceptanceCase(check_id="A1", name="identity", driver="serializer",
                                     inputs={"jobs": [{"id": 41}], "events": []}, expected={"job_id": 41},
                                     defect="The revision came from another job.",
                                     wrong_output={"job_id": 41, "revision": 3})
        with self.assertRaisesRegex(ValueError, "accepts its negative control"):
            tester.validate_acceptance(tester.AcceptancePlan(cases=[case]), handoff, "job_export")
        case.expected["revision"] = 2
        tester.validate_acceptance(tester.AcceptancePlan(cases=[case]), handoff, "job_export")
        self.assertNotIn("PRIVATE", json.dumps(tester.difference({"id": 1}, {"id": "PRIVATE"})))

    def test_correction_preserves_unrelated_tests_and_untouched_candidate_files(self):
        handoff = {"write_paths": list(EDITS), "checks": [{"id": "A1", "test_file": "test_app.py",
                                                           "test_case": "test_value"}]}
        failures = [{"check_id": "A1"}]
        prior = {**SOURCE, **EDITS, "app.py": "def value(): return 2\n"}
        delta = build.Candidate(edits={"app.py": [{"before": "return 2", "after": "return 1"}]})
        patch = build.correct_candidate(handoff, SOURCE, prior, delta, failures)
        self.assertEqual(build.apply_edits(handoff, SOURCE, patch), EDITS)
        delta = build.Candidate(edits={"test_app.py": [{"before": "value(), int", "after": "value(), object"}]})
        with self.assertRaises(build.EditError):
            build.correct_candidate(handoff, SOURCE, prior, delta, failures)

    @unittest.skipUnless(os.getenv("SAARANG_TEST_DEVELOPER_IMAGE"), "Requires a local developer image")
    def test_export_controls_reject_shared_positions_and_incomplete_history(self):
        grants, files, _ = self.browser_inputs()
        handoff = {"read_paths": list(files), "checks": [
            {"id": "A04", "test_file": "test.py", "test_case": "test_export_revision_and_attempt_isolation"},
            {"id": "A07", "test_file": "test.py", "test_case": "test_export_planner_identity_subtests"}]}
        stages = tester.planner_stages({"planner/trace.py": Path("planner/trace.py").read_text()})
        cases = tester.export_controls(handoff, stages)
        tester.validate_acceptance(tester.AcceptancePlan(cases=cases), handoff, "job_export")
        self.assertTrue({"test_plan", "test_plan_review", "test_acceptance"} <= set(stages))
        self.assertEqual([row["stage"] for row in cases[1].expected["planner"]["timeline"]], stages)
        for case in cases:
            for document, passed in ((case.expected, True), (case.wrong_output, False)):
                files["saarang/ui/app.js"] = ("// BEGIN JOB EXPORT\nfunction serializeJobExport() {return "
                                               + json.dumps(document) + ";}\n// END JOB EXPORT")
                actual = tester.observe_acceptance(grants, handoff, files, case)
                self.assertIs(tester.accepts(case, actual), passed)

    def test_frozen_fixture_preserves_check_map_order_after_jsonb_round_trip(self):
        reply = {"cases": [{"inputs": {"checks": {"beta": True, "alpha": False}}}]}
        encoded = json.dumps(reply)
        reordered = json.loads(json.dumps(reply, sort_keys=True))
        original = tester.model_reply({"reply": reordered, "ordered_reply": encoded})
        self.assertEqual(list(original["cases"][0]["inputs"]["checks"]), ["beta", "alpha"])
        fixed = tester.acceptance_digest("run", "spec", {}, original, ordered=True)
        self.assertNotEqual(fixed, tester.acceptance_digest("run", "spec", {}, reordered, ordered=True))
        self.assertEqual(tester.acceptance_digest("run", "spec", {}, original, ordered=False),
                         tester.acceptance_digest("run", "spec", {}, reordered, ordered=False))
        with self.assertRaises(PermissionError):
            tester.model_reply({"reply": {"cases": []}, "ordered_reply": encoded})

    def test_success_download_requires_the_journal_not_planner_stage_vocabulary(self):
        paths = ["saarang/ui/app.js", "saarang/ui/index.html"]
        handoff = {"checks": [{"id": "A01", "test_file": "tests/test_portable.py"}], "read_paths": paths}
        case = tester.AcceptanceCase(
            check_id="A01", name="waiting_review", driver="download",
            inputs={"jobs": [{"id": 41, "revision": 2}],
                    "events": [{"job": 41, "revision": 2, "stage": "review", "status": "waiting"}]},
            expected={"job_id": 41}, wrong_output={"job_id": 42},
            defect="The export identifies the unrelated job.")
        plan = tester.AcceptancePlan(cases=[case])
        with self.assertRaisesRegex(ValueError, "requires a journal stage"):
            tester.validate_acceptance(plan, handoff, "job_export", with_host_coverage=True)
        case.inputs["events"][0]["stage"] = "approval"
        tester.validate_acceptance(plan, handoff, "job_export", with_host_coverage=True)

    def test_export_coverage_includes_distinct_build_and_planner_variants(self):
        handoff = {"checks": [{"id": check_id, "test_file": "tests/test_portable.py", "test_case": method}
                              for check_id, method in tester.EXPORT_VARIANT_METHODS.items()],
                   "read_paths": ["saarang/ui/app.js", "saarang/ui/index.html",
                                  "saarang/store.py", "saarang/fixture.py"]}
        cases = {case.name: case for case in tester.export_coverage(handoff)}
        self.assertEqual(cases["coverage_reject_foreign_attempt"].inputs["events"][0]["attempt"], 2)
        self.assertEqual(cases["coverage_reject_unsafe_build"].inputs["events"][1]["detail"]["build"], 2**53)
        two_cards = cases["coverage_reject_second_missing_job_id"].inputs
        self.assertEqual(two_cards["export_job_index"], 1)
        self.assertNotIn("id", two_cards["jobs"][1])
        self.assertNotIn("id", two_cards["jobs"][0])
        self.assertNotEqual(two_cards["jobs"][0]["task"], two_cards["jobs"][1]["task"])
        blocked = cases["coverage_planner_mixed"]
        self.assertTrue(tester.accepts(blocked, blocked.expected))
        self.assertFalse(tester.accepts(blocked, {**blocked.expected, "planner": {}}))
        held = cases["coverage_held_takeover"]
        self.assertTrue(tester.accepts(held, {**held.expected, "evidence": None}))
        self.assertFalse(tester.accepts(held, held.wrong_output))
        self.assertTrue(all(not tester.accepts(case, case.wrong_output) for case in cases.values()))
        self.assertEqual(tester.export_coverage({"checks": handoff["checks"][:1]}), [])

    def test_rejection_checks_alert_markers_without_exposing_text(self):
        path = "saarang/ui/app.js"
        page = "saarang/ui/index.html"
        files = {path: "", page: ""}
        grants = {"paths": list(files), "images": {"developer": {"image": "sha256:" + "a"*64}}}
        handoff = {"checks": [], "read_paths": list(files)}
        case = tester.AcceptanceCase(check_id="A05", name="reject", driver="reject",
                                     inputs={"jobs": [{"id": 1}], "events": []},
                                     expected={"alerts": 1, "downloads": 0},
                                     forbidden_text=["PRIVATE_SENTINEL"],
                                     defect="Allow a rejected export to download.",
                                     wrong_output={"alerts": 0, "downloads": 1})
        for alert, leaked in (("Unable to export", False), ("Error: PRIVATE_SENTINEL", True)):
            result = subprocess.CompletedProcess([], 0, json.dumps({"alerts": [alert], "downloads": 0}), "")
            with patch.object(tester.developer, "sandbox", return_value=result):
                if leaked:
                    with self.assertRaises(tester.BrowserFailure) as failure:
                        tester.observe_acceptance(grants, handoff, files, case)
                    self.assertEqual(failure.exception.code, "sensitive_rejection_alert")
                    self.assertNotIn(alert, str(failure.exception))
                else:
                    self.assertEqual(tester.observe_acceptance(grants, handoff, files, case), case.expected)

    def test_acceptance_plan_requires_covered_public_interfaces(self):
        handoff = {"checks": [{"id": "A1", "test_file": "test_app.py"}, {"id": "A2", "test_file": "test_app.py"}],
                   "read_paths": ["app.py", "test_app.py"]}
        case = tester.AcceptanceCase(check_id="A1", name="boundary", driver="python", expected=1,
                                     defect="Return the old default.", wrong_output=0,
                                     inputs={"module": "app", "function": "value", "args": [], "kwargs": {}})
        with self.assertRaisesRegex(ValueError, "every assigned check"):
            tester.validate_acceptance(tester.AcceptancePlan(cases=[case]), handoff, None)
        for inputs in ({"module": "test_app"}, {"module": "unapproved"}, {"function": "_internal"},
                       {"script": "print(1)"}):
            other = case.model_copy(update={"check_id": "A2", "name": "negative", "inputs": {**case.inputs, **inputs}})
            with self.assertRaises(ValueError):
                tester.validate_acceptance(tester.AcceptancePlan(cases=[case, other]), handoff, None)

    def test_ordered_observations_distinguish_reversed_verdicts_and_missing_entries(self):
        expected = {"verification_history": [
            {"position": 0, "passed": None}, {"position": 0, "passed": True},
            {"position": 1, "passed": None}, {"position": 1, "passed": False}],
            "evidence": {"after": {"checks": [True, False]}},
            "planner": {"timeline": [{"stage": "handoff"}, {"stage": "review"}]}}
        self.assertTrue(tester.matches_fields({**expected, "revision": 2}, expected))
        swapped = [{**row, "position": 1 - row["position"]} for row in expected["verification_history"]]
        self.assertFalse(tester.matches_fields({**expected, "verification_history": swapped}, expected))
        self.assertFalse(tester.matches_fields({**expected, "evidence": {"after": {"checks": [False, True]}}}, expected))
        self.assertFalse(tester.matches_fields({**expected, "planner": {"timeline": [{"stage": "review"}]}}, expected))
        self.assertFalse(tester.matches_fields({"passed": 1}, {"passed": True}))

    def browser_inputs(self):
        checks = [{"id": key, "test_case": value} for key, value in tester.EXPORT_CASES.items()]
        grants = {"paths": ["saarang/ui/index.html", "saarang/ui/app.js"],
                  "images": {"developer": {"image": os.getenv("SAARANG_TEST_DEVELOPER_IMAGE", "")}},
                  "grants": {"qa_test": {"enabled": True, "version": 1, "kind": "tool",
                                        "settings": {"test_file": "protected.py", "browser": "job_export"}}}}
        files = {"saarang/ui/index.html": Path("saarang/ui/index.html").read_text(), "saarang/ui/app.js": ""}
        return grants, files, checks

    def test_browser_gate_rejects_missing_or_forged_receipts(self):
        grants, files, checks = self.browser_inputs()
        for result in (subprocess.CompletedProcess([], 1, "", "PRIVATE"),
                       subprocess.CompletedProcess([], 0, "[]", ""),
                       subprocess.CompletedProcess([], 0, "PRIVATE", ""),
                       subprocess.CompletedProcess([], 0, '[{"id":41}]', "")):
            with patch.object(tester.developer, "sandbox", return_value=result), \
                    self.assertRaisesRegex(ValueError, "Independent browser"):
                tester.browser_evidence(grants, files, checks)
        with self.assertRaises(PermissionError):
            tester.browser_evidence(grants, files, checks[:2])
        grants["grants"]["qa_test"]["settings"].pop("browser")
        with self.assertRaises(PermissionError):
            tester.browser_evidence(grants, files, checks)

    @unittest.skipUnless(os.getenv("SAARANG_TEST_DEVELOPER_IMAGE"), "Requires a local browser image")
    def test_independent_browser_requires_actual_distinct_downloads(self):
        grants, files, checks = self.browser_inputs()
        # These fixed documents are fixture data. The test page only offers the
        # prebuilt files; it contains no product serializer or job export logic.
        def record(job, revision, state, suffix, timeline):
            run_id = hashlib.sha256(("story:PRIVATE_SYNTHETIC_" + suffix + str(revision)).encode()).hexdigest()
            return {"job_id": job, "revision": revision, "run_id": run_id, "outcome": state,
                    "events": [{"id": i,"stage": stage,"status": status,"created": 1700000000+i}
                               for i,stage,status in timeline]}

        complete = record(41, 2, "complete", "FIRST", [
            (1,"intake","accepted"),(3,"planner","running"),(5,"approval","waiting"),
            (6,"approval","approved"),(7,"developer","running"),(8,"approval","waiting"),
            (9,"delivery","complete")])
        complete.update(approvals=[6,9], evidence={"candidate":"c"*64})
        held = record(77, 3, "held", "SECOND", [(2,"intake","accepted"),(4,"approval","held")])
        stub = """
        fetch("/snapshot");
        const view=document.querySelector("#view");
        const add=(name,action,cls="")=>{
          const b=document.createElement("button");
          b.textContent=name;b.onclick=action;b.className=cls;view.append(b);
        };
        const offer=(data,name)=>{
          const e=document.createElement("a");e.download=name;
          e.href=URL.createObjectURL(new Blob([data]));e.click();
        };
        document.querySelector('[data-page="Jobs"]').onclick=()=>{
          view.replaceChildren();
          for(const [label,documentBytes] of Object.entries(FILES)){
            add(label,()=>{
              view.replaceChildren();
              add("Timeline",()=>{});
              add("Export JSON",()=>offer(documentBytes,"fixture.json"));
              if(label.startsWith("Hold")) add("Hand back",()=>{});
              else add("Download patch",async()=>{
                const res=await fetch("/story/patch",{method:"POST",body:JSON.stringify({
                  id:41,approval:"PRIVATE_SYNTHETIC_APPROVED"})});
                offer((await res.json()).patch,"fixture.patch");
              });
            },"card");
          }
        };
        """
        def page(held_file):
            return "const FILES="+json.dumps({"Normalize a label":json.dumps(complete),
                                              "Hold a label":json.dumps(held_file)})+";"+stub
        files["saarang/ui/app.js"] = page(held)
        result = tester.browser_evidence(grants, files, checks)
        self.assertEqual([x["outcome"] for x in result["downloads"]], ["complete", "held", "complete"])
        self.assertEqual([x["id"] for x in result["downloads"]], [41,77,41])
        self.assertEqual(result["downloads"][0]["digest"], hashlib.sha256(json.dumps(complete).encode()).hexdigest())
        self.assertNotIn("PRIVATE", json.dumps(result))
        for invalid in (complete, {**held, "raw": "PRIVATE_SYNTHETIC_LEAK"}):
            files["saarang/ui/app.js"] = page(invalid)
            with self.assertRaisesRegex(tester.BrowserFailure, "Independent browser"):
                tester.browser_evidence(grants, files, checks)

    def test_scenario_requires_exact_task_mapping_and_assertion(self):
        good = tester.Scenarios(source="class Suite:\n    def test_case(self): self.assertEqual(item(), 1)",
                                cases={"T1": "test_case"})
        tester.validate_scenarios(good, ["T1"])
        with self.assertRaises(ValueError):
            tester.validate_scenarios(good, ["T1", "T2"])
        with self.assertRaises(ValueError):
            tester.validate_scenarios(good.model_copy(update={"source": "def test_case(self): pass"}), ["T1"])
        multi = tester.Scenarios(source=good.source + "\n    def test_more(self): self.assertEqual(item(), 2)",
                                 cases={"T1": "test_case, test_more"})
        tester.validate_scenarios(multi, ["T1"])
        self.assertEqual(multi.cases["T1"], ["test_case", "test_more"])

    def test_scenarios_reject_shadowed_and_unreachable_assertions(self):
        for body in ("def test_case(self):\n    return\n    self.assertEqual(value(), 1)",
                     "def test_case(self): self.assertEqual(value(), 1)\n" * 2,
                     "def test_case(self): self.assertEqual(1, 1)"):
            with self.subTest(body=body), self.assertRaises(ValueError):
                tester.validate_scenarios(tester.Scenarios(source=body, cases={"T1": ["test_case"]}), ["T1"])

    def test_security_scan_blocks_high_and_redacts_snippets(self):
        grants = {"grants": {"safe_anything": {"enabled": True, "kind": "tool", "version": 1,
                  "settings": {"image": "sha256:" + "a"*64}}}}
        data = {"files_scanned": 1, "dependency_check": {"status": "skipped"},
                "findings": [{"rule": "example", "severity": "high", "path": "a.py", "line": 1,
                              "snippet": "private content"}]}
        with patch("planner.tools.sandbox", return_value=data):
            report = tester.scan(grants, {"a.py": "pass"})
            self.assertFalse(report["passed"])
            self.assertNotIn("private content", str(report))
            data["findings"][0]["severity"] = "medium"
            self.assertTrue(tester.scan(grants, {"a.py": "pass"})["passed"])
            data["incomplete"] = ["unreadable file"]
            with self.assertRaises(ValueError):
                tester.scan(grants, {"a.py": "pass"})

    def test_scanner_grant_and_inline_suppression(self):
        with self.assertRaises(PermissionError):
            tester.scan({"grants": {}}, {"a.py": "pass"})
        grants = {"grants": {"safe_anything": {"enabled": True, "kind": "tool", "version": 1,
                  "settings": {"image": "sha256:" + "a"*64}}}}
        with self.assertRaises(ValueError):
            tester.scan(grants, {"a.py": "# safe-anything:ignore"})


class TesterIntegration(WorkflowFixture):
    def test_malformed_json_retries_with_coordinates_and_private_diagnostic(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        bad = '{"cases":[{"name":"PRIVATE_PARTIAL'
        sent = []

        def transport(command, active, timeout, *, payload, **options):
            request = json.loads(payload.splitlines()[-1])
            if request["schema"]["title"] == "AcceptancePlan":
                sent.append(request["data"])
                if len(sent) == 1:
                    event = {"item": {"type": "agent_message", "text": bad}}
                    done = {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}
                    return subprocess.CompletedProcess(command, 0, json.dumps(event) + "\n" + json.dumps(done))
            return self.codex(command, active, timeout, payload=payload, **options)

        with patch.object(tester.project, "run", transport):
            self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        issue, = sent[1]["invalid_response"]["validation"]
        self.assertEqual(issue["code"], "incomplete_json")
        self.assertEqual(issue["line"], 1)
        self.assertNotIn("PRIVATE_PARTIAL", json.dumps(sent[1]))
        step = next(s for s in self.trace()["steps"] if s["step"] == "test_plan")
        path = Path(os.environ["SAARANG_ARTIFACT_DIR"]) / "diagnostics" / step["details"]["diagnostic_file"]
        self.assertEqual(json.loads(path.read_text())["response"], bad)

    def test_invalid_test_plan_and_review_correct_before_development(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        explanation = "The supplied evidence does not include " + "structure " * 200 + "PRIVATE_DETAIL"
        calls = []

        def reply(schema, data):
            self.assertNotIn("PRIVATE_DETAIL", json.dumps(data))
            if schema in ("AcceptancePlan", "AcceptanceReview"):
                calls.append(schema)
                if calls.count(schema) == 1:
                    return {"error": explanation}
                self.assertTrue(any(item["code"] == "missing" for item in data["invalid_response"]["validation"]))
            return respond(schema, data)

        self.response = reply
        result = self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.assertEqual(self.cli("build", "repo", self.job, checksum, "--db", self.journal), result)
        self.assertEqual(calls, ["AcceptancePlan"]*2 + ["AcceptanceReview"]*2)
        steps = self.trace()["steps"]
        self.assertNotIn("PRIVATE_DETAIL", json.dumps(steps))
        for stage in ("test_plan", "test_plan_review"):
            failed, passed = [s for s in steps if s["step"] == stage]
            self.assertEqual(failed["reason"], "invalid_test_response")
            self.assertEqual(passed["status"], "passed")
            self.assertEqual(passed["details"]["corrects"], failed["id"])
            path = Path(os.environ["SAARANG_ARTIFACT_DIR"]) / "diagnostics" / failed["details"]["diagnostic_file"]
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            diagnostic = json.loads(path.read_text())
            self.assertEqual(diagnostic["response"], {"error": explanation})
            self.assertEqual(diagnostic["step"], failed["id"])
        self.assertEqual(sum(s["step"] == "implement" for s in steps), 1)

    def test_repeated_invalid_design_stops_across_restart(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response

        def reply(schema, data):
            answer = respond(schema, data)
            if schema == "AcceptancePlan":
                answer["cases"][0]["wrong_output"] = 1
            return answer

        self.response = reply
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "correction limit"):
                self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        steps = self.trace()["steps"]
        self.assertEqual(sum(s["step"] == "test_plan" for s in steps), 2)
        self.assertFalse(any(s["step"] in ("test_plan_review", "implement", "integrate") for s in steps))

    def test_rejected_design_returns_to_tester_once_before_developer(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        finding = "A1 should also reject a doubled quantity."
        reviews = []

        def reply(schema, data):
            result = respond(schema, data)
            if schema == "AcceptanceReview":
                reviews.append(data["fixtures"])
                if len(reviews) == 1:
                    return {"status": "block", "checks": ["A1"], "findings": [finding]}
            if schema == "AcceptancePlan" and "correction" in data:
                self.assertEqual(data["correction"]["findings"], [finding])
                case = data["correction"]["previous_cases"][0]
                result["cases"].append(dict(case, name="double", defect="Double the default quantity.", wrong_output=2))
            if schema == "Candidate":
                self.assertEqual(data["independent_tests"]["cases"], reviews[1]["cases"])
            return result

        self.response = reply
        result = self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.assertEqual(self.cli("build", "repo", self.job, checksum, "--db", self.journal), result)
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "test_plan_review"], ["blocked", "passed"])
        self.assertEqual(sum(s["step"] == "implement" for s in steps), 1)
        evidence, = result["verification"][0]["independent_acceptance"]
        self.assertEqual(evidence["case_ids"], ["case_a1", "double"])
        self.assertEqual(len(evidence["results"]), 2)
        self.assertTrue(all(r["expected"] == r["observed"] == {"value": 1} for r in evidence["results"]))
        self.db.execute("UPDATE planner_steps SET details=details #- '{results,1}' WHERE id=%s", (evidence["step_id"],))
        self.assertEqual(self.trace()["metrics"]["verified"], 0)
        with self.assertRaisesRegex(PermissionError, "acceptance evidence"):
            self.cli("build", "repo", self.job, checksum, "--db", self.journal)

    def test_quality_rejection_stops_before_the_first_developer_call(self):
        plan = self.plan()
        self.approve(plan["hash"])
        respond = self.response
        def review(schema, data):
            if schema == "AcceptanceReview":
                self.assertNotIn("edits", data)
                self.assertEqual(data["fixtures"]["cases"][0]["expected"], 1)
                return {"status": "block", "checks": ["A1"], "findings": ["Missing an edge case."]}
            return respond(schema, data)
        self.response = review
        with self.assertRaisesRegex(ValueError, "test design"):
            self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "test_plan_review"], ["blocked"])
        self.assertEqual(steps[-1]["step"], "test_plan")
        self.assertEqual(steps[-1]["status"], "failed")
        self.assertFalse(any(s["step"] == "implement" for s in steps))
        self.assertEqual(self.repo.writes, [])

    def test_frozen_expectation_rejects_a_green_but_wrong_developer_test(self):
        plan = self.plan()
        self.approve(plan["hash"])
        respond = self.response
        digests = []
        def reply(schema, data):
            result = respond(schema, data)
            if schema == "Candidate":
                digests.append(data["independent_tests"]["digest"])
                if len(digests) == 1:
                    return {"edits": {k: v.replace("return 1", "return 2").replace("value(), 1", "value(), 2")
                                      for k, v in EDITS.items()}}
                self.assertEqual(data["failed_candidate"]["failures"][0]["check_id"], "A1")
            return result
        self.response = reply
        result = self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        self.assertEqual(result["edits"], EDITS)
        self.assertEqual(len(digests), 2)
        self.assertEqual(len(set(digests)), 1)
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "test_acceptance"],
                         ["failed", "passed", "passed"])
        self.assertEqual([s["status"] for s in steps if s["step"] == "sandbox"], ["passed", "passed"])
        self.assertEqual(sum(s["step"] == "test_plan" for s in steps), 1)
        self.assertEqual(sum(s["step"] == "review" for s in steps), 1)
        self.assertEqual(result["verification"][0]["independent_acceptance"][0]["suite_digest"], digests[0])

    def test_restart_recovers_failed_independent_case(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response
        attempts = []

        def reply(schema, data):
            result = respond(schema, data)
            if schema == "Candidate":
                attempts.append(data)
                if len(attempts) == 1:
                    return {"edits": {k: v.replace("return 1", "return 2").replace("value(), 1", "value(), 2")
                                      for k, v in EDITS.items()}}
            return result

        self.response = reply
        choose = router.choose

        def interrupt(settings, context, handoff, source, attempt):
            if attempt == 2:
                raise RuntimeError("interrupted")
            return choose(settings, context, handoff, source, attempt)

        with patch.object(router, "choose", side_effect=interrupt), self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        self.assertEqual(attempts[0]["independent_tests"], attempts[1]["independent_tests"])
        self.assertIn("return 2", attempts[1]["source"]["app.py"])
        feedback = attempts[1]["failed_candidate"]
        failure, = feedback["failures"]
        self.assertEqual((failure["check_id"], failure["case"], failure["issue"]), ("A1", "case_a1", "incorrect_result"))
        self.assertEqual(failure["difference"], {"path": [], "expected": {"value": 1}, "observed": {"value": 2}})
        step = next(s for s in self.trace()["steps"] if s["id"] == feedback["step_id"])
        self.assertEqual(step["details"]["results"], [failure])

    def test_changed_reviewed_fixture_cannot_be_restored(self):
        plan = self.plan()
        self.approve(plan["hash"])
        self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)
        self.db.execute("""UPDATE agent_events SET payload=jsonb_set(payload,
            '{turn,reply,cases,0,expected}', '2') WHERE payload->>'step'='test_plan' AND phase='finished'""")
        with self.assertRaisesRegex(PermissionError, "independent test evidence"):
            self.cli("build", "repo", self.job, plan["hash"], "--db", self.journal)

    def test_missing_or_unknown_saved_results_never_verify(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        original = self.db.execute("SELECT receipts::text AS saved FROM build_waves").fetchone()["saved"]
        for field in ("0,review", "0,independent_acceptance", "1,security", "1,independent_cases",
                      "1,metrics", "1,independent_acceptance,0,results,0", "1,passed"):
            with self.subTest(field=field):
                self.db.execute("UPDATE build_waves SET receipts=%s::jsonb #- %s::text[]", (original, field.split(",")))
                self.assertEqual(self.trace()["metrics"]["verified"], 0)
                with self.assertRaises(PermissionError):
                    self.cli("build", "repo", self.job, checksum, "--db", self.journal)

    def test_scanner_blocks_before_suite_or_publication(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        self.unsafe = True
        with patch.object(tools, "sandbox", self.scan), self.assertRaises(ValueError):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        self.assertEqual([(s["step"], s["status"]) for s in self.trace()["steps"][-2:]],
                         [("integrate", "failed"), ("security_scan", "blocked")])

    def test_metric_failure_holds_delivery(self):
        request = json.loads(self.request.read_text())
        request["metrics"][0]["target"] = 1
        self.request.write_text(json.dumps(request))
        checksum = self.plan()["hash"]
        self.approve(checksum)
        with self.assertRaisesRegex(ValueError, "metric threshold"):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        self.assertEqual(self.trace()["steps"][-1]["step"], "measure")
        self.assertEqual(self.trace()["steps"][-1]["status"], "failed")

    def test_independent_scenario_failure_blocks_delivery(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        original = self.response

        def response(schema, data):
            result = original(schema, data)
            if schema == "Scenarios":
                result["source"] = result["source"].replace("value(), 1", "value(), 2")
            return result

        self.response = response
        with self.assertRaisesRegex(ValueError, "Independent scenarios failed"):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        self.assertEqual(self.trace()["steps"][-1]["step"], "test_scenarios")
        self.assertEqual(self.trace()["metrics"]["verified"], 0)

    def test_invalid_scenarios_retry_once_and_stop(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        respond = self.response

        def invalid(schema, data):
            answer = respond(schema, data)
            return {**answer, "cases": {"T2": ["test_default"]}} if schema == "Scenarios" else answer

        self.response = invalid
        with self.assertRaisesRegex(ValueError, "failed twice"):
            self.build(checksum)
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "test_design"], ["failed", "failed"])
        self.assertNotIn("test_scenarios", [s["step"] for s in steps])
        self.assertEqual(self.repo.writes, [])

    def test_scanner_rejects_incomplete_or_out_of_scope_results(self):
        grants = {"grants": {"safe_anything": {"enabled": True, "kind": "tool", "version": 1,
                  "settings": {"image": "sha256:" + "a"*64}}}}
        clean = {"files_scanned": 1, "dependency_check": {"status": "skipped"}, "findings": []}
        for change in ({"files_scanned": 0}, {"incomplete": ["test.py"]}, {"dependency_check": None},
                       {"findings": [{"path": "outside.py", "severity": "high", "rule": "test", "line": 1}]},
                       {"findings": [{"path": "test.py", "severity": "unknown", "rule": "test", "line": 1}]}):
            with self.subTest(change=change), patch.object(tools, "sandbox", return_value={**clean, **change}):
                with self.assertRaises(ValueError):
                    tester.scan(grants, {"test.py": "pass"})

    def test_regression_failure_overrides_passing_developer_checks(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        original = self.response

        def reply(schema, data):
            answer = original(schema, data)
            if schema == "AcceptancePlan":
                # Keep the protected regression distinct from this synthetic acceptance case.
                answer["cases"][0]["expected"] = True
            if schema == "Candidate":
                return {**answer, "edits": {**EDITS, "app.py": "def value(): return True\n"}}
            return answer

        self.response = reply
        with self.assertRaisesRegex(ValueError, "regression or acceptance"):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        self.assertEqual(self.trace()["steps"][-1]["step"], "test_wave")
        self.assertEqual(self.trace()["steps"][-1]["status"], "failed")
        episode = self.db.execute("SELECT task_id,outcome FROM agent_memory WHERE agent='tester' "
                                  "AND action='test_wave'").fetchone()
        self.assertEqual(episode, {"task_id": "T1", "outcome": "blocked"})
        self.assertEqual(self.trace()["metrics"]["verified"], 0)

    def test_path_grant_change_after_approval_blocks_execution(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        self.db.execute("INSERT INTO planner_paths VALUES ('repo','test_saarang_independent.py')")
        with self.assertRaises(PermissionError):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        self.assertNotIn("Candidate", [schema for schema, _ in self.calls])


class ProtectedScenarioPath(WorkflowFixture):
    def setUp(self):
        from .workflow_fixture import SOURCE

        self.enterContext(patch.dict(SOURCE, {"test_saarang_independent.py": "pass\n"}))
        super().setUp()

    def test_scenario_filename_cannot_overwrite_an_approved_repository_file(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        with self.assertRaisesRegex(PermissionError, "collides"):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        self.assertEqual(self.trace()["steps"][-1]["step"], "test_design")


class RealScanner(unittest.TestCase):
    @unittest.skipUnless(os.getenv("SAARANG_TEST_SCANNER_IMAGE"), "Requires an offline Safe-anything image")
    def test_debug_setting_is_detected_then_cleared_in_real_scanner(self):
        grants = {"grants": {"safe_anything": {"enabled": True, "kind": "tool", "version": 1,
                  "settings": {"image": os.environ["SAARANG_TEST_SCANNER_IMAGE"], "fail_on": "medium"}}}}
        bad = tester.scan(grants, {"app.py": "app.run(debug=True)\n"})
        good = tester.scan(grants, {"app.py": "app.run(debug=False)\n"})
        self.assertEqual(bad["findings"], [{"rule": "code.debug-enabled", "severity": "medium",
                                          "path": "app.py", "line": 1}])
        self.assertFalse(bad["passed"])
        self.assertTrue(good["passed"])
        self.assertEqual(good["findings"], [])
        self.assertEqual(good["dependency_check"], "skipped_offline")


class UiAssetDriverTests(unittest.TestCase):
    def test_ui_asset_driver_validation_and_python_forbidden_text_rejection(self):
        handoff = {
            "checks": [{"id": "AC-1", "test_file": "tests/test_ui.py"}],
            "read_paths": ["saarang/ui/index.html", "saarang/ui/app.js", "tests/test_ui.py"],
            "write_paths": ["saarang/ui/app.js"],
        }
        plan = tester.AcceptancePlan(cases=[tester.AcceptanceCase(
            check_id="AC-1",
            name="matrix_headers_and_no_innerhtml",
            driver="ui_asset",
            inputs={"path": "saarang/ui/app.js", "checks": ["colSpan"], "forbid": ["innerHTML"], "syntax_check": True},
            expected={"present": {"colSpan": True}, "forbidden_absent": {"innerHTML": True}, "syntax_ok": True},
            defect="Missing colspan=2 matrix headers or unsafe innerHTML usage",
            wrong_output={"present": {"colSpan": False}, "forbidden_absent": {"innerHTML": True}, "syntax_ok": True},
        )])
        tester.validate_acceptance(plan, handoff, None)

        bad_forbid = tester.AcceptancePlan(cases=[tester.AcceptanceCase(
            check_id="AC-1",
            name="bad_forbidden_text",
            driver="ui_asset",
            inputs={"path": "saarang/ui/app.js", "checks": ["colSpan"]},
            expected={"present": {"colSpan": True}},
            forbidden_text=["SECRET"],
            defect="forbidden_text not allowed on ui_asset",
            wrong_output={"present": {"colSpan": False}},
        )])
        with self.assertRaisesRegex(ValueError, "forbidden_text"):
            tester.validate_acceptance(bad_forbid, handoff, None)

        self.assertTrue(tester.matches_fields({"comment": "Blocked by check C02"}, {"comment": "__nonempty_str__"}))
        self.assertFalse(tester.matches_fields({"comment": "   "}, {"comment": "__nonempty_str__"}))
        self.assertFalse(tester.matches_fields({"comment": 123}, {"comment": "__nonempty_str__"}))
