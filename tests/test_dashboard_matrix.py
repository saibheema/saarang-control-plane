"""Acceptance tests for Excel-style Agent Sign-off Checklist Matrix and Simplified 2-Group UI."""
import unittest

from saarang import dashboard


class DashboardMatrixTests(unittest.TestCase):
    def test_dashboard_stages_constant_has_six_agents(self):
        self.assertEqual(
            list(dashboard.STAGES),
            ["Planner", "Plan Review", "Developer", "Code Review", "Tester", "Delivery"],
        )


if __name__ == "__main__":
    unittest.main()
