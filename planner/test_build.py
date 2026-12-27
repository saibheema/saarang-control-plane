import unittest
from unittest.mock import patch

from .build import Build, Candidate
from . import router, spec, developer


class Builder(unittest.TestCase):
    def setUp(self):
        self.builder = Build.__new__(Build)
        self.builder.run_id = "run"
        self.builder.paths = {"left.py", "right.py", "test.py", "protected.py"}
        self.builder.test = "protected.py"
        self.builder.probe = None
        self.builder.protected = {"protected.py"}
        self.builder.metrics = []
        self.builder.spec = {"task_order": ["A", "B"], "commit": "a"*40}
        self.builder.execution = {"developer_image": {"version": 1}}
        self.task = {"task": "A", "depends_on": [], "read_paths": ["left.py", "test.py"],
                     "write_paths": ["left.py"], "base_commit": self.builder.spec["commit"],
                     "developer_image": self.builder.execution["developer_image"],
                     "max_attempts": 2, "checks": [{"test_file": "test.py", "test_case": "test_a"}]}
        self.second = {**self.task, "task": "B", "write_paths": ["right.py"],
                       "read_paths": ["right.py", "test.py"]}
        self.builder.waves = [{"handoffs": [self.task, self.second]}]

    def test_parallel_writes_require_disjoint_access(self):
        self.builder.validate_schedule()
        self.second["read_paths"].append("left.py")
        with self.assertRaises(PermissionError):
            self.builder.validate_schedule()
        self.second["depends_on"] = ["A"]
        self.builder.waves = [{"handoffs": [self.task]}, {"handoffs": [self.second]}]
        self.builder.validate_schedule()

    def test_protected_file_cannot_be_written(self):
        self.task["read_paths"].append("protected.py")
        self.task["write_paths"].append("protected.py")
        with self.assertRaises(PermissionError):
            self.builder.validate_schedule()

    def test_model_output_is_only_file_text(self):
        units = [{"test_file": "test.py", "test_case": "test_extra"}]
        for output in ({"edits": {}, "unit_tests": units}, {"edits": {"left.py": 1}, "unit_tests": units},
                       {"edits": {"left.py": "text"}, "unit_tests": units, "run": "cmd"},
                       {"edits": {"left.py": "text"}}):
            with self.assertRaises(ValueError):
                Candidate.model_validate(output)

    def test_router_escalation_and_limits(self):
        context = {"security": False, "complex": False, "api": True}
        source = {"left.py": "text"}
        self.assertEqual(router.choose({}, context, self.task, source, 1)["tier"], "standard")
        self.assertEqual(router.choose({}, context, self.task, source, 2)["reasons"], ["retry"])
        self.assertEqual(router.choose({}, {**context, "security": True}, self.task, source, 1)["tier"], "advanced")
        self.assertEqual(router.choose({"max_bytes": 2}, context, self.task, source, 1)["reasons"], ["source_size"])
        with self.assertRaises(ValueError):
            router.validate({"max_files": True})

    def test_unit_tests_must_be_distinct(self):
        edits = {"test.py": "updated"}
        self.task["write_paths"].append("test.py")
        Build.validate_units(self.task, [{"test_file": "test.py", "test_case": "test_extra"}], edits)
        with self.assertRaises(ValueError):
            Build.validate_units(self.task, self.task["checks"], edits)

    def test_metric_threshold_and_missing_measurement(self):
        target = spec.Metric(name="errors", unit="count", operator="<=", target=0)
        grants = {"grants": {"dev_test": {"kind": "tool", "enabled": True, "version": 1,
                  "settings": {"test_file": "protected.py", "metric_file": "probe.py"}}},
                  "images": {"developer": {"image": "sha256:"+"a"*64}}}
        with patch.object(developer, "sandbox") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = '{"errors": 1}'
            self.assertFalse(developer.measure(grants, {"probe.py": ""}, [target])[0]["passed"])
            run.return_value.stdout = '{}'
            with self.assertRaises(ValueError):
                developer.measure(grants, {"probe.py": ""}, [target])

    def test_failed_wave_does_not_release_edits(self):
        self.builder.grants = {}
        self.builder.quality = {"tester": {}}
        self.builder.instructions = {"tester": ("skill", {})}
        self.builder.db = unittest.mock.Mock()
        self.builder.db.execute.return_value.fetchall.return_value = []
        self.builder.trace = unittest.mock.MagicMock()
        self.builder.check = unittest.mock.Mock()
        self.builder.spec["commit"] = "b"*40
        state = {"wave": 0, "files": {}, "edits": {"left.py": "new"}, "receipts": []}
        with patch("planner.tester.verify", return_value={"passed": False, "candidate": "digest", "checks": 0}):
            with self.assertRaisesRegex(ValueError, "blocked"):
                self.builder.integrate(state)
        self.assertEqual(self.builder.db.execute.call_count, 1)
