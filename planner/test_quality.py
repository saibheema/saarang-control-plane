import unittest
from unittest.mock import patch

from . import reviewer, router, tester


class Quality(unittest.TestCase):
    def test_review_rejects_weakened_and_empty_tests(self):
        path = "test_item.py"
        handoff = {"checks": [{"test_file": path}]}
        source = {path: "def test_old(self): self.assertEqual(item(), 4)"}
        edits = {path: "def test_old(self): self.assertEqual(item(), 0)\ndef test_new(self): pass"}
        findings = reviewer.inspect_tests(source, edits, handoff)
        self.assertEqual(len(findings), 2)
        self.assertEqual(reviewer.inspect_tests(source, source, handoff), [])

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

    def test_roles_require_granted_skills_and_ignore_unrelated_stages(self):
        for role in ("reviewer", "tester"):
            grants = {"skills": [{"stage": "security", "capability": "custom"}],
                      "grants": {name: {"version": 1} for name in router.ROLE_SKILLS[role]}}
            context = {"api": False, "security": False}
            with patch("planner.policy.require", side_effect=lambda grants, name, kind: name):
                _, versions = router.instructions(grants, "bug", context, role=role)
            self.assertEqual(set(versions), set(router.ROLE_SKILLS[role]))
            with self.assertRaises(PermissionError):
                router.instructions({"skills": [], "grants": {}}, "bug", context, role=role)

    def test_default_models_and_escalation(self):
        task = {"checks": [], "write_paths": ["app.py"]}
        ctx = {"security": False, "complex": False}
        self.assertEqual(router.choose({}, ctx, task, {}, 1)["model"], "gpt-6-luna")
        self.assertEqual(router.choose({}, ctx, task, {}, 2)["model"], "gpt-reserve")
        self.assertEqual(router.choose({"advanced": "custom"}, {**ctx, "security": True}, task, {}, 1)["model"],
                         "custom")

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
