import json
import unittest
from unittest.mock import patch

from . import tester, tools
from .workflow_fixture import WorkflowFixture


class TesterTests(unittest.TestCase):
    def test_scenario_requires_exact_task_mapping_and_assertion(self):
        good = tester.Scenarios(source="class Suite:\n    def test_case(self): self.assertEqual(1, 1)",
                                cases={"T1": "test_case"})
        tester.validate_scenarios(good, ["T1"])
        with self.assertRaises(ValueError):
            tester.validate_scenarios(good, ["T1", "T2"])
        with self.assertRaises(ValueError):
            tester.validate_scenarios(good.model_copy(update={"source": "def test_case(self): pass"}), ["T1"])
        multi = tester.Scenarios(source=good.source + "\n    def test_more(self): self.assertEqual(2, 2)",
                                 cases={"T1": "test_case, test_more"})
        tester.validate_scenarios(multi, ["T1"])
        self.assertEqual(multi.cases["T1"], ["test_case", "test_more"])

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
