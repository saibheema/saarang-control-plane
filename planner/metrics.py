"""Compute run metrics from recorded outcomes, without pricing assumptions."""
from datetime import datetime


def summarize(steps, timeline, verified, total, approved):
    split = {(s.get("task_id"), s["details"].get("attempt_number")) for s in steps
             if s["step"] in ("compose_ui", "compose_tests")}
    calls = [s["details"] for s in steps
             if s["step"] in ("model", "compose_ui", "compose_tests", "review", "test_design",
                              "test_plan", "test_plan_review")
             or (s["step"] == "implement" and (s.get("task_id"), s["details"].get("attempt_number")) not in split)]
    usage = [c.get("usage") for c in calls]

    def tokens(field):
        if not usage or any(not item or field not in item for item in usage):
            return None
        return sum(item[field] for item in usage)

    attempted = {s["task_id"] for s in steps if s["step"] == "implement"}
    interventions = sum(s["step"] in ("approve", "clarify") and s["status"] == "passed" for s in steps)
    interventions += sum(e["stage"] == "control" or e["status"] == "approved" for e in timeline)
    elapsed = None
    if timeline:
        first = datetime.fromisoformat(timeline[0]["timestamp"])
        last = datetime.fromisoformat(timeline[-1]["timestamp"])
        elapsed = round((last-first).total_seconds()*1000)
    return {"tasks": total, "attempted": len(attempted), "completed": len(verified),
            "verified": len(verified), "success_rate": len(verified)/len(attempted) if attempted else None,
            "elapsed_ms": elapsed, "calls": len(calls), "input_tokens": tokens("input_tokens"),
            "output_tokens": tokens("output_tokens"), "cost": None, "interventions": interventions,
            "models": sorted({c["model"] for c in calls if "model" in c}), "approved": approved}


def report(db, run_id, steps, timeline):
    from . import policy

    run = db.execute("SELECT spec,approved_by FROM planner_runs WHERE id=%s", (run_id,)).fetchone()
    spec = run["spec"] or {}
    waves = spec.get("execution", {}).get("waves", [])
    verified = set()
    integrated = {s["details"].get("receipts_digest") for s in steps
                  if s["step"] == "integrate" and s["status"] == "passed"}
    executions = {s["id"]: s["details"] for s in steps if s["step"] == "test_acceptance" and s["status"] == "passed"}
    for row in db.execute("SELECT wave,receipts FROM build_waves WHERE run_id=%s ORDER BY wave", (run_id,)):
        if not row["receipts"] or policy.digest(row["receipts"]) not in integrated:
            break
        qa = row["receipts"][-1]
        evidence = [item["independent_acceptance"] for item in row["receipts"][:-1]]
        evidence.extend(qa["independent_acceptance"])
        if any(executions.get(item["step_id"], {}).get("results") != item["results"] for item in evidence):
            break
        if qa.get("passed") is True and qa.get("security", {}).get("passed") is True:
            for handoff in waves[row["wave"]-1]["handoffs"]:
                required = {item["id"] for item in handoff["checks"]}
                if required <= set(qa.get("acceptance_ids", [])):
                    verified.add(handoff["task"])
    metrics = summarize(steps, timeline, verified, len(spec.get("task_order", [])), bool(run["approved_by"]))
    if spec.get("hawkeye_script"):
        from . import hawkeye
        try:
            hawkeye.require(db, run_id)
        except (ValueError, PermissionError):
            metrics.update(verified=0, success_rate=0 if metrics["attempted"] else None, hawkeye="waiting")
    return metrics
