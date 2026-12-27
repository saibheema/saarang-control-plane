import json
import os
import unittest
from unittest.mock import patch

from . import tester, tools
from .workflow_fixture import EDITS, WorkflowFixture


class TesterTests(unittest.TestCase):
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
            if schema == "Candidate":
                return {**answer, "edits": {**EDITS, "app.py": "def value(): return True\n"}}
            return answer

        self.response = reply
        with self.assertRaisesRegex(ValueError, "regression or acceptance"):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        self.assertEqual(self.trace()["steps"][-1]["step"], "test_wave")
        self.assertEqual(self.trace()["steps"][-1]["status"], "failed")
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
