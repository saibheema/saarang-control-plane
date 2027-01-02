"""Acceptance tests for Excel-style Agent Sign-off Checklist Matrix and Simplified 2-Group UI."""
from pathlib import Path
import unittest

from saarang import dashboard, workspaces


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

    def test_terminal_states_preserve_failed_and_missing_results(self):
        for state in ("complete", "draft"):
            with self.subTest(state=state):
                job = {
                    "id": 1, "task": "Check labels", "state": state, "tier": "T2",
                    "plan": {"expected_checks": ["valid", "wrong", "missing"]},
                    "evidence": {"passed": True, "review": "ok", "after": {"checks": {"valid": True, "wrong": False}}},
                }
                result = dashboard.project([job], [{"job": 1, "kind": "approved"}])
                run = result["runs"][0]
                self.assertEqual(run["status"], "failed")
                self.assertEqual(result["summary"]["passed"], 0)
                parent = run["checklist_matrix"]["rows"][0]
                self.assertEqual(parent["cells"]["Tester"]["status"], "failed")
                self.assertEqual(parent["cells"]["Delivery"]["status"], "na")
                self.assertEqual([c["cells"]["Tester"]["status"] for c in parent["children"]],
                                 ["passed", "failed", "pending"])
                self.assertTrue(all(c["cells"]["Delivery"]["status"] != "passed" for c in parent["children"]))
                markdown = workspaces.format_pr_signoff_markdown(job, run)
                self.assertIn("Tier `T2`", markdown)
                self.assertIn("`1/3` passed", markdown)
                self.assertIn("`failed`", next(line for line in markdown.splitlines() if "C02 wrong" in line))

    def test_terminal_state_without_check_evidence_cannot_sign_off(self):
        job = {"id": 1, "task": "Check labels", "state": "draft", "plan": {"checks": ["label"]}}
        run = dashboard.project([job], [])["runs"][0]
        row = run["checklist_matrix"]["rows"][0]
        self.assertNotEqual(run["status"], "passed")
        self.assertEqual(row["children"][0]["cells"]["Tester"]["status"], "pending")
        self.assertNotEqual(row["cells"]["Delivery"]["status"], "passed")
        self.assertNotEqual(row["cells"]["Plan Review"]["status"], "passed")

    def test_failed_test_process_vetoes_passing_observations(self):
        job = {
            "id": 1, "task": "Check labels", "state": "draft", "plan": {"checks": ["label"]},
            "evidence": {"passed": True, "review": "ok", "after": {"exit": 1, "checks": [True]}},
        }
        run = dashboard.project([job], [{"job": 1, "kind": "approved"}])["runs"][0]
        row = run["checklist_matrix"]["rows"][0]
        self.assertEqual(run["status"], "failed")
        self.assertEqual(row["cells"]["Tester"]["status"], "failed")
        self.assertEqual(row["cells"]["Delivery"]["status"], "na")
        self.assertEqual(row["children"][0]["cells"]["Tester"]["status"], "passed")

    def test_completed_planner_run_keeps_failed_check(self):
        run = dashboard.project_planner_run({
            "id": "planner", "status": "complete", "checks": [{"id": "A1", "label": "smoke", "status": "failed"}],
        }, [{"step": "test", "status": "failed"}])
        row = run["checklist_matrix"]["rows"][0]
        self.assertEqual(run["status"], "failed")
        self.assertEqual(row["cells"]["Tester"]["status"], "failed")
        self.assertEqual(row["children"][0]["cells"]["Tester"]["status"], "failed")
        self.assertEqual(row["cells"]["Delivery"]["status"], "na")

    def test_rejected_candidate_keeps_passing_checks_but_blocks_delivery(self):
        job = {"id": 1, "task": "Check labels", "state": "failed", "plan": {"expected_checks": ["label"]},
               "evidence": {"passed": False, "review": "Missing edge case", "after": {"exit": 0, "checks": {"label": True}}}}
        run = dashboard.project([job], [{"job": 1, "kind": "approved"}])["runs"][0]
        cells = run["checklist_matrix"]["rows"][0]["cells"]
        self.assertEqual(run["status"], "failed")
        self.assertEqual(cells["Tester"]["status"], "passed")
        self.assertEqual(cells["Code Review"]["status"], "failed")
        self.assertEqual(cells["Delivery"]["status"], "na")

    def test_generation_timeout_is_a_failed_developer_step(self):
        job = {"id": 1, "task": "Check labels", "state": "failed", "attempt": 2,
               "plan": {"expected_checks": ["label"]}, "evidence": {"error": "Developer timed out"}}
        events = [{"job": 1, "kind": "approved", "attempt": 2},
                  {"job": 1, "kind": "verification check", "attempt": 2,
                   "detail": {"case": "label", "phase": "baseline", "passed": False}}]
        run = dashboard.project([job], events)["runs"][0]
        cells = run["checklist_matrix"]["rows"][0]["cells"]
        self.assertEqual(cells["Developer"]["status"], "failed")
        self.assertEqual(cells["Code Review"]["status"], "na")
        self.assertEqual(run["check_summary"]["passed"], 0)
        check = next(item for item in run["checklist"] if item["label"] == "label")
        self.assertEqual(check["reason"], "baseline failed")

    def test_retry_separates_current_checks_and_approval_from_previous_attempt(self):
        job = {"id": 1, "task": "Check labels", "state": "building", "attempt": 2,
               "plan": {"expected_checks": ["one", "two"]}}
        events = [{"job": 1, "kind": "approved", "attempt": 1},
                  {"job": 1, "kind": "verification check", "attempt": 1,
                   "detail": {"case": "two", "phase": "candidate", "passed": True}},
                  {"job": 1, "kind": "verification check", "attempt": 2,
                   "detail": {"case": "one", "phase": "candidate", "passed": True}}]
        run = dashboard.project([job], events)["runs"][0]
        cells = run["checklist_matrix"]["rows"][0]["cells"]
        self.assertEqual(cells["Plan Review"]["status"], "pending")
        self.assertEqual(cells["Tester"]["status"], "running")
        self.assertEqual(run["check_summary"]["passed"], 1)
        self.assertEqual(len(run["agent_work"]), 3)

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

    def test_ui_app_js_valid_syntax_and_pure_dom_without_unsafe_html_sinks(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertIn("function jobChecklist(job)", js)
        self.assertIn("checklist_matrix", js)
        self.assertIn("checklist-matrix-wrap", js)
        self.assertIn("checklist-matrix-table", js)
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("outerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)
        self.assertEqual(js.count("{"), js.count("}"))

    def test_ui_job_checklist_renders_two_row_sticky_header_for_six_agents(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertIn("itemHeader.rowSpan = 2", js)
        self.assertIn("thGroup.colSpan = 2", js)
        self.assertIn("itemHeader.textContent = \"Item\"", js)
        self.assertIn("statusHeader.textContent = \"Status\"", js)
        self.assertIn("commentsHeader.textContent = \"Comments\"", js)

    def test_ui_job_checklist_parent_expand_collapse_isolates_child_rows(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertIn("matrix-parent-row", js)
        self.assertIn("matrix-child-row", js)
        self.assertIn("aria-expanded", js)
        self.assertIn("toggle.onclick = () =>", js)
        self.assertIn("childRow.hidden = !nextExpanded", js)

    def test_ui_job_checklist_renders_status_na_and_all_status_badges(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertIn("status-na", js)
        self.assertIn("N/A", js)
        for status in ["passed", "failed", "running", "waiting", "pending", "na"]:
            self.assertIn('"' + status + '"', js)

    def test_ui_job_checklist_fallback_and_navigation_export_preserved(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertIn("checklist-table", js)
        self.assertIn("function runsDashboard()", js)
        self.assertIn('openJob(run.job_id, "Checklist")', js)
        self.assertIn("serializeJobExport(data, job.id)", js)
        self.assertIn("Export JSON", js)

    def test_ui_app_css_defines_matrix_layout_sticky_headers_and_status_na(self):
        css = Path("saarang/ui/app.css").read_text(encoding="utf-8")
        self.assertIn(".checklist-matrix-wrap", css)
        self.assertIn(".checklist-matrix-table", css)
        self.assertIn(".matrix-parent-row", css)
        self.assertIn(".matrix-child-row", css)
        self.assertIn(".status-na", css)
        self.assertIn("sticky", css)
        self.assertIn("border", css)

    def test_ui_job_checklist_matrix_agent_order_boundary(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertIn('const matrixAgentOrder = ["Planner", "Plan Review", "Developer", "Code Review", "Tester", "Delivery"]', js)

    def test_ui_sidebar_has_two_groups_work_and_system_with_hidden_linear(self):
        html = Path("saarang/ui/index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count('class="nav-group"'), 2)
        self.assertEqual(html.count('class="nav-group-label"'), 2)
        self.assertIn(">Work<", html)
        self.assertIn(">System<", html)
        self.assertIn('data-page="home"', html)
        self.assertIn('data-page="dashboard"', html)
        self.assertIn('data-page="inbox"', html)
        self.assertIn('data-page="jobs"', html)
        self.assertIn('id="nav-linear"', html)
        self.assertIn('data-page="linear"', html)
        self.assertIn("hidden", html)
        self.assertIn('data-page="agents"', html)
        self.assertIn('data-page="system"', html)
        for forbidden in [">Repositories<", ">Execution<", ">Benchmarks<", ">Health<", ">Spend<", ">Activity<"]:
            self.assertNotIn(forbidden, html)

    def test_ui_app_js_linear_nav_visibility_toggle_and_auth_reset(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertIn('const linearNav = document.querySelector("#nav-linear");', js)
        self.assertIn('linearNav.hidden = !(data.linear_configured || data.linear_writer);', js)
        auth_section = js.split("function authRejected(response)", 1)[1]
        self.assertIn(".hidden = true", auth_section)

    def test_ui_app_js_system_view_subtabs_and_legacy_route_normalization(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertIn("function navigate", js)
        self.assertIn("function normalizeRoute", js)
        self.assertIn("toLowerCase()", js)
        self.assertIn("systemTab", js)
        self.assertIn("system-tabs", js)
        self.assertIn("home", js)
        self.assertIn("dashboard", js)
        self.assertIn("inbox", js)
        self.assertIn("jobs", js)
        self.assertIn("linear", js)
        self.assertIn("agents", js)
        self.assertIn("system", js)
        self.assertIn("health", js)
        self.assertIn("spend", js)
        self.assertIn("activity", js)
        self.assertIn("health()", js)
        self.assertIn("spend()", js)
        self.assertIn("timeline(null)", js)
        self.assertIn("Health", js)
        self.assertIn("Spend", js)
        self.assertIn("Activity", js)
        self.assertIn("aria-current", js)

    def test_ui_app_js_pure_dom_and_existing_smoke_flows_preserved(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("outerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)
        self.assertEqual(js.count("{"), js.count("}"))
        self.assertIn("jobs(", js)
        self.assertIn("runsDashboard(", js)
        self.assertIn('openJob(run.job_id, "Checklist")', js)
        self.assertIn("jobChecklist(", js)
        self.assertIn("checklist_matrix", js)
        self.assertIn("timeline(", js)
        self.assertIn("serializeJobExport(", js)
        self.assertIn("Export JSON", js)

    def test_ui_app_css_styles_nav_groups_and_system_subtabs(self):
        css = Path("saarang/ui/app.css").read_text(encoding="utf-8")
        self.assertIn(".nav-group", css)
        self.assertIn(".nav-group-label", css)
        self.assertIn(".system-tabs", css)
        self.assertIn(".checklist-matrix-wrap", css)
        self.assertIn(".checklist-matrix-table", css)
        self.assertIn(".status-na", css)

    def test_ui_app_js_legacy_system_tab_mapping_boundary(self):
        js = Path("saarang/ui/app.js").read_text(encoding="utf-8")
        self.assertIn('const LEGACY_SYSTEM_TABS = {health: "Health", spend: "Spend", activity: "Activity"};', js)
        self.assertIn('return {page: "System", tab: LEGACY_SYSTEM_TABS[key]};', js)


if __name__ == "__main__":
    unittest.main()
