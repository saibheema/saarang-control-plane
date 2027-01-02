"""One synthetic story through the CLI, with real protected suites and Chromium downloads."""
import ast
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4
from unittest.mock import patch
from pydantic import TypeAdapter

from . import build, continuity, images, policy, tester, tools
from .workflow_fixture import DRAFT, REPO, WorkflowFixture, isolated_database

UI = "saarang/ui/app.js"
HTML = "saarang/ui/index.html"
TEST = "tests/test_portable.py"
PROTECTED = "tests/test_store.py"
READ_ONLY = [HTML, "planner/trace.py"] + [
    "saarang/" + name + ".py" for name in
    "audit runtime store store_common store_cloud store_linear store_publish story_release fixture cloud linear "
    "project publish intake_review providers __main__ configurables adlc_policy dashboard governance workspaces".split()
]
ANCHOR = '  const actions = group("row space");'
CASES = {**tester.EXPORT_CASES, **{f"A{i:02}": f"test_fixture_boundary_{i}" for i in (3, 4, 5, 6, 7, 9)}}


def document(job, revision, state, suffix, events):
    ticket = "story:PRIVATE_SYNTHETIC_" + suffix + str(revision)
    return {"job_id": job, "revision": revision, "run_id": hashlib.sha256(ticket.encode()).hexdigest(),
            "outcome": state, "events": [{"id": i, "stage": stage, "status": status, "created": 1700000000+i}
                                         for i, stage, status in events]}


def fixture_documents():
    # Fixed test-only bytes, served by a synthetic button on the original UI. No serializer.
    completed = document(41, 2, "complete", "FIRST", [
        (1, "intake", "accepted"), (3, "planner", "running"), (5, "approval", "waiting"),
        (6, "approval", "approved"), (7, "developer", "running"), (8, "approval", "waiting"),
        (9, "delivery", "complete")])
    completed.update(approvals=[6, 9], evidence={"candidate": "c"*64})
    held = document(77, 3, "held", "SECOND", [(2, "intake", "accepted"), (4, "approval", "held")])
    return {41: json.dumps(completed), 77: json.dumps(held)}


def fixture_control():
    files = json.dumps(fixture_documents())
    return ANCHOR + """
  const syntheticFiles = """ + files + """;
  actions.append(button("Export JSON", () => {
    const link = document.createElement("a");
    link.download = "fixture.json";
    link.href = URL.createObjectURL(new Blob([syntheticFiles[job.id]]));
    link.click();
    URL.revokeObjectURL(link.href);
  }));"""


def candidate_tests():
    methods = {
        "A01": 'self.assertEqual(self.records[0]["outcome"], "complete")',
        "A02": 'self.assertEqual(self.records[1]["outcome"], "held")',
        "A03": 'self.assertEqual([r["events"] for r in self.records], [7, 2, 7])',
        "A04": 'self.assertEqual([r["revision"] for r in self.records], [2, 3, 2])',
        "A05": 'self.assertNotEqual(self.records[0]["run_id"], self.records[1]["run_id"])',
        "A06": 'self.assertNotEqual(self.records[0]["digest"], self.records[1]["digest"])',
        "A07": 'self.assertEqual(self.records[0]["run_id"], self.records[2]["run_id"])',
        "A08": 'self.assertEqual(self.records[2]["id"], 41)',
        "A09": 'self.assertNotIn("PRIVATE_SYNTHETIC_", json.dumps(self.records))',
    }
    return """
import json, subprocess

class Downloads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = json.loads(subprocess.check_output(["node", "-e", """ + repr(tester.EXPORT_BROWSER) + """]))

    def test_distinct_unit(self):
        self.assertGreater(min(r["bytes"] for r in self.records), 0)
""" + "".join(f"\n    def {CASES[key]}(self):\n        {assertion}\n" for key, assertion in methods.items())


def legacy_export_sources():
    """Minimal historical bootstrap shape, independent of the shipped exporter."""
    ui = """function navigate(destination, id = null) {
  open(destination, id);
}
function card(job) {
  const node = button("", () => openJob(job.id), "card");
  return node;
}
function timeline(planner) {
  if (planner?.length) {
    for (const entry of [...planner].reverse()) {
      append(entry);
    }
  }
}
function detail() {
  const job = data.jobs.find(item => item.id === selected);
  const actions = group("row space");
  return actions;
}
"""
    tests = Path(TEST).read_text()
    portable = next(node for node in ast.parse(tests).body
                    if isinstance(node, ast.ClassDef) and node.name == "Portable")
    return {UI: ui, TEST: "".join(tests.splitlines(keepends=True)[:portable.end_lineno])}


