"""Runs dashboard projection: aggregates all runs with stage and checklist statuses."""
from datetime import datetime

STAGES = ("Planner", "Plan Review", "Developer", "Code Review", "Tester", "Delivery")

_STAGE_MAP = {
    "preflight": "Planner", "recall": "Planner", "intake_review": "Planner", "prepare": "Planner",
    "context": "Planner", "repo_read": "Planner", "graphify_index": "Planner", "memory_read": "Planner",
    "triage": "Planner", "rewrite": "Planner", "research": "Planner", "draft": "Planner",
    "check_draft": "Planner", "validate": "Planner", "dispatch": "Planner", "handoff": "Planner",
    "handoff_review": "Plan Review", "clarify": "Plan Review", "approve": "Plan Review", "plan": "Planner",
    "build": "Developer", "route_model": "Developer", "implement": "Developer", "dev": "Developer",
    "compose_ui": "Developer", "compose_tests": "Developer", "check_ui": "Developer",
    "check_methods": "Developer", "method_feedback": "Developer", "integrate": "Developer",
    "sandbox": "Developer", "restore": "Developer", "merge_preview": "Developer",
    "review": "Code Review", "review_static": "Code Review", "review_runtime": "Code Review",
    "test_plan_review": "Code Review",
    "test_plan": "Tester", "test_acceptance": "Tester", "test_design": "Tester", "test": "Tester",
    "test_scenarios": "Tester", "test_wave": "Tester", "test_behavior": "Tester",
    "test_browser": "Tester", "browser_gate": "Tester", "security_scan": "Tester",
    "measure": "Tester", "hawkeye": "Tester",
    "publish": "Delivery", "watch": "Delivery", "recheck": "Delivery", "delivery": "Delivery",
}

_STAGE_CHECKLIST_IDS = {"PLAN", "APPROVE", "DEV", "REVIEW", "DELIVERY"}
_TERMINAL_ALL_PASSED = {"complete", "completed", "draft"}
_TERMINAL_ALL_PENDING = {"queued"}
_TERMINAL_DOWNSTREAM_NA = {"blocked", "rejected", "failed", "interrupted", "stopped"}


def _job_overall_status(state):
    if state in ("planning", "building", "publishing"):
        return "running"
    if state in ("design", "review", "blocked", "publication_pending", "held", "queued", "approved", "publish_pending"):
        return "waiting"
    if state in ("complete", "draft"):
        return "passed"
    if state in ("failed", "rejected", "interrupted"):
        return "failed"
    return "pending"


def _sqlite_stages(job, job_events):
    state = job["state"]
    plan = job.get("plan") or {}
    plan_question = (
        isinstance(plan, dict)
        and bool(plan.get("question"))
        and not (plan.get("change") or plan.get("files") or plan.get("file")
                 or plan.get("checks") or plan.get("expected_checks"))
    )
    has_plan = bool(plan) and not plan_question
    has_evidence = bool(job.get("evidence"))
    passed_evidence = has_evidence and bool(job["evidence"].get("passed"))
    approved = any(e.get("kind") == "approved" for e in job_events)
    review_ok = bool((job.get("evidence") or {}).get("review"))
    delivered = state in ("complete", "draft")
    failed = state in ("failed", "rejected", "interrupted")

    def status_for(name):
        if name == "Planner":
            if state == "planning":
                return "running"
            if plan_question and state == "blocked":
                return "waiting"
            if has_plan:
                return "passed"
            return "failed" if failed else "pending"
        if name == "Plan Review":
            if plan_question and state == "blocked":
                return "pending"
            if state in ("design", "blocked"):
                return "waiting"
            if approved or has_evidence or delivered:
                return "passed"
            return "pending"
        if name == "Developer":
            if state == "building":
                return "running"
            if has_evidence or delivered:
                return "passed"
            return "failed" if (failed and approved) else "pending"
        if name == "Code Review":
            if review_ok or delivered or (passed_evidence and state == "review"):
                return "passed"
            return "failed" if (failed and has_evidence and not passed_evidence) else "pending"
        if name == "Tester":
            if passed_evidence or delivered:
                return "passed"
            if has_evidence and not passed_evidence:
                return "failed"
            return "running" if state == "building" else "pending"
        if name == "Delivery":
            if delivered:
                return "passed"
            if state in ("review", "publish_pending", "publication_pending", "held"):
                return "waiting"
            if state == "publishing":
                return "running"
            return "pending"
        return "pending"

    return [{"name": name, "status": status_for(name), "elapsed_ms": None} for name in STAGES]


