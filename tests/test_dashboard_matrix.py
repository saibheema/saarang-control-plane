"""Acceptance tests for Excel-style Agent Sign-off Checklist Matrix and Simplified 2-Group UI."""
import unittest

from saarang import dashboard


class DashboardMatrixTests(unittest.TestCase):
    def test_dashboard_stages_constant_has_six_agents(self):
        self.assertEqual(
            list(dashboard.STAGES),
            ["Planner", "Plan Review", "Developer", "Code Review", "Tester", "Delivery"],
        )

    def test_project_completed_and_draft_runs_emit_all_passed_matrix(self):
        jobs = [
            {
                "id": 101,
                "revision": 1,
                "attempt": 1,
                "ticket": "REQ-101",
                "task": "Ship checklist matrix",
                "state": "complete",
                "plan": {"expected_checks": ["pytest -q tests/test_alpha.py"]},
                "evidence": {"after": {"checks": {"pytest -q tests/test_alpha.py": True}}, "passed": True, "review": "ok"},
            },
            {
                "id": 102,
                "revision": 1,
                "attempt": 1,
                "ticket": "REQ-102",
                "task": "Draft checklist export",
                "state": "draft",
                "plan": {"expected_checks": ["pytest -q tests/test_beta.py"]},
                "evidence": {"after": {"checks": {"pytest -q tests/test_beta.py": True}}, "passed": True, "review": "ok"},
            },
        ]
        events = [{"job": 101, "kind": "approved"}, {"job": 102, "kind": "approved"}]

        result = dashboard.project(jobs, events)

        for run in result["runs"]:
            matrix = run["checklist_matrix"]
            self.assertEqual(matrix["agents"], list(dashboard.STAGES))
            parent = matrix["rows"][0]
            self.assertEqual(parent["id"], f"REQ-{run['job_id']}")
            self.assertEqual(parent["label"], run["task"])
            for stage in dashboard.STAGES:
                self.assertEqual(parent["cells"][stage]["status"], "passed")
                self.assertTrue(parent["cells"][stage]["comment"])
            self.assertEqual(len(parent["children"]), 1)
            for stage in dashboard.STAGES:
                self.assertEqual(parent["children"][0]["cells"][stage]["status"], "passed")
                self.assertTrue(parent["children"][0]["cells"][stage]["comment"])

    def test_project_queued_job_emits_all_pending_matrix(self):
        jobs = [{
            "id": 201,
            "revision": 1,
            "attempt": 1,
            "ticket": "REQ-201",
            "task": "Queue matrix projection",
            "state": "queued",
            "plan": {"expected_checks": ["pytest -q tests/test_queue.py"]},
            "evidence": {},
        }]

        result = dashboard.project(jobs, [])
        parent = result["runs"][0]["checklist_matrix"]["rows"][0]
        child = parent["children"][0]

        for stage in dashboard.STAGES:
            self.assertEqual(parent["cells"][stage]["status"], "pending")
            self.assertTrue(parent["cells"][stage]["comment"])
            self.assertEqual(child["cells"][stage]["status"], "pending")
            self.assertTrue(child["cells"][stage]["comment"])

    def test_project_blocked_and_rejected_runs_mark_downstream_na(self):
        jobs = [
            {
                "id": 301,
                "revision": 1,
                "attempt": 1,
                "ticket": "REQ-301",
                "task": "Blocked after planning",
                "state": "blocked",
                "plan": {"expected_checks": ["pytest -q tests/test_gate.py"]},
                "evidence": {},
            },
            {
                "id": 302,
                "revision": 1,
                "attempt": 1,
                "ticket": "REQ-302",
                "task": "Rejected at plan review",
                "state": "rejected",
                "plan": {"expected_checks": ["pytest -q tests/test_review.py"]},
                "evidence": {},
            },
        ]

        result = dashboard.project(jobs, [])
        for run in result["runs"]:
            parent = run["checklist_matrix"]["rows"][0]
            child = parent["children"][0]
            self.assertEqual(parent["cells"]["Planner"]["status"], "passed")
            for stage in ("Developer", "Code Review", "Tester", "Delivery"):
                self.assertEqual(parent["cells"][stage]["status"], "na")
                self.assertTrue(parent["cells"][stage]["comment"])
                self.assertEqual(child["cells"][stage]["status"], "na")
                self.assertTrue(child["cells"][stage]["comment"])

    def test_project_failed_check_marks_tester_failed_and_delivery_na(self):
        jobs = [{
            "id": 401,
            "revision": 1,
            "attempt": 1,
            "ticket": "REQ-401",
            "task": "Verify failed check matrix",
            "state": "failed",
            "plan": {"expected_checks": ["pytest -q tests/test_fail.py"]},
            "evidence": {"after": {"checks": {"pytest -q tests/test_fail.py": False}}},
        }]

        result = dashboard.project(jobs, [])
        parent = result["runs"][0]["checklist_matrix"]["rows"][0]
        child = parent["children"][0]

        self.assertEqual(parent["cells"]["Planner"]["status"], "passed")
        self.assertEqual(parent["cells"]["Delivery"]["status"], "na")
        self.assertTrue(parent["cells"]["Delivery"]["comment"])
        self.assertEqual(child["cells"]["Tester"]["status"], "failed")
        self.assertTrue(child["cells"]["Tester"]["comment"])
        self.assertEqual(child["cells"]["Delivery"]["status"], "na")
        self.assertTrue(child["cells"]["Delivery"]["comment"])

    def test_project_journal_children_exclude_stage_rows_and_preserve_checklist(self):
        job = {
            "id": 501,
            "revision": 1,
            "attempt": 1,
            "ticket": "REQ-501",
            "task": "Exclude stage rows from matrix",
            "state": "complete",
            "plan": {"expected_checks": ["pytest -q tests/test_one.py", "pytest -q tests/test_two.py"]},
            "evidence": {
                "after": {
                    "checks": {
                        "pytest -q tests/test_one.py": True,
                        "pytest -q tests/test_two.py": True,
                    }
                },
                "passed": True,
                "review": "ok",
            },
        }

        result = dashboard.project([job], [])
        run = result["runs"][0]

        self.assertEqual(run["checklist"], dashboard._sqlite_checklist(job, [], agent_config=None))
        self.assertEqual(run["checklist_summary"], dashboard._checklist_summary(run["checklist"]))
        child_ids = [row["id"] for row in run["checklist_matrix"]["rows"][0]["children"]]
        self.assertEqual(child_ids, ["C01", "C02"])

    def test_project_planner_run_pure_projection_and_failed_check(self):
        row = {
            "run_id": "prun-601",
            "request_id": "REQ-P601",
            "task": "Pure planner projection",
            "status": "failed",
            "created_at": "2027-01-01T15:00:00Z",
            "updated_at": "2027-01-01T15:10:00Z",
            "checks": [
                {"id": "CHK-1", "label": "Lint passes", "status": "passed"},
                {"id": "CHK-2", "label": "Unit tests pass", "status": "failed"},
            ],
        }
        steps = [
            {"step": "handoff", "status": "passed", "created_at": "2027-01-01T15:01:00Z"},
            {"step": "approve", "status": "passed", "created_at": "2027-01-01T15:02:00Z"},
            {"step": "dev", "status": "passed", "created_at": "2027-01-01T15:04:00Z"},
            {"step": "review", "status": "passed", "created_at": "2027-01-01T15:06:00Z"},
            {"step": "test", "status": "failed", "created_at": "2027-01-01T15:08:00Z"},
        ]

        run = dashboard.project_planner_run(row, steps, agent_config=None)
        parent = run["checklist_matrix"]["rows"][0]

        self.assertEqual(parent["id"], "REQ-P601")
        self.assertEqual([c["id"] for c in parent["children"]], ["CHK-1", "CHK-2"])
        child_failed = next(c for c in parent["children"] if c["id"] == "CHK-2")
        self.assertEqual(child_failed["cells"]["Tester"]["status"], "failed")
        self.assertEqual(child_failed["cells"]["Delivery"]["status"], "na")
        self.assertTrue(child_failed["cells"]["Delivery"]["comment"])
        self.assertEqual(parent["cells"]["Planner"]["status"], "passed")
        self.assertEqual(parent["cells"]["Delivery"]["status"], "na")

    def test_project_preserves_planner_before_journal_order_and_isolates_runs(self):
        planner_run = dashboard.project_planner_run(
            {
                "run_id": "prun-701",
                "request_id": "REQ-P701",
                "task": "Blocked planner run",
                "status": "blocked",
                "created_at": "2027-01-01T16:00:00Z",
                "updated_at": "2027-01-01T16:05:00Z",
                "checks": [],
            },
            [
                {"step": "handoff", "status": "passed", "created_at": "2027-01-01T16:01:00Z"},
                {"step": "approve", "status": "failed", "created_at": "2027-01-01T16:02:00Z"},
            ],
        )

        jobs = [
            {
                "id": 702,
                "revision": 1,
                "attempt": 1,
                "ticket": "REQ-702",
                "task": "Completed sibling job",
                "state": "complete",
                "plan": {"expected_checks": ["pytest -q tests/test_ok.py"]},
                "evidence": {"after": {"checks": {"pytest -q tests/test_ok.py": True}}, "passed": True, "review": "ok"},
            },
            {
                "id": 703,
                "revision": 1,
                "attempt": 1,
                "ticket": "REQ-703",
                "task": "Mixed checks sibling job",
                "state": "failed",
                "plan": {"expected_checks": ["pytest -q tests/test_pass.py", "pytest -q tests/test_fail.py"]},
                "evidence": {
                    "after": {
                        "checks": {
                            "pytest -q tests/test_pass.py": True,
                            "pytest -q tests/test_fail.py": False,
                        }
                    }
                },
            },
        ]

        result = dashboard.project(jobs, [], planner_runs=[planner_run])
        self.assertEqual(result["runs"][0]["source"], "planner")
        for run in result["runs"]:
            self.assertIn("checklist_matrix", run)

        complete_run = next(r for r in result["runs"] if r.get("job_id") == 702)
        mixed_run = next(r for r in result["runs"] if r.get("job_id") == 703)

        complete_child = complete_run["checklist_matrix"]["rows"][0]["children"][0]
        self.assertEqual(complete_child["cells"]["Tester"]["status"], "passed")

        mixed_children = mixed_run["checklist_matrix"]["rows"][0]["children"]
        c01 = next(c for c in mixed_children if c["id"] == "C01")
        c02 = next(c for c in mixed_children if c["id"] == "C02")
        self.assertEqual(c01["cells"]["Tester"]["status"], "passed")
        self.assertEqual(c02["cells"]["Tester"]["status"], "failed")
        self.assertEqual(c02["cells"]["Delivery"]["status"], "na")

    def test_project_adds_matrix_to_passed_planner_run_without_matrix(self):
        planner_run = {
            "source": "planner",
            "run_id": "prun-900",
            "request_id": "REQ-P900",
            "ticket": "REQ-P900",
            "task": "Passed planner without matrix",
            "status": "passed",
            "state": "passed",
            "stages": [{"name": name, "status": "passed", "elapsed_ms": None} for name in dashboard.STAGES],
            "checklist": [{"id": "CHK-1", "label": "Smoke", "status": "passed", "role": "tester", "reason": "verified"}],
            "checklist_summary": {"total": 1, "passed": 1, "failed": 0, "pending": 0},
        }

        result = dashboard.project([], [], planner_runs=[planner_run])
        matrix = result["runs"][0]["checklist_matrix"]
        self.assertEqual(matrix["rows"][0]["id"], "REQ-P900")
        self.assertEqual(matrix["rows"][0]["children"][0]["id"], "CHK-1")
        self.assertEqual(matrix["rows"][0]["children"][0]["cells"]["Tester"]["status"], "passed")


if __name__ == "__main__":
    unittest.main()
