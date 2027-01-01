"""Runs dashboard projection: aggregates all runs with stage and checklist statuses."""
from datetime import datetime

STAGES = ("Planner", "Plan Review", "Developer", "Code Review", "Tester", "Delivery")

_STAGE_MAP = {
    "preflight": "Planner", "recall": "Planner", "intake_review": "Planner", "prepare": "Planner",
    "context": "Planner", "repo_read": "Planner", "graphify_index": "Planner", "memory_read": "Planner",
    "triage": "Planner", "rewrite": "Planner", "research": "Planner", "draft": "Planner",
    "check_draft": "Planner", "validate": "Planner", "dispatch": "Planner", "handoff": "Planner",
    "handoff_review": "Plan Review", "clarify": "Plan Review", "approve": "Plan Review",
    "build": "Developer", "route_model": "Developer", "implement": "Developer",
    "compose_ui": "Developer", "compose_tests": "Developer", "check_ui": "Developer",
    "check_methods": "Developer", "method_feedback": "Developer", "integrate": "Developer",
    "sandbox": "Developer", "restore": "Developer", "merge_preview": "Developer",
    "review": "Code Review", "review_static": "Code Review", "review_runtime": "Code Review",
    "test_plan_review": "Code Review",
    "test_plan": "Tester", "test_acceptance": "Tester", "test_design": "Tester",
    "test_scenarios": "Tester", "test_wave": "Tester", "test_behavior": "Tester",
    "test_browser": "Tester", "browser_gate": "Tester", "security_scan": "Tester",
    "measure": "Tester", "hawkeye": "Tester",
    "publish": "Delivery", "watch": "Delivery", "recheck": "Delivery", "delivery": "Delivery",
}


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
    has_plan = bool(job.get("plan"))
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
            if has_plan:
                return "passed"
            return "failed" if failed else "pending"
        if name == "Plan Review":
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


def _sqlite_checklist(job, job_events):
    items = []
    plan = job.get("plan") or {}
    evidence = job.get("evidence") or {}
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
            status = "passed" if after_val else "failed"
            reason = "candidate_verified" if after_val else "candidate_failed"
        elif before_val is not None:
            status = "pending"
            reason = "baseline_recorded"
        else:
            status = "pending"
            reason = "not_run"
        items.append({"id": f"C{pos + 1:02d}", "label": name, "status": status, "role": "tester", "reason": reason})

    approved = (any(e.get("kind") == "approved" for e in job_events)
                or bool(evidence)
                or job["state"] in ("approved", "building", "review", "publish_pending", "publishing", "draft", "complete"))
    if not items:
        items.append({
            "id": "G01",
            "label": "Plan produced",
            "status": "passed" if plan else ("running" if job["state"] == "planning" else "pending"),
            "role": "planner",
            "reason": "plan_ready" if plan else job["state"],
        })
    items.append({
        "id": "G-PLAN",
        "label": "Human plan approval",
        "status": "passed" if approved else ("waiting" if job["state"] == "design" else "pending"),
        "role": "owner",
        "reason": "approved" if approved else "awaiting_approval",
    })
    items.append({
        "id": "G-DELIVERY",
        "label": "Draft PR / acceptance",
        "status": "passed" if job["state"] in ("complete", "draft") else (
            "waiting" if job["state"] == "review" else "pending"
        ),
        "role": "delivery",
        "reason": job["state"],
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
            steps = steps_by_run.get(row["id"], [])
            stages = _planner_stage_rows(steps)
            checklist = _planner_checklist(row.get("spec"), steps)
            providers_seen = sorted({
                (s.get("details") or {}).get("provider")
                for s in steps if (s.get("details") or {}).get("provider")
            })
            models_seen = sorted({
                (s.get("details") or {}).get("model")
                for s in steps if (s.get("details") or {}).get("model")
            })
            linked = jobs_by_ticket.get(row["request_id"])
            if row["paused"]:
                overall = "paused"
            elif row["status"] in ("approved", "complete", "passed", "merged"):
                overall = "passed"
            elif row["status"] in ("failed", "blocked", "stopped", "rejected"):
                overall = "failed"
            elif row["status"] in ("waiting", "draft", "clarify"):
                overall = "waiting"
            elif any(s["status"] == "running" for s in stages):
                overall = "running"
            elif any(s["status"] == "failed" for s in stages):
                overall = "failed"
            else:
                overall = row["status"] or "pending"
            runs.append({
                "source": "planner",
                "run_id": row["id"],
                "job_id": linked["id"] if linked else None,
                "ticket": row["request_id"],
                "task": (linked["task"] if linked else ((row.get("spec") or {}).get("request") or {}).get("task")
                         or row["request_id"]),
                "revision": row["revision"],
                "attempt": max((s["attempt"] for s in steps), default=1),
                "repository": repo_row["repository"],
                "state": row["status"],
                "status": overall,
                "paused": bool(row["paused"]),
                "approved_by": row["approved_by"],
                "providers": providers_seen,
                "models": models_seen,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "stages": stages,
                "checklist": checklist,
                "checklist_summary": _checklist_summary(checklist),
            })
    return runs


def project(jobs, events, *, planner_runs=None, agent_config=None):
    """Build the unified Runs Dashboard payload from SQLite jobs/events + optional Postgres planner runs."""
    runs = list(planner_runs or [])
    represented = {(r["job_id"], r["revision"]) for r in runs if r.get("job_id") is not None}

    events_by_job = {}
    for ev in events:
        events_by_job.setdefault(ev.get("job"), []).append(ev)

    default_providers = sorted({v["provider"] for v in (agent_config or {}).values()})
    default_models = sorted({v["model"] for v in (agent_config or {}).values()})

    for job in jobs:
        if (job["id"], job["revision"]) in represented:
            continue
        job_events = [e for e in events_by_job.get(job["id"], []) if e.get("revision") in (None, job["revision"])]
        run_id = next((e.get("run_id") for e in job_events if e.get("run_id")), f"job-{job['id']}-r{job['revision']}")
        stages = _sqlite_stages(job, job_events)
        checklist = _sqlite_checklist(job, job_events)
        timestamps = [e["created"] for e in job_events if isinstance(e.get("created"), (int, float))]
        created_iso = datetime.fromtimestamp(min(timestamps)).isoformat() if timestamps else None
        updated_iso = datetime.fromtimestamp(max(timestamps)).isoformat() if timestamps else None
        runs.append({
            "source": "journal",
            "run_id": run_id,
            "job_id": job["id"],
            "ticket": job["ticket"],
            "task": job["task"],
            "revision": job["revision"],
            "attempt": job["attempt"],
            "repository": job.get("repository") or "",
            "state": job["state"],
            "status": _job_overall_status(job["state"]),
            "paused": False,
            "approved_by": None,
            "providers": default_providers,
            "models": default_models,
            "created_at": created_iso,
            "updated_at": updated_iso,
            "stages": stages,
            "checklist": checklist,
            "checklist_summary": _checklist_summary(checklist),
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