def _sqlite_checklist(job, job_events, agent_config=None):
    items = []
    plan = job.get("plan") or {}
    evidence = job.get("evidence") or {}
    state = job["state"]
    cfg = agent_config or {}

    def role_model(role):
        return f"{cfg[role]['provider']}/{cfg[role]['model']}" if role in cfg else ""

    def check_passed(value):
        if isinstance(value, dict):
            if "passed" in value:
                return bool(value.get("passed"))
            if "ok" in value:
                return bool(value.get("ok"))
            if "status" in value:
                return _normalize_matrix_status(value.get("status")) == "passed"
        if isinstance(value, str):
            return _normalize_matrix_status(value) == "passed"
        return bool(value)

    # 1. Planner work
    target_files = plan.get("files") or ([plan["file"]] if plan.get("file") else [])
    plan_label = plan.get("change") or "Implementation plan & scope"
    plan_detail = (", ".join(target_files) if target_files else "scope pending")
    if role_model("planner"):
        plan_detail = f"{role_model('planner')} · {plan_detail}"
    items.append({
        "id": "PLAN",
        "label": plan_label,
        "status": "passed" if plan else ("running" if state == "planning" else ("failed" if state in ("failed", "rejected") else "pending")),
        "role": "planner",
        "reason": plan_detail,
    })

    # 2. Plan Review / Human approval gate
    approved = (any(e.get("kind") == "approved" for e in job_events)
                or bool(evidence)
                or state in ("approved", "building", "review", "publish_pending", "publishing", "draft", "complete"))
    items.append({
        "id": "APPROVE",
        "label": "Human plan approval",
        "status": "passed" if approved else ("waiting" if state in ("design", "blocked") else "pending"),
        "role": "owner",
        "reason": "approved" if approved else ("clarification_required" if state == "blocked" else "awaiting_approval"),
    })

    # 3. Developer (Implementer) work
    diff_text = evidence.get("diff") or ""
    diff_lines = sum(1 for ln in diff_text.splitlines() if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---")))
    cand_short = (evidence.get("candidate") or "")[:10]
    dev_detail = f"candidate {cand_short} ({diff_lines} diff lines)" if evidence else "not built yet"
    if role_model("developer"):
        dev_detail = f"{role_model('developer')} · {dev_detail}"
    items.append({
        "id": "DEV",
        "label": "Candidate implementation",
        "status": "passed" if evidence else ("running" if state == "building" else ("failed" if state == "failed" and approved else "pending")),
        "role": "developer",
        "reason": dev_detail,
    })

    # 4. Code Reviewer work
    review_text = evidence.get("review") or evidence.get("critic") or ""
    review_passed = bool(evidence.get("passed")) and bool(review_text)
    review_detail = review_text or ("awaiting candidate" if not evidence else "pending review")
    if role_model("reviewer"):
        review_detail = f"{role_model('reviewer')} · {review_detail}"
    items.append({
        "id": "REVIEW",
        "label": "Independent code review",
        "status": "passed" if (review_passed or state in ("complete", "draft")) else (
            "failed" if (evidence and not evidence.get("passed")) else "pending"
        ),
        "role": "reviewer",
        "reason": review_detail,
    })

    # 5. Tester checks (every individual verification case)
    after_checks = (evidence.get("after") or {}).get("checks")
    before_checks = (evidence.get("before") or {}).get("checks")
    if isinstance(after_checks, dict):
        check_names = list(plan.get("expected_checks") or plan.get("checks") or after_checks.keys())
    else:
        check_names = list(plan.get("expected_checks") or plan.get("checks") or [])
        if isinstance(after_checks, list) and len(after_checks) > len(check_names):
            check_names.extend(f"Check {i + 1}" for i in range(len(check_names), len(after_checks)))
    seen = set()
    for pos, label in enumerate(check_names):
        name = str(label)
        if name in seen:
            continue
        seen.add(name)
        after_val = (after_checks.get(name) if isinstance(after_checks, dict)
                     else (after_checks[pos] if isinstance(after_checks, list) and pos < len(after_checks) else None))
        before_val = (before_checks.get(name) if isinstance(before_checks, dict)
                      else (before_checks[pos] if isinstance(before_checks, list) and pos < len(before_checks) else None))
        if after_val is not None:
            after_passed = check_passed(after_val)
            before_passed = check_passed(before_val) if before_val is not None else None
            status = "passed" if after_passed else "failed"
            before_note = "baseline failed → candidate passed" if (before_passed is False and after_passed is True) else (
                "candidate verified" if after_passed else "candidate failed"
            )
            reason = f"{role_model('tester')} · {before_note}" if role_model("tester") else before_note
        elif before_val is not None:
            status = "pending"
            reason = "baseline recorded"
        else:
            status = "pending"
            reason = "not run"
        items.append({"id": f"C{pos + 1:02d}", "label": name, "status": status, "role": "tester", "reason": reason})

    # 6. Delivery / PR work
    delivery_detail = job.get("pr") or ("demo draft recorded" if state == "draft" else state)
    items.append({
        "id": "DELIVERY",
        "label": "Draft PR / acceptance",
        "status": "passed" if state in ("complete", "draft") else (
            "running" if state == "publishing" else ("waiting" if state in ("review", "publish_pending", "publication_pending") else "pending")
        ),
        "role": "delivery",
        "reason": delivery_detail,
    })
    return items


def _checklist_summary(items):
    counts = {"total": len(items), "passed": 0, "failed": 0, "pending": 0}
    for item in items:
        st = item.get("status")
        if st in ("passed", "reviewed"):
            counts["passed"] += 1
        elif st in ("failed", "blocked", "flagged"):
            counts["failed"] += 1
        else:
            counts["pending"] += 1
    return counts


def _normalize_matrix_status(value):
    if value in (True, "passed", "reviewed"):
        return "passed"
    if value in (False, "failed", "blocked", "flagged", "stopped"):
        return "failed"
    if value in ("running",):
        return "running"
    if value in ("waiting",):
        return "waiting"
    if value in ("na",):
        return "na"
    return "pending"


def _fresh_matrix_comment(status, *, stage="", check_label="", reason=""):
    clean_reason = str(reason or "").strip()
    if status == "passed":
        if check_label:
            if stage == "Planner":
                return f"Scoped in plan: {check_label}"
            if stage == "Plan Review":
                return f"Approved criterion: {check_label}"
            if stage == "Developer":
                return f"Implemented for: {check_label}"
            if stage == "Code Review":
                return f"Code reviewed: {check_label}"
            if stage == "Tester":
                return clean_reason if clean_reason and clean_reason != "passed" else f"Verified: {check_label}"
            if stage == "Delivery":
                return f"Included in delivery: {check_label}"
            return f"Verified in this run: {check_label}"
        if stage == "Planner":
            return "Plan drafted and scoped"
        if stage == "Plan Review":
            return "Plan approved"
        if stage == "Developer":
            return "Implementation complete"
        if stage == "Code Review":
            return "Code review approved"
        if stage == "Tester":
            return "All checks verified"
        if stage == "Delivery":
            return "Draft PR / artifact ready"
        return "Completed in this run"
    if status == "failed":
        if clean_reason and clean_reason != "failed":
            return clean_reason
        return f"Failed in {stage or 'run'}: {check_label}" if check_label else f"Failed in {stage or 'this run'}"
    if status == "running":
        return f"{stage} running" if stage else "In progress"
    if status == "waiting":
        if stage == "Plan Review":
            return "Awaiting human plan approval"
        if stage == "Delivery":
            return "Awaiting final delivery sign-off"
        return "Waiting on prior stage"
    if status == "na":
        return f"Skipped — upstream stage halted before {stage}" if stage else "Not applicable after upstream outcome"
    return "Not started yet"


def _matrix_cells(stage_statuses, *, check_label="", tester_reason=""):
    return {
        stage: {
            "status": stage_statuses.get(stage, "pending"),
            "comment": _fresh_matrix_comment(
                stage_statuses.get(stage, "pending"),
                stage=stage,
                check_label=check_label,
                reason=tester_reason if stage == "Tester" else "",
            ),
        }
        for stage in STAGES
    }


def _matrix_check_items(checklist):
    return [item for item in (checklist or []) if item.get("id") not in _STAGE_CHECKLIST_IDS]


def _build_checklist_matrix(parent_id, label, stage_rows, checklist_items, run_state):
    state = str(run_state or "").lower()
    stage_statuses = {name: "pending" for name in STAGES}
    for row in stage_rows or []:
        name = row.get("name")
        if name in stage_statuses:
            stage_statuses[name] = _normalize_matrix_status(row.get("status"))

    if state in _TERMINAL_ALL_PASSED:
        stage_statuses = {name: "passed" for name in STAGES}
    elif state in _TERMINAL_ALL_PENDING:
        stage_statuses = {name: "pending" for name in STAGES}
    elif state in _TERMINAL_DOWNSTREAM_NA:
        last_started = -1
        for idx, stage_name in enumerate(STAGES):
            if stage_statuses.get(stage_name) != "pending":
                last_started = idx
        for idx, stage_name in enumerate(STAGES):
            if idx > last_started and stage_statuses.get(stage_name) == "pending":
                stage_statuses[stage_name] = "na"

    parent_cells = _matrix_cells(dict(stage_statuses))
    children = []
    has_failed_check = False
    for item in checklist_items or []:
        child_statuses = dict(stage_statuses)
        child_label = str(item.get("label") or item.get("id") or "check")
        if state in _TERMINAL_ALL_PASSED:
            child_statuses = {name: "passed" for name in STAGES}
        elif state in _TERMINAL_ALL_PENDING:
            child_statuses = {name: "pending" for name in STAGES}
        else:
            check_status = _normalize_matrix_status(item.get("status"))
            if check_status == "passed":
                child_statuses["Tester"] = "passed"
            elif check_status == "failed":
                child_statuses["Tester"] = "failed"
                child_statuses["Delivery"] = "na"
                has_failed_check = True
            elif child_statuses.get("Tester") != "na":
                child_statuses["Tester"] = "pending"

        children.append({
            "id": str(item.get("id") or ""),
            "label": child_label,
            "cells": _matrix_cells(
                child_statuses,
                check_label=child_label,
                tester_reason=str(item.get("reason") or ""),
            ),
        })

    if has_failed_check:
        parent_cells["Delivery"] = {
            "status": "na",
            "comment": _fresh_matrix_comment("na", stage="Delivery"),
        }

    return {
        "agents": list(STAGES),
        "rows": [{
            "id": str(parent_id or ""),
            "label": str(label or ""),
            "cells": parent_cells,
            "children": children,
        }],
    }


def _planner_checklist_from_row(row, steps):
    checklist = _planner_checklist((row.get("spec") or {}), steps)
    if checklist:
        return checklist
    checks = row.get("checks") or []
    out = []
    for idx, check in enumerate(checks):
        if not isinstance(check, dict):
            continue
        cid = str(check.get("id") or f"C{idx + 1:02d}")
        label = str(check.get("label") or check.get("expect") or check.get("test_case") or cid)
        st = _normalize_matrix_status(check.get("status"))
        out.append({
            "id": cid,
            "label": label,
            "status": st,
            "role": "tester",
            "reason": str(check.get("reason") or st),
        })
    return out


def _planner_overall_status(row, stages):
    state = row.get("status") or row.get("state")
    if row.get("paused"):
        return "paused"
    if state in ("approved", "complete", "passed", "merged"):
        return "passed"
    if state in ("failed", "blocked", "stopped", "rejected"):
        return "failed"
    if state in ("waiting", "draft", "clarify"):
        return "waiting"
    if any(s["status"] == "running" for s in stages):
        return "running"
    if any(s["status"] == "failed" for s in stages):
        return "failed"
    return state or "pending"


def _planner_providers_models(steps):
    providers_seen = sorted({
        ((s.get("details") or {}).get("provider") or s.get("provider"))
        for s in steps if ((s.get("details") or {}).get("provider") or s.get("provider"))
    })
    models_seen = sorted({
        ((s.get("details") or {}).get("model") or s.get("model"))
        for s in steps if ((s.get("details") or {}).get("model") or s.get("model"))
    })
    return providers_seen, models_seen


def _planner_agent_work(steps):
    return [
        {
            "stage": _STAGE_MAP.get(s.get("step"), s.get("step")),
            "agent": (s.get("details") or {}).get("provider") or s.get("agent") or s.get("step"),
            "kind": s.get("step"),
            "status": s.get("status"),
            "timestamp": s.get("finished_at") or s.get("started_at") or s.get("created_at"),
        }
        for s in steps
    ]


def _planner_stage_rows(steps):
    buckets = {name: [] for name in STAGES}
    for step in steps:
        stage = _STAGE_MAP.get(step["step"])
        if stage:
            buckets[stage].append(step)
    rows = []
    for name in STAGES:
        entries = buckets[name]
        if not entries:
            rows.append({"name": name, "status": "pending", "elapsed_ms": None})
            continue
        statuses = [e["status"] for e in entries]
        if "running" in statuses:
            status = "running"
        elif "failed" in statuses or "blocked" in statuses or "stopped" in statuses:
            status = "failed"
        elif "waiting" in statuses:
            status = "waiting"
        elif all(s == "passed" for s in statuses):
            status = "passed"
        else:
            status = statuses[-1]
        starts = [e["started_at"] for e in entries if e.get("started_at")]
        ends = [e["finished_at"] for e in entries if e.get("finished_at")]
        elapsed = None
        if starts and ends and status != "running":
            try:
                t0 = min(datetime.fromisoformat(s) for s in starts)
                t1 = max(datetime.fromisoformat(s) for s in ends)
                elapsed = max(0, round((t1 - t0).total_seconds() * 1000))
            except ValueError:
                elapsed = None
        rows.append({"name": name, "status": status, "elapsed_ms": elapsed})
    return rows


def _planner_checklist(spec, steps):
    items = []
    acceptance = (spec or {}).get("acceptance") or []
    passed_ids = set()
    failed_ids = set()
    review_dispositions = {}
    for step in steps:
        details = step.get("details") or {}
        if step["step"] in ("test_acceptance", "test_wave", "hawkeye", "check_methods"):
            if step["status"] == "passed":
                for cid in details.get("acceptance_ids") or []:
                    passed_ids.add(cid)
            for cid in details.get("failed_check_ids") or []:
                failed_ids.add(cid)
        review_ledger = details.get("checklist_review")
        if isinstance(review_ledger, dict):
            for entry in review_ledger.get("items") or []:
                cid = entry.get("check")
                if cid:
                    review_dispositions[cid] = entry
    for check in acceptance:
        cid = check.get("id") or ""
        label = check.get("expect") or check.get("test_case") or cid
        if cid in failed_ids:
            status, role, reason = "failed", "tester", "check_failed"
        elif cid in passed_ids:
            status, role, reason = "passed", "tester", "verified"
        elif cid in review_dispositions:
            entry = review_dispositions[cid]
            disp = entry.get("disposition", "pending")
            status = "passed" if disp == "reviewed" else ("failed" if disp == "flagged" else "pending")
            role = entry.get("owner", "reviewer")
            reason = entry.get("reason", disp)
        else:
            status, role, reason = "pending", "tester", "not_run"
        items.append({"id": cid, "label": label, "status": status, "role": role, "reason": reason})
    return items


def project_planner_run(row, steps, agent_config=None, *, repository='', linked_job=None):
    stages = _planner_stage_rows(steps)
    checklist = _planner_checklist_from_row(row, steps)
    providers_seen, models_seen = _planner_providers_models(steps)
    overall = _planner_overall_status(row, stages)
    ticket = row.get("request_id") or (linked_job.get("ticket") if linked_job else "")
    task = (linked_job.get("task") if linked_job else None) or row.get("task") or (((row.get("spec") or {}).get("request") or {}).get("task") if row.get("spec") else None) or ticket
    run_state = row.get("status") or row.get("state") or "pending"
    run = {
        "source": "planner",
        "run_id": row.get("id") or row.get("run_id"),
        "job_id": (linked_job or {}).get("id") if linked_job else None,
        "ticket": ticket,
        "task": task,
        "revision": row.get("revision", 1),
        "attempt": max((s.get("attempt", 1) for s in steps), default=row.get("attempt", 1)),
        "repository": repository or row.get("repository") or row.get("repo") or ((linked_job or {}).get("repository") if linked_job else "") or ((linked_job or {}).get("repo") if linked_job else "") or "",
        "state": run_state,
        "status": overall,
        "paused": bool(row.get("paused")),
        "approved_by": row.get("approved_by"),
        "providers": providers_seen,
        "models": models_seen,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "stages": stages,
        "checklist": checklist,
        "checklist_summary": _checklist_summary(checklist),
        "agent_work": _planner_agent_work(steps),
    }
    run["checklist_matrix"] = _build_checklist_matrix(
        parent_id=ticket,
        label=task,
        stage_rows=stages,
        checklist_items=_matrix_check_items(checklist),
        run_state=run_state,
    )
    return run


def read_planner_runs(scope, jobs):
    """Read all planner runs (with stages & checklists) for the configured scope from Postgres."""
    if not scope:
        return []
    from planner import policy, trace

    jobs_by_ticket = {job["ticket"]: job for job in jobs}
    runs = []
    with trace.read_connection() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        repo_row = db.execute("SELECT repository FROM scopes WHERE id=%s", (scope,)).fetchone()
        if not repo_row or not repo_row["repository"]:
            return []
        grants = policy.resolve(db, scope, repo_row["repository"])
        policy.require(grants, "trace", "script")
        run_rows = db.execute("""
            SELECT id, request_id, revision, status, paused, approved_by, spec,
                   created_at::text AS created_at, updated_at::text AS updated_at
            FROM planner_runs WHERE scope=%s ORDER BY updated_at DESC LIMIT 200
        """, (scope,)).fetchall()
        # Single batched query for all steps across runs (eliminates N+1 per-run queries).
        run_ids = [row["id"] for row in run_rows]
        steps_by_run = {}
        if run_ids:
            all_steps = db.execute("""
                SELECT id, run_id, step, task_id, attempt, status, reason, details,
                       started_at::text AS started_at, finished_at::text AS finished_at
                FROM planner_steps WHERE run_id = ANY(%s) ORDER BY run_id, id
            """, (run_ids,)).fetchall()
            for step in all_steps:
                steps_by_run.setdefault(step["run_id"], []).append(step)
        for row in run_rows:
            linked = jobs_by_ticket.get(row["request_id"])
            run = project_planner_run(
                row,
                steps_by_run.get(row["id"], []),
                repository=repo_row["repository"],
                linked_job=linked,
            )
            runs.append(run)
    return runs


def project(jobs, events, *, planner_runs=None, agent_config=None):
    """Build the unified Runs Dashboard payload from SQLite jobs/events + optional Postgres planner runs."""
    runs = []
    for incoming in (planner_runs or []):
        run = dict(incoming)
        if "checklist_matrix" not in run:
            run["checklist_matrix"] = _build_checklist_matrix(
                parent_id=run.get("request_id") or run.get("ticket") or run.get("run_id"),
                label=run.get("task") or run.get("ticket") or "",
                stage_rows=run.get("stages") or [],
                checklist_items=_matrix_check_items(run.get("checklist") or []),
                run_state=run.get("state") or run.get("status"),
            )
        runs.append(run)

    represented = {
        (r.get("job_id"), r.get("revision", 1))
        for r in runs if r.get("job_id") is not None
    }

    events_by_job = {}
    for ev in events:
        events_by_job.setdefault(ev.get("job", ev.get("job_id")), []).append(ev)

    default_providers = sorted({v["provider"] for v in (agent_config or {}).values()})
    default_models = sorted({v["model"] for v in (agent_config or {}).values()})

    for job in jobs:
        job_id = job.get("id", job.get("job_id"))
        revision = job.get("revision", 1)
        if (job_id, revision) in represented:
            continue

        state = job.get("state", job.get("status", "pending"))
        job_row = dict(job)
        job_row["state"] = state

        job_events = [
            e for e in events_by_job.get(job_id, [])
            if e.get("revision") in (None, revision)
        ]
        run_id = next((e.get("run_id") for e in job_events if e.get("run_id")), f"job-{job_id}-r{revision}")
        stages = _sqlite_stages(job_row, job_events)
        checklist = _sqlite_checklist(job_row, job_events, agent_config=agent_config)

        checklist_matrix = _build_checklist_matrix(
            parent_id=f"REQ-{job_id}",
            label=job_row.get("task") or job_row.get("ticket") or "",
            stage_rows=stages,
            checklist_items=_matrix_check_items(checklist),
            run_state=state,
        )

        agent_work = [
            {
                "stage": e.get("stage") or "system",
                "agent": e.get("stage") or "system",
                "kind": e.get("kind") or "",
                "status": e.get("status") or "",
                "timestamp": datetime.fromtimestamp(e["created"]).isoformat() if isinstance(e.get("created"), (int, float)) else None,
            }
            for e in sorted(job_events, key=lambda item: item.get("id", 0))
        ]
        timestamps = [e["created"] for e in job_events if isinstance(e.get("created"), (int, float))]
        created_iso = datetime.fromtimestamp(min(timestamps)).isoformat() if timestamps else None
        updated_iso = datetime.fromtimestamp(max(timestamps)).isoformat() if timestamps else None

        from . import adlc_policy, parallel

        plan_obj = job_row.get("plan") or {}
        plan_files = list(plan_obj.get("files") or plan_obj.get("scope") or ([plan_obj["file"]] if plan_obj.get("file") else []))
        tier_info = adlc_policy.classify_story(
            job_row.get("task") or "",
            files=plan_files,
            explicit_tier=job_row.get("tier") or plan_obj.get("tier"),
        )
        conflict_info = parallel.analyze_branch_conflicts(job_row, jobs)

        runs.append({
            "source": "journal",
            "run_id": run_id,
            "job_id": job_id,
            "ticket": job_row.get("ticket") or f"REQ-{job_id}",
            "task": job_row.get("task") or "",
            "revision": revision,
            "attempt": job_row.get("attempt", 1),
            "repository": job_row.get("repository") or job_row.get("repo") or "",
            "state": state,
            "status": _job_overall_status(state),
            "tier": tier_info["tier"],
            "tier_name": tier_info["tier_name"],
            "model_size": tier_info["model_size"],
            "skills": tier_info["skills"],
            "branch_conflicts": conflict_info,
            "paused": False,
            "approved_by": None,
            "providers": default_providers,
            "models": default_models,
            "created_at": created_iso,
            "updated_at": updated_iso,
            "stages": stages,
            "checklist": checklist,
            "checklist_summary": _checklist_summary(checklist),
            "checklist_matrix": checklist_matrix,
            "agent_work": agent_work,
        })

    summary = {"total": len(runs), "running": 0, "waiting": 0, "passed": 0, "failed": 0, "paused": 0}
    for run in runs:
        st = run["status"]
        if st in summary:
            summary[st] += 1
    return {"summary": summary, "runs": runs}


def filter_and_paginate(projected, *, status=None, repo=None, provider=None, query=None, limit=50, offset=0):
    """Apply server-side filters and offset/limit pagination over a Runs Dashboard projection."""
    runs = list(projected.get("runs") or [])
    if status and status != "all":
        runs = [r for r in runs if r.get("status") == status]
    if repo:
        target_repo = repo.strip().lower()
        runs = [r for r in runs if (r.get("repository") or "").lower() == target_repo]
    if provider:
        target_prov = provider.strip().lower()
        runs = [r for r in runs if target_prov in (r.get("providers") or [])]
    if query:
        needle = query.strip().lower()
        runs = [
            r for r in runs if any(
                needle in str(val or "").lower()
                for val in (r.get("run_id"), r.get("ticket"), r.get("task"), r.get("repository"),
                            r.get("status"), *(r.get("models") or []), *(r.get("providers") or []))
            )
        ]
    total_filtered = len(runs)
    safe_limit = max(1, min(int(limit or 50), 200))
    safe_offset = max(0, int(offset or 0))
    page = runs[safe_offset:safe_offset + safe_limit]
    return {
        "summary": projected.get("summary") or {"total": 0, "running": 0, "waiting": 0, "passed": 0, "failed": 0, "paused": 0},
        "total_filtered": total_filtered,
        "limit": safe_limit,
        "offset": safe_offset,
        "has_more": (safe_offset + len(page)) < total_filtered,
        "runs": page,
    }
