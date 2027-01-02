"""Pure baseline tests for saarang.dashboard (zero server/store imports)."""
import unittest

from saarang import dashboard


class DashboardBaselineTests(unittest.TestCase):
    def test_project_empty_returns_zero_summary(self):
        result = dashboard.project([], [])
        self.assertEqual(result["summary"]["total"], 0)
        self.assertEqual(result["runs"], [])


if __name__ == "__main__":
    unittest.main()