class PortableDiscovery(unittest.TestCase):
    def test_serializer_and_unit_discovery_do_not_require_a_browser(self):
        handoff = {"write_paths": [TEST], "steps": [],
                   "checks": [{"id": check_id, "test_case": "test_" + check_id.lower()}
                              for check_id in ("A01", "A09")]}
        bodies = {key: "observed = 1\nself.assertEqual(observed, 1)" for key in ("A01", "A09", "unit")}
        namespace = {"unittest": unittest, "shutil": __import__("shutil"), "_export_ready": lambda: False}
        with patch("shutil.which", return_value="/usr/bin/node"):
            exec(build.export_methods(handoff, bodies), namespace)
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(namespace["Export"])
        result = unittest.TestResult()
        suite.run(result)
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(result.testsRun, 3)
        self.assertEqual(len(result.skipped), 1)
        self.assertIn("test_a01", result.skipped[0][0].id())


    def test_reuse_pins_both_files_and_only_appends_regressions(self):
        cases = {**CASES, "A09": "test_export_privacy_allowlist_unit"}
        handoff = {"checks": [{"id": key, "test_case": name, "test_file": TEST}
                              for key, name in cases.items()], "steps": [], "write_paths": [UI, TEST]}
        source = legacy_export_sources()
        bodies = dict.fromkeys([*cases, "unit"], "self.assertTrue(_export_downloads())")
        saved = {UI: source[UI] + "\n// BEGIN JOB EXPORT\n// END JOB EXPORT\n",
                 TEST: source[TEST] + tester.export_support() + build.export_methods(handoff, bodies)}
        with tempfile.TemporaryDirectory() as directory:
            for name, text in saved.items():
                file = Path(directory) / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text)
            digest = policy.digest(saved)
            self.assertEqual(build.load_export_candidate(handoff, source, directory, digest), saved)
            (Path(directory) / UI).write_text(saved[UI] + "\n")
            with self.assertRaisesRegex(PermissionError, "digest mismatch"):
                build.load_export_candidate(handoff, source, directory, digest)
        additions = {key: f"with self.subTest(name='{key}'):\n    self.assertTrue(_export_downloads())"
                     for key in ("A04", "A07", "A09")}
        proposal = build.extend_export_tests(handoff, source, saved, additions)
        result = build.apply_edits(handoff, source, proposal)
        self.assertEqual(result[UI], saved[UI])
        self.assertEqual(result[TEST].count("self.subTest("), 3)
        self.assertEqual(result[TEST].count("self.assertTrue(_export_downloads())"), 13)
        with self.assertRaises(PermissionError):
            build.extend_export_tests(handoff, source, saved, {"A04": additions["A04"]})
        with self.assertRaises(PermissionError):
            build.extend_export_tests(handoff, source, saved, dict(additions, A07="pass"))

    def test_model_schema_requires_all_assigned_methods_and_only_requested_repairs(self):
        for keys in ([*CASES, "unit"], ["A05", "A06"]):
            adapter = TypeAdapter(build.export_test_schema(keys))
            schema = adapter.json_schema()
            self.assertEqual(schema["title"], "ExportTests")
            bodies = schema["properties"]["bodies"]
            self.assertEqual(bodies["required"], keys)
            self.assertEqual(set(bodies["properties"]), set(keys))
            self.assertFalse(bodies["additionalProperties"])
            # Preserve the response for the host's targeted recovery if the model omits a key.
            partial = {"bodies": {keys[0]: "self.assertTrue(_export_downloads())"}}
            self.assertEqual(adapter.validate_python(partial).model_dump(), partial)

    def test_repair_replaces_only_the_rejected_phase_order_subtest(self):
        cases = {**CASES, "A09": "test_export_privacy_allowlist_unit"}
        handoff = {"checks": [{"id": key, "test_case": name, "test_file": TEST}
                              for key, name in cases.items()], "steps": [], "write_paths": [UI, TEST]}
        source = legacy_export_sources()
        bodies = dict.fromkeys([*cases, "unit"], "self.assertTrue(_export_downloads())")
        bodies["A04"] += "\nwith self.subTest(name='phase_order'):\n    self.assertEqual(positions, [1, 0])"
        saved = {UI: source[UI] + "\n// BEGIN JOB EXPORT\n// END JOB EXPORT\n",
                 TEST: source[TEST] + tester.export_support() + build.export_methods(handoff, bodies)}
        additions = {key: f"with self.subTest(name='{key}'):\n    self.assertTrue(_export_downloads())"
                     for key in ("A07", "A09")}
        additions["A04"] = "with self.subTest(name='phase_order'):\n    self.assertEqual(positions, [0, 1])"
        result = build.apply_edits(handoff, source, build.extend_export_tests(
            handoff, source, saved, additions, repair=True))
        self.assertEqual(result[TEST].count("name='phase_order'"), 1)
        self.assertNotIn("self.assertEqual(positions, [1, 0])", result[TEST])
        self.assertIn("self.assertEqual(positions, [0, 1])", result[TEST])
        self.assertEqual(result[TEST].count("self.assertTrue(_export_downloads())"), 12)
        self.assertEqual(result[UI], saved[UI])
        self.assertIn("recall", tester.planner_stages({"planner/trace.py": Path("planner/trace.py").read_text()}))

    def test_repair_preserves_ui_and_isolates_browser_methods(self):
        import ast
        cases = {**CASES, "A09": "test_export_privacy_allowlist_unit"}
        handoff = {"checks": [{"id": key, "test_case": name} for key, name in cases.items()],
                   "steps": [], "write_paths": [UI, TEST]}
        source = legacy_export_sources()
        bodies = dict.fromkeys([*cases, "unit"], "self.assertTrue(_export_serialize(snapshot, job))")
        bodies["A09"] += "\nheld_job = {}\nself.assertTrue(_export_rejections([held_job]))"
        saved = {UI: source[UI] + "\n// BEGIN JOB EXPORT\n// END JOB EXPORT\n",
                 TEST: source[TEST] + tester.export_support() + build.export_methods(handoff, bodies)}
        suffix = ("for name in ('unsafe_stage', 'unsafe_status'):\n"
                  "    with self.subTest(name=name):\n"
                  "        self.assertTrue(_export_serialize(snapshot, job))")
        result = build.apply_edits(handoff, source, build.repair_test_boundary(handoff, source, saved, suffix))
        self.assertEqual(result[UI], saved[UI])
        tree = ast.parse(result[TEST])
        exported = next(cls for cls in tree.body if isinstance(cls, ast.ClassDef) and cls.name == "Export")
        guarded = {m.name for m in exported.body if m.decorator_list}
        self.assertEqual(guarded, {cases[k] for k in ("A01", "A02", "A05", "A06", "A08")})
        self.assertNotIn("_export_rejections([held_job])", result[TEST])
        with self.assertRaises(PermissionError):
            build.repair_test_boundary(handoff, source, saved, suffix + "\n_export_rejections([])")
        already_repaired = {**saved, TEST: saved[TEST].replace("held_job = {}", "other_job = {}")}
        with self.assertRaisesRegex(PermissionError, "rejected browser suffix"):
            build.repair_test_boundary(handoff, source, already_repaired, suffix)


    def test_shipped_exporter_does_not_bootstrap_a_second_serializer(self):
        cases = {**CASES, "A09": "test_export_privacy_allowlist_unit"}
        handoff = {"checks": [{"id": key, "test_case": name, "test_file": TEST}
                              for key, name in cases.items()], "steps": [], "write_paths": [UI, TEST]}
        source = legacy_export_sources()
        source[UI] += "\n// BEGIN JOB EXPORT\n// END JOB EXPORT\n"
        self.assertIsNone(build.export_sections(handoff, source))
        with self.assertRaisesRegex(PermissionError, "pinned export candidate"):
            build.load_export_candidate(handoff, source, ".", "a" * 64)

    def test_python_only_discovery_preserves_baseline(self):
        handoff = {"checks": [{"id": key, "test_case": name} for key, name in CASES.items()],
                   "steps": [], "write_paths": [UI, TEST]}
        bodies = dict.fromkeys([*CASES, "unit"], "self.assertTrue(_export_downloads())")
        source = Path(TEST).read_text()
        generated = build.export_methods(handoff, bodies).replace("class Export(", "class SyntheticExport(", 1)
        runner = """
import json, sys, unittest
class Trace(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.ids = []
    def startTest(self, test):
        super().startTest(test)
        self.ids.append(test.id())
result = Trace()
unittest.defaultTestLoader.discover(sys.argv[1]).run(result)
print(json.dumps({"passed": result.wasSuccessful(), "run": result.ids,
                  "skipped": [test.id() for test, reason in result.skipped]}))
"""
        def discover(text):
            with tempfile.TemporaryDirectory() as directory:
                Path(directory, "test_portable.py").write_text(text)
                proc = subprocess.run([sys.executable, "-c", runner, directory],
                                      env=dict(os.environ, PATH=directory), text=True, capture_output=True, check=True)
                return json.loads(proc.stdout)

        baseline = discover(source)
        extended = discover(source + tester.export_support() + generated)
        synthetic = {"test_portable.SyntheticExport." + name
                     for name in [*CASES.values(), build.export_unit(handoff)]}
        self.assertTrue(baseline["passed"])
        self.assertTrue(extended["passed"])
        self.assertIn("test_portable.Portable.test_demo_cli_audit", baseline["run"])
        self.assertNotIn("test_portable.Portable.test_demo_cli_audit", extended["skipped"])
        self.assertCountEqual(extended["run"], [*baseline["run"], *synthetic])
        self.assertCountEqual(extended["skipped"], [*baseline["skipped"], *synthetic])


@unittest.skipUnless(os.getenv("SAARANG_TEST_DEVELOPER_IMAGE"), "Requires local Chromium sandbox")
class Execution(WorkflowFixture):
    test_profiles = {"dev_test": {"test_file": PROTECTED},
                     "qa_test": {"test_file": PROTECTED, "browser": "job_export"}}

    def setUp(self):
        super().setUp()
        self.request.write_text(json.dumps({"kind": "feature", "customer_facing": False}))
        self.job = self.store.file_story(str(uuid4()), REPO, "Verify fixture downloads",
                                         "Offer the two fixed synthetic documents on the jobs page.")
        self.source = {path: Path(path).read_text() for path in [UI, TEST, PROTECTED, *READ_ONLY]}
        # These tests exercise bootstrap/repair, not an edit of the shipped exporter.
        # Freeze the actual pre-export Job UI (b81dc92), not a second button on today's UI.
        self.source[UI] = Path(__file__).with_name("fixtures").joinpath("pre_export_job_ui.js").read_text()
        self.source[TEST] = legacy_export_sources()[TEST]
        self.enterContext(patch.object(images, "read_snapshot",
                                        side_effect=lambda repo, paths, settings, image, active:
                                        (settings["commit"], {k: self.source[k] for k in paths})))
        self.enterContext(patch.object(tools, "index", return_value={
            "nodes": [{"id": "app", "source_file": UI}], "edges": []}))
        self.db.execute("DELETE FROM planner_paths")
        for path in self.source:
            self.db.execute("INSERT INTO planner_paths VALUES ('repo',%s)", (path,))
        self.db.execute("DELETE FROM agent_grants WHERE capability='github_publish'")
        self.cli("register-tool", "repo_read", "--settings", json.dumps({"local": True, "commit": "a"*40}))
        self.responses = []
        self.feedback = []
        self.review_count = 0
        self.reject_first = True

    def configure(self, base):
        for tool, settings in {**self.test_profiles, "repo_read": {"local": True, "commit": base*40}}.items():
            self.cli("register-tool", tool, "--settings", json.dumps(settings))

    def response(self, schema, data):
        if schema in ("AcceptancePlan", "AcceptanceReview"):
            contract = data["export_contract"]
            self.assertEqual(contract, tester.export_contract())
            self.assertIn("test_plan_review", data["planner_stages"])
            self.assertIn("verification_history", contract["output_fields"])
            self.assertIn("planner_timelines", contract["snapshot_example"])
            self.assertEqual(contract["snapshot_example"]["jobs"][0]["evidence"]["before"]["checks"],
                             {"left": False, "right": True})
        if schema == "AcceptancePlan":
            # The synthetic UI serves fixed documents. Exercise the actual browser button before review.
            jobs = [{"id": 41, "revision": 2, "state": "complete", "attempt": 1, "task": "First job",
                     "ticket": "story:fixture", "executor": "repository", "story": True},
                    {"id": 77, "revision": 3, "state": "held", "attempt": 0, "task": "Second job",
                     "ticket": "story:fixture2", "executor": "repository", "story": True}]
            cases = []
            for check in data["handoff"]["checks"]:
                job = jobs[1] if check["id"] == "A02" else jobs[0]
                document = json.loads(fixture_documents()[job["id"]])
                events = [dict(event, kind="filed" if event["stage"] == "intake" else event["stage"],
                               job=job["id"], revision=job["revision"], run_id=document["run_id"])
                          for event in document["events"]]
                snapshot = dict(mode="off", runner=True, desktop=True, generation=1, sample="Fixture",
                                repository=REPO, pending_creations=[], linear_retries={}, jobs=[job], events=events)
                field = {"A01": "outcome", "A02": "outcome", "A03": "events", "A04": "revision",
                         "A05": "run_id", "A06": "evidence", "A07": "run_id", "A08": "job_id",
                         "A09": "approvals"}[check["id"]]
                cases.append({"check_id": check["id"], "name": "fixture_" + check["id"].lower(),
                              "driver": "download", "inputs": snapshot,
                              "defect": "Always download the other job's document.",
                              "wrong_output": json.loads(fixture_documents()[41 if job["id"] == 77 else 77]),
                              "expected": {field: document[field]}})
            return {"cases": cases}
        if schema == "NativeDraft":
            draft = copy.deepcopy(DRAFT)
            draft.update(goal="Verify fixture downloads", problem="The two fixture files are unavailable.",
                         solution="Offer two fixed documents from the jobs page.",
                         test_boundary="Check each downloaded document separately.")
            draft["requirements"][0]["statement"] = "Offer the two fixed synthetic documents on the jobs page."
            draft["decisions"][0]["choice"] = "Use separate documents for the two synthetic records."
            draft["scenarios"][0].update(checks=sorted(CASES), flow="Select each of the two synthetic records.",
                                         failure="The documents are missing or mixed up.",
                                         expected="The two records produce their own files.")
            draft["tasks"][0].update(files=[UI, TEST], read_files=READ_ONLY, checks=sorted(CASES),
                                     action="Offer both fixed synthetic documents.",
                                     steps=["Connect the fixture to the jobs page.", "Verify each document in Chromium."],
                                     deliverable="Two separately verified fixture files.")
            draft["acceptance"] = [dict(draft["acceptance"][0], id=k, test_file=TEST, test_case=CASES[k],
                                        given="Two distinct synthetic records", when="Download the selected document",
                                        expect="Verify the corresponding fixture boundary " + k)
                                   for k in sorted(CASES)]
            return draft
        if schema == "Candidate":
            self.assertIn("required", data["browser_contract"])
            self.feedback.append(data["failed_candidate"])
            mode = self.responses.pop(0)
            if mode == "invalid":
                return {}
            control = fixture_control()
            tests = candidate_tests()
            if mode in ("fake", "missing"):
                tests = tests.replace("await check(session,jobs[0],true)", "await check(session,jobs[0],false)")
            if mode == "missing":
                tests = tests.replace('self.assertEqual(self.records[2]["id"], 41)',
                                      'self.assertEqual(self.records[2]["id"], 77)')
            if mode == "review":
                control += "\n  // Provisional fixture"
            if mode == "source":
                tests = tests.replace('self.assertEqual(self.records[0]["outcome"], "complete")',
                                      'self.assertIn("Export JSON", Path("saarang/ui/app.js").read_text())')
                tests = "from pathlib import Path\n" + tests
            ui = self.source[UI].replace(ANCHOR, control)
            if mode not in ("missing", "fake"):
                # Simulate an existing compatibility shim on the fixture alone.
                ui = ui.replace("planner[0].run_id.slice", "(planner[0].run_id || '').slice")
            return {"edits": {UI: ui,
                              TEST: self.source[TEST] + tests}}
        if schema == "Verdict":
            self.review_count += 1
            self.assertEqual(len(data["receipt"]["browser"]["downloads"]), 3)
            if self.reject_first and self.review_count == 1:
                lines = data["edits"][UI].splitlines()
                line, = [i for i, text in enumerate(lines, 1) if text.strip() == "// Provisional fixture"]
                return {"findings": [{"path": UI, "line": line, "defect": "Remove the provisional marker.",
                                      "issue": "regression", "check_id": "A01"}]}
            return {"findings": []}
        if schema == "Scenarios":
            self.assertIn("saarang_browser.py", data["interfaces"])
            return {"source": """import unittest
from saarang_browser import downloads

class Independent(unittest.TestCase):
    def test_controls(self):
        self.assertEqual([item["events"] for item in downloads], [7, 2, 7])
        self.assertNotEqual(downloads[0]["digest"], downloads[1]["digest"])
""", "cases": {"T1": ["test_controls"]}}
        return super().response(schema, data)

    def local_build(self, spec):
        return self.cli("build", "repo", self.job, spec["hash"], "--db", self.journal)

    def test_frozen_order_and_history_controls_route_only_failed_cases(self):
        """Drive synthetic records through both the serializer and independent browser gates."""
        names = {"A04": "test_export_revision_and_attempt_isolation",
                 "A07": "test_export_planner_identity_subtests"}
        respond = self.response
        self.reject_first = False
        self.responses = ["corrected"]
        attempts = []
        # This fixture returns only the two collections under test. The UI still serves fixed downloads.
        stub = """
// BEGIN JOB EXPORT
function serializeJobExport(input) {
  const stale = true;
  if (input.planner_timelines) {
    const entries = input.planner_timelines[41].slice().reverse();
    const timeline = entries.filter(row => !stale || row.stage !== "test_plan_review");
    return {planner: {run_id: entries[0].run_id, timeline}};
  }
  const verification_history = input.events.slice(1).map(({detail}, i) => ({
    ...detail, position: (stale && i >= 4 ? 1 : 0) ^ (Math.floor(i / 2) % 2)
  }));
  return {verification_history, evidence: {before: {checks: [false,true]}, after: {checks: [true,false]}}};
}
// END JOB EXPORT
"""

        def reply(schema, data):
            if schema == "Candidate":
                attempts.append(data)
                if len(attempts) == 2:
                    feedback = data["failed_candidate"]
                    self.assertEqual([item["check_id"] for item in feedback["failures"]], ["A04", "A07"])
                    self.assertEqual(feedback["failures"][0]["difference"]["path"], ["verification_history", 4, "position"])
                    self.assertEqual(feedback["failures"][1]["difference"]["path"], ["planner", "timeline"])
                    self.assertEqual(len(feedback["passed_cases"]), 9)
                    self.assertEqual(attempts[0]["independent_tests"], data["independent_tests"])
                    self.assertIn(stub, data["source"][UI])
                    return {"edits": {UI: data["source"][UI].replace("const stale = true;", "const stale = false;")}}
            answer = respond(schema, data)
            if schema == "NativeDraft":
                for check in answer["acceptance"]:
                    if check["id"] in names:
                        check["test_case"] = names[check["id"]]
            if schema == "Candidate":
                answer["edits"][UI] += stub
                for key, name in names.items():
                    answer["edits"][TEST] = answer["edits"][TEST].replace(CASES[key], name)
            return answer

        self.response = reply
        plan = self.plan()
        self.approve(plan["hash"])
        result = self.local_build(plan)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(result["edits"][TEST], attempts[1]["source"][TEST])
        self.assertEqual(self.review_count, 1)
        receipt = result["verification"][0]
        self.assertEqual(receipt["acceptance_ids"], sorted(CASES))
        self.assertEqual(len(receipt["browser"]["downloads"]), 3)
        self.assertEqual(len(receipt["independent_acceptance"][0]["results"]), 11)
        self.assertEqual(self.local_build(plan), result)

    def test_export_contract_reaches_intake_before_source_read(self):
        graph = {"nodes": [{"id": "app", "source_file": UI}],
                 "edges": [{"source": "app", "target": "external", "relation": "calls",
                            "confidence": "EXTRACTED"} for _ in range(101)]}
        self.enterContext(patch.object(tools, "index", return_value=graph))
        for name in ("export_contract", "browser_checks"):
            path = self.request.parent / (name + ".yaml")
            path.write_text(f"name: {name}\ninstructions: Keep both named downloads.\n")
            self.cli("register-skill", name, "--file", path)
            self.db.execute("INSERT INTO agent_grants VALUES ('repo','planner',%s,true)", (name,))
            self.db.execute("INSERT INTO planner_skills VALUES ('repo','planner','feature',%s)", (name,))
        original = self.response

        def inspect(schema, data):
            if schema == "NativeDraft":
                draft = original(schema, data)
                gates = data["execution_gates"]
                self.assertEqual(gates["developer_sandbox"], PROTECTED)
                self.assertEqual(gates["qa_regression"], PROTECTED)
                self.assertIn("exact-hash approval", gates["approval"])
                draft["decisions"][0]["source"] = "execution_gates"
                unit = data["developer_unit"]
                self.assertIn("attempt zero", unit["boundary"])
                self.assertIn(unit["decision_source"], data["inputs"])
                draft["tasks"][0]["steps"].append("Add " + unit["name"] + " for the new job.")
                return draft
            if schema in ("Review", "Triage"):
                contract = data["registered_contract"]
                self.assertEqual(contract["contract"], "Keep both named downloads.")
                self.assertEqual(contract["developer"]["protected_test"], PROTECTED)
                self.assertEqual(contract["tester"]["browser"], "job_export")
                self.assertEqual(contract["approved_paths"], sorted(self.source))
                if "draft" in data:
                    self.assertEqual(data["execution_gates"]["qa_regression"], PROTECTED)
                if "draft" in data or schema == "Triage":
                    self.assertEqual(data["graph"]["edges"], [[0, "external", "calls", "EXTRACTED"]] * 101)
                    self.assertIn("def for_jobs(", data["approved_sources"]["planner/trace.py"])
                    self.assertIn('job["ticket"]', data["approved_sources"]["planner/trace.py"])
                    self.assertIn("def approval(", data["approved_sources"]["saarang/store_common.py"])
                else:
                    self.assertNotIn("approved_sources", data)
            return original(schema, data)

        self.response = inspect
        plan = self.plan()
        self.assertEqual(plan["spec"]["execution_gates"]["developer_sandbox"], PROTECTED)
        self.assertEqual(plan["spec"]["decisions"][0]["source"], "execution_gates")
        self.assertIn("test_export_filed_attempt_zero_unit", " ".join(plan["spec"]["tasks"][0]["steps"]))
        self.assertEqual(graph["edges"][0]["source"], "app")

    def test_recalled_export_keeps_browser_rejections_out_of_privacy_unit(self):
        path = self.request.parent / "export_contract.yaml"
        path.write_text("name: export_contract\ninstructions: Keep browser and serializer coverage.\n")
        self.cli("register-skill", "export_contract", "--file", path)
        self.db.execute("INSERT INTO agent_grants VALUES ('repo','planner','export_contract',true)")
        self.db.execute("INSERT INTO planner_skills VALUES ('repo','planner','feature','export_contract')")
        previous = self.plan()
        previous_run = self.trace()["run_id"]
        self.approve(previous["hash"])
        schema = self.db.execute("SELECT current_schema() AS name").fetchone()["name"]
        self.cli("register-tool", "memory_read", "--settings", json.dumps({"limit": 1}))
        original = tools.Model.plan
        def inspect(model, skill, data):
            self.assertIn("A09 independently calls the serializer", skill)
            self.assertIn("A05 alone covers both corresponding browser alerts", skill)
            self.assertNotIn("browser subtests in A09", skill)
            return original(model, skill, data)
        with patch.object(tools.Model, "plan", inspect):
            result = self.plan("--recall-plan", schema, previous_run, previous["hash"])
        self.assertEqual(result["spec"]["recalled_plan"]["run_id"], previous_run)

    def test_browser_failure_is_corrected_within_the_same_budget(self):
        self.reject_first = False
        plan = self.plan()
        self.approve(plan["hash"])
        self.responses = ["missing", "corrected"]
        result = self.local_build(plan)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.feedback[1]["diagnostic"]["browser_probe"], "missing_planner_navigation")
        self.assertEqual(self.feedback[1]["diagnostic"]["diagnostic"]["failures"][0]["index"], 7)
        self.assertEqual(self.review_count, 1)
        self.assertEqual(self.local_build(plan), result)
        self.assertEqual(self.review_count, 1)
        self.db.execute("UPDATE build_waves SET receipts=receipts #- '{1,browser,harness}'")
        with self.assertRaisesRegex(PermissionError, "browser evidence"):
            self.local_build(plan)
        self.db.execute("UPDATE build_waves SET receipts=receipts #- '{1,browser}'")
        with self.assertRaisesRegex(PermissionError, "browser evidence"):
            self.local_build(plan)

    def test_composed_driver_runs_real_downloads_and_rejections(self):
        """Use fixed bytes as a control and exercise both developer calls through the CLI."""
        self.exercise_composer(False)

    def test_a06_replay_uses_same_candidate_and_all_checks(self):
        """Inject one transient failure, then run the actual sandbox with the same inputs."""
        from . import developer
        original = developer.sandbox
        calls = []
        def sandbox(image, data, runner):
            if data.get("incremental") and len(data["checks"]) == 10:
                calls.append((image, policy.digest(data), runner))
                if len(calls) == 2:
                    failure = {"exit_code": 1, "failures": [{"kind": "subprocess", "index": 5,
                               "browser_stage": "page_load", "browser_case": 13, "browser_error": "aborted"}]}
                    return subprocess.CompletedProcess([], 1, "SAARANG_FAILURE " + json.dumps(failure), "")
            return original(image, data, runner)
        with patch.object(developer, "sandbox", side_effect=sandbox):
            self.exercise_composer(False, issue_retries=2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1], calls[2])
        stage = next(s for s in self.trace()["steps"] if s["step"] == "check_methods" and s["status"] == "passed")
        self.assertEqual(stage["details"]["browser_replay"]["candidate"], stage["details"]["candidate"])
        self.assertEqual(len(stage["details"]["acceptance_ids"]), 9)

    def test_method_feedback_survives_attempt_boundary(self):
        self.exercise_composer(True)

    def test_control_error_and_missing_store_reach_sol_together(self):
        self.exercise_composer(False, issue_retries=2, multiple_errors=True)

    def test_partial_response_is_completed_without_rewriting_ui_or_retained_methods(self):
        self.exercise_composer(False, issue_retries=2, partial=True)

    def test_missing_methods_stop_after_two_corrections(self):
        self.exercise_composer(False, issue_retries=2, partial=True, repeat_missing=True)

    def exercise_composer(self, retry, issue_retries=0, multiple_errors=False, partial=False, repeat_missing=False):
        original = self.response
        test_calls = 0
        omitted = ["A03", "A04", "A05", "A06", "A07", "A09"]
        missing_bodies = {}
        failed_body = """job = dict(id=41, revision=2, task="Control", state="held", attempt=0, ticket="story:fixture",
           executor="repository", story=True, approval="synthetic")
snapshot = dict(jobs=[job], events=[], mode="off", runner=True, desktop=True, generation=1,
                sample="Sample", repository="owner/project", pending_creations=[], linear_retries={})
self.assertEqual(len(_export_rejections([snapshot, {}])), 2)"""
        def response(schema, data):
            nonlocal test_calls
            if schema == "NativeDraft":
                draft = original(schema, data)
                draft["acceptance"][-1]["test_case"] = "test_export_privacy_allowlist_unit"
                draft["tasks"][0]["steps"].append("Add the test_export_filed_attempt_zero_unit developer unit test.")
                return draft
            if schema in ("ExportUI", "ExportTests"):
                self.assertEqual(data["export_contract"], tester.export_contract())
                self.assertIn("test_plan_review", data["planner_stages"])
                feed = data["task_feed"]
                self.assertEqual(feed["task_id"], "T1")
                self.assertIn("handoff_step_id", feed)
                if schema == "ExportTests":
                    self.assertIn(("check_ui", "passed"), [(e["action"], e["outcome"]) for e in feed["episodes"]])
                    if "repair_keys" in data:
                        self.assertIn(("check_methods", "failed"),
                                      [(e["action"], e["outcome"]) for e in feed["episodes"]])
                self.assertEqual(data["steps"], ["Connect the fixture to the jobs page.",
                                                  "Verify each document in Chromium.",
                                                  "Add the test_export_filed_attempt_zero_unit developer unit test."])
                self.assertEqual([node["id"] for node in data["evidence"]], ["app"])
                for name in ("snapshot", "history", "record_check", "build", "verify"):
                    self.assertTrue(data["producers"][name].startswith(f"def {name}("))
                self.assertIn('"base": sha', data["producers"]["build"])
            if schema == "ExportUI":
                self.assertNotIn("saarang/server.py", data)
                action = fixture_control().splitlines()[1:]
                action.insert(2, '    if (!data.events.length || !job.id || data.events.some(e => e.kind === "verification check"))'
                                 ' return window.alert("Invalid input");')
                functions = ["function serializeJobExport(snapshot, jobId) {",
                             "  if (jobId !== 41) throw new Error('unknown');",
                             "  if (!snapshot.events.length) throw new Error('missing');",
                             "  return " + fixture_documents()[41] + ";", "}"]
                if "observation" not in data and not partial:
                    functions.append(")")
                elif not partial and test_calls == 0:
                    self.assertEqual(data["observation"]["stage"], "javascript_syntax")
                elif not partial:
                    self.assertEqual(data["observation"]["failures"][0]["browser_case"], 1)
                return {"functions": functions,
                        "navigation": 'function navigate(destination, id = destination === "Job" ? undefined : null) {',
                        "timeline": data["sections"]["timeline"].replace(
                            "planner[0].run_id.slice", "(planner[0].run_id || '').slice").splitlines(),
                        "action": action}
            if schema == "ExportTests":
                test_calls += 1
                self.assertEqual(len(data["downloads"]), 3)
                self.assertIn("def _export_serialize", data["helpers"])
                self.assertEqual(data["completed_fields"], {"planned_commit": True, "input_base": False,
                                                            "output_base": False, "output_candidate": True})
                self.assertIn("function serializeJobExport", data["current_ui"]["functions"][0])
                self.assertNotIn("implementation", data)
                self.assertNotIn("_EXPORT_BROWSER = ", data["helpers"])
                self.assertEqual(data["unit_name"], "test_export_filed_attempt_zero_unit")
                self.assertEqual(data["requested_methods"], data.get("repair_keys", [*sorted(CASES), "unit"]))
                if "repair_keys" in data:
                    if partial:
                        self.assertEqual(data["repair_keys"], omitted)
                        self.assertEqual(data["observation"]["missing_methods"], omitted)
                        self.assertEqual(set(data["previous_tests"]), {"A01", "A02", "A08", "unit"})
                        self.assertEqual(data["previous_tests"]["A01"], "self.assertEqual(_export_downloads()[0]['job_id'], 41)")
                        if repeat_missing:
                            return {"bodies": {"A01": "self.assertEqual(0, 1)"}}
                        return {"bodies": missing_bodies}
                    if multiple_errors:
                        self.assertEqual(data["repair_keys"], ["A05", "unit"])
                        control, unit = data["observation"]["failures"]
                        self.assertEqual((control["browser_stage"], control["browser_error"]),
                                         ("control_navigation", "type_error"))
                        self.assertEqual(unit["exception_type"], "AttributeError")
                        return {"bodies": {
                            "A05": data["previous_tests"]["A05"].replace("revision=1)", "revision=1, kind='filed')"),
                            "unit": "self.assertEqual(_export_serialize({'events':[{}]}, {'id':41})['job_id'], 41)"}}
                    if retry:
                        self.assertEqual(data["repair_keys"], ["A05"])
                        failure = data["observation"]["failures"][0]
                        self.assertEqual((failure["browser_case"], failure["browser_error"]), (1, "type_error"))
                        self.assertEqual(data["previous_tests"]["A05"], failed_body)
                        if test_calls == 2:
                            return {"bodies": {"A05": failed_body}}
                        return {"bodies": {"A05": failed_body.replace("[snapshot, {}]", "[snapshot, snapshot]")}}
                    self.assertEqual(data["repair_keys"], ["A01"])
                    self.assertEqual(data["observation"]["failures"][0]["assertion_kind"], "equal")
                    return {"bodies": {"A01": "self.assertEqual(_export_downloads()[0]['job_id'], 41)"}}
                bodies = {key: "self.assertEqual(_export_downloads()[0]['job_id'], 41)" for key in CASES}
                bodies["A01"] = "self.assertEqual(_export_downloads()[0]['job_id'], 77)"
                bodies["unit"] = "self.assertEqual(_export_serialize({'events':[{}]}, {'id':41})['job_id'], 41)"
                bodies["A09"] = "self.assertNotIn('PRIVATE_SYNTHETIC_', json.dumps(_export_downloads()))"
                bodies["A05"] = """
job = dict(id=41, revision=2, task="Control", state="held", attempt=0, ticket="story:fixture",
           executor="repository", story=True, approval="synthetic")
snapshot = dict(jobs=[job], events=[], mode="off", runner=True, desktop=True, generation=1,
                sample="Sample", repository="owner/project", pending_creations=[], linear_retries={})
inputs = [dict(snapshot, jobs=[dict(job, task=f"Case {i}")]) for i in range(49)]
self.assertEqual(_export_rejections(inputs), [{"alerts": ["Invalid input"], "downloads": 0}] * len(inputs))
snapshot["events"] = [dict(id=1, job=41, revision=2, kind="filed", stage="intake",
                           status="accepted", created=1700000001, attempt=0, run_id="a"*64)]
self.assertEqual(_export_control(snapshot)["job_id"], 41)
"""
                if partial:
                    bodies["A01"] = "self.assertEqual(_export_downloads()[0]['job_id'], 41)"
                    missing_bodies.update({key: bodies.pop(key) for key in omitted})
                if retry:
                    bodies["A01"] = "self.assertEqual(_export_downloads()[0]['job_id'], 41)"
                    bodies["A05"] = failed_body
                if multiple_errors:
                    bodies["A01"] = "self.assertEqual(_export_downloads()[0]['job_id'], 41)"
                    bodies["A05"] = bodies["A05"].replace(
                        'self.assertEqual(_export_control', 'snapshot["events"].append(dict(job=41, revision=1))\n'
                        'self.assertEqual(_export_control')
                    bodies["unit"] = "self.assertIsNotNone(self.store)"
                return {"bodies": bodies}
            return original(schema, data)
        self.response = response
        self.reject_first = False
        model = "gpt-6.1-terra" if partial else "gpt-6.2-sol" if issue_retries else "gpt-6.3-astra"
        settings = {"advanced": model}
        if issue_retries:
            settings["issue_retries"] = issue_retries
        self.cli("register-tool", "dev_router", "--settings", json.dumps(settings))
        plan = self.plan()
        self.approve(plan["hash"])
        if repeat_missing:
            with self.assertRaisesRegex(RuntimeError, "Same issue remains after the approved corrections"):
                self.local_build(plan)
            steps = self.trace()["steps"]
            self.assertEqual([s["reason"] for s in steps if s["step"] == "check_methods"],
                             ["method_coverage", "method_coverage", "issue_limit"])
            self.assertEqual(test_calls, 3)
            self.assertFalse(any(s["step"] in ("sandbox", "review", "test_wave") for s in steps))
            return
        result = self.local_build(plan)
        self.assertEqual(result["status"], "verified")
        if partial:
            steps = self.trace()["steps"]
            self.assertEqual(sum(s["step"] == "compose_ui" for s in steps), 1)
            self.assertEqual(test_calls, 2)
            checks = [s for s in steps if s["step"] == "check_methods"]
            self.assertEqual(checks[0]["details"]["missing_methods"], omitted)
            self.assertEqual(checks[1]["details"]["acceptance_ids"], sorted(CASES))
            self.assertEqual(result["verification"][0]["acceptance_ids"], sorted(CASES))
            self.assertEqual(result["verification"][0]["unit_count"], 1)
            self.assertEqual(len(result["verification"][0]["browser"]["downloads"]), 3)
            self.assertEqual(self.review_count, 1)
            return
        if retry:
            steps = self.trace()["steps"]
            self.assertEqual([s["status"] for s in steps if s["step"] == "implement"], ["failed", "passed"])
            self.assertEqual([s["status"] for s in steps if s["step"] == "check_methods"],
                             ["failed", "failed", "passed"])
            for step in steps:
                if step["step"] == "check_methods" and step["status"] == "failed":
                    path = Path(os.environ["SAARANG_ARTIFACT_DIR"]) / "diagnostics" / step["details"]["diagnostic_file"]
                    saved = json.loads(path.read_text())
                    self.assertEqual(policy.digest(saved["edits"]), step["details"]["candidate"])
                    self.assertEqual(saved["failure"], step["details"]["failure"])
                    self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertEqual(test_calls, 3)
            return
        self.assertEqual([s["step"] for s in self.trace()["steps"] if s["step"] in
                          ("implement", "compose_ui", "check_ui", "compose_tests", "check_methods",
                           "sandbox", "browser_gate", "review", "test_browser")],
                         ["implement", "compose_ui", "check_ui", "compose_ui", "check_ui",
                          "compose_tests", "check_methods", "compose_tests", "check_methods",
                          "sandbox", "browser_gate", "review", "test_browser"])
        self.assertEqual([model for schema, model in self.calls if schema in ("ExportUI", "ExportTests")],
                         [model] * 4)
        steps = self.trace()["steps"]
        digest = policy.digest(plan["spec"]["execution"]["waves"][0]["handoffs"][0])
        failed = next(s for s in steps if s["step"] == "check_methods" and s["status"] == "failed")
        diagnostic = Path(os.environ["SAARANG_ARTIFACT_DIR"]) / "diagnostics" / failed["details"]["diagnostic_file"]
        self.assertEqual(policy.digest(json.loads(diagnostic.read_text())["edits"]), failed["details"]["candidate"])
        corrections = [s for s in steps if s["step"] == "compose_tests" and s["details"]["correction"]]
        self.assertEqual(corrections[0]["details"]["repair_keys"], ["A05", "unit"] if multiple_errors else ["A01"])
        self.assertTrue(all(s["details"]["handoff_digest"] == digest for s in steps if s["step"] in
                            ("handoff", "route_model", "implement", "compose_ui", "compose_tests")))
        self.assertEqual([len(s["details"]["test_timings"]) for s in steps if s["step"] == "check_methods"],
                         [10 if issue_retries else 1, 10])
        self.assertTrue(result["edits"][TEST].startswith(self.source[TEST]))
        self.assertIn("def test_export_filed_attempt_zero_unit(self):", result["edits"][TEST])
        metrics = self.trace()["metrics"]
        self.assertEqual(metrics["calls"], len(self.calls))
        self.assertEqual(metrics["input_tokens"], len(self.calls)*10)
        self.assertEqual(metrics["output_tokens"], len(self.calls)*20)
        self.assertEqual(self.repo.writes, [])

    def test_restart_restores_timeout_feedback_for_the_correct_check(self):
        from . import developer, trace
        import subprocess
        plan = self.plan()
        self.approve(plan["hash"])
        self.responses = ["corrected"]
        error = subprocess.TimeoutExpired(["fixture"], 60, output=b"PRIVATE\nSAARANG_TIMING 2 19\nSAARANG_RUNNING 5\n")
        with patch.object(developer, "_verify_candidate", side_effect=error), \
                patch.object(developer, "resume_feedback", side_effect=RuntimeError("interrupted")), \
                self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.local_build(plan)
        handoff = plan["spec"]["execution"]["waves"][0]["handoffs"][0]
        history = self.trace()
        failed = next(s for s in history["steps"] if s["step"] == "sandbox")["details"]
        self.assertEqual(failed["test_timings"], [{"index": 2, "check_id": "A03", "elapsed_ms": 19}])
        self.assertEqual(failed["failed_check_ids"], ["A06"])
        recovered = developer.resume_feedback(trace.Trace(self.db, history["run_id"]), "T1", 1, handoff)
        self.assertEqual(recovered["diagnostic"]["check_id"], "A06")
        self.assertEqual(recovered["diagnostic"]["kind"], "timeout")
        self.assertNotIn("PRIVATE", str(recovered))
        self.assertIsNone(developer.resume_feedback(trace.Trace(self.db, history["run_id"]), "T2", 1, handoff))

    def test_named_methods_cannot_substitute_for_downloads(self):
        self.reject_first = False
        plan = self.plan()
        self.approve(plan["hash"])
        self.responses = ["fake", "source", "invalid"]
        with self.assertRaisesRegex(ValueError, "exhausted"):
            self.local_build(plan)
        steps = self.trace()["steps"]
        self.assertEqual([s["status"] for s in steps if s["step"] == "browser_gate"], ["failed", "passed"])
        self.assertEqual(self.feedback[1]["diagnostic"]["browser_gate"], "missing_planner_navigation")
        self.assertEqual(self.feedback[2]["diagnostic"]["source_only_checks"], ["A01"])
        self.assertFalse(any(s["step"] in ("review_static", "review", "integrate", "test_wave") for s in steps))
        self.assertFalse(self.db.execute("SELECT 1 FROM build_checkpoints").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM build_waves").fetchone())
        self.assertEqual(self.repo.writes, [])

    def test_restore_requires_pre_review_downloads(self):
        plan = self.plan()
        self.approve(plan["hash"])
        self.responses = ["corrected"]
        with patch("planner.reviewer.review", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.local_build(plan)
        row = self.db.execute("SELECT payload FROM build_checkpoints").fetchone()["payload"]
        del row["receipt"]["browser"]
        from psycopg.types.json import Jsonb
        self.db.execute("UPDATE build_checkpoints SET payload=%s,digest=%s", (Jsonb(row), policy.digest(row)))
        with self.assertRaisesRegex(PermissionError, "pre-review browser evidence"):
            self.local_build(plan)
        self.assertEqual(self.review_count, 0)

    def test_repaired_flow(self):
        old = self.plan()
        old_run = self.trace()["run_id"]
        old_schema = self.db.execute("SELECT current_schema() AS name").fetchone()["name"]
        self.approve(old["hash"])
        self.responses = ["invalid", "invalid", "missing"]
        with self.assertRaises(ValueError):
            self.local_build(old)
        self.assertEqual(self.responses, [])
        rejected = self.trace()["steps"]
        self.assertEqual(rejected[-1]["status"], "failed")
        self.assertEqual([i["details"]["failed_check_ids"] for i in rejected if i["step"] == "sandbox"], [["A08"]])
        self.assertEqual([i["reason"] for i in rejected if i["step"] == "browser_probe"], ["browser_missing_planner_navigation"])
        self.db = isolated_database(self, self.journal.parent / "second")
        self.cli("init", REPO, "org", "division", "project", "repo", *self.source, "--research")
        self.cli("enable-agents", "org")
        self.cli("register-image", "repo", old["spec"]["execution"]["developer_image"]["image"])
        self.cli("register-tool", "safe_anything", "--settings", json.dumps({
            "image": os.environ["SAARANG_TEST_SCANNER_IMAGE"], "fail_on": "high"}))
        self.configure("b")
        self.db.execute("""INSERT INTO agent_grants VALUES
                        ('repo','developer','dev_test',true),('repo','tester','qa_test',true)""")
        fresh = self.plan()
        self.assertEqual(fresh["spec"]["acceptance"], old["spec"]["acceptance"])
        self.assertEqual(len(fresh["spec"]["acceptance"]), 9)
        proof = self.journal.parent / "proof.json"
        proof.write_text("{}")
        # Only the Git repair proof is simulated. Both approval ledgers are actual PostgreSQL rows.
        with patch.object(continuity, "proof_for", return_value={"planner/build.py"}):
            approval = self.cli("approve", "repo", self.job, self.request, fresh["hash"], "owner",
                                "--db", self.journal, "--continuation", old_schema, old_run, old["hash"],
                                "--repair-proof", proof)
        self.assertEqual(approval["continuity"], self.db.execute(
            "SELECT digest FROM approval_continuity").fetchone()["digest"])
        self.responses = ["invalid", "review", "corrected"]
        result = self.local_build(fresh)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.responses, [])
        self.assertEqual(self.repo.writes, [])
        self.assertEqual(set(result["edits"]), {UI, TEST})
        self.assertEqual(result["candidate"], policy.digest(result["edits"]))
        self.assertEqual(result["edits"][UI].replace(fixture_control(), ANCHOR).replace(
            "(planner[0].run_id || '').slice", "planner[0].run_id.slice"), self.source[UI])
        self.assertTrue(result["edits"][TEST].startswith(self.source[TEST]))
        receipt = result["verification"][0]["browser"]
        self.assertEqual([i["id"] for i in receipt["downloads"]], [41, 77, 41])
        for item in receipt["downloads"]:
            expected = fixture_documents()[item["id"]].encode()
            self.assertEqual(item["bytes"], len(expected))
            self.assertEqual(item["digest"], hashlib.sha256(expected).hexdigest())
            parsed = json.loads(expected)
            self.assertEqual((item["run_id"], item["revision"], item["outcome"], item["events"]),
                             (parsed["run_id"], parsed["revision"], parsed["outcome"], len(parsed["events"])))
        self.assertEqual(result["verification"][0]["test"], PROTECTED)
        self.assertEqual(result["verification"][0]["acceptance_ids"], sorted(CASES))
        self.assertEqual(receipt["candidate"], policy.digest({**self.source, **result["edits"]}))
        self.assertEqual(self.feedback[-1]["validation"][0]["code"], "review_changes_required")
        feedback = self.feedback[-1]["findings"][0]
        self.assertEqual((feedback["issue"], feedback["check_id"], feedback["expect"]),
                         ("regression", "A01", fresh["spec"]["acceptance"][0]["expect"]))
        steps = self.trace()["steps"]
        self.assertEqual([s["step"] for s in steps if s["step"] in {
            "approve", "implement", "sandbox", "browser_gate", "review", "integrate", "security_scan", "test_wave",
            "test_browser", "test_design", "test_scenarios", "publish"}],
            ["approve", "implement", "implement", "sandbox", "browser_gate", "review", "implement", "sandbox",
             "browser_gate", "review", "integrate", "security_scan", "test_wave", "test_browser", "test_design", "test_scenarios"])
        self.assertEqual([s["status"] for s in steps if s["step"] == "review"], ["blocked", "passed"])
        self.assertEqual([s["details"]["test"] for s in steps if s["step"] == "sandbox"], [PROTECTED]*2)
        proposal = [s for s in steps if s["step"] == "implement"][-1]
        record = proposal["details"]["edit_record"]
        self.assertEqual(record["source_digest"], policy.digest({p: self.source[p] for p in [UI, TEST, *READ_ONLY]}))
        self.assertEqual(record["candidate"], result["candidate"])
        self.assertEqual(proposal["details"]["edit_record_digest"],
                         policy.digest([result["run_id"], "T1", 3, record]))
        self.assertEqual(proposal["details"]["unit_count"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM build_waves").fetchone()["n"], 1)
