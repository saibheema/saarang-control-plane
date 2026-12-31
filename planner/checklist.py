"""Stable checklist references for new sealed plans; no change to pass criteria."""

from .policy import digest


def seal(run_id, revision, execution, acceptance):
    identifier = digest(["checklist-v1", run_id, revision])
    assigned = {}
    for wave in execution["waves"]:
        for handoff in wave["handoffs"]:
            for check in handoff["checks"]:
                key = check["id"]
                if key in assigned:
                    raise PermissionError("Duplicate checklist assignment")
                assigned[key] = {"task": handoff["task"], "handoff": digest(handoff),
                                 "parent": digest([identifier, key])}
    expected = [check["id"] for check in acceptance]
    if len(expected) != len(assigned) or set(expected) != assigned.keys():
        raise PermissionError("Incomplete checklist assignment")
    return {"version": 1, "id": identifier, "parents": assigned}


def load(db, run_id, handoff):
    row = db.execute("SELECT revision,spec,spec_hash,approved_by FROM planner_runs WHERE id=%s",
                     (run_id,)).fetchone()
    spec = row["spec"] or {}
    execution = spec.get("execution", {})
    pin = execution.get("checklist")
    if pin is None:
        return None  # Legacy evidence remains legacy.
    if (not row["approved_by"] or row["spec_hash"] != digest(spec)
            or row["revision"] != spec["request"]["revision"]
            or pin != seal(run_id, row["revision"], execution, spec["acceptance"])):
        raise PermissionError("Invalid sealed checklist")
    parents = {key: item["parent"] for key, item in pin["parents"].items()
               if item["task"] == handoff["task"] and item["handoff"] == digest(handoff)}
    if set(parents) != {c["id"] for c in handoff["checks"]}:
        raise PermissionError("Checklist handoff drift")
    return {"id": pin["id"], "parents": parents, "plan": row["spec_hash"]}


def mark(bound, cases, suite):
    """Bind the exact suite; IDs survive an expectation edit but proof does not."""
    children = {}
    covered = set()
    for case in cases:
        key, name = case["check_id"], case["name"]
        parent = bound["parents"].get(key)
        child = digest([parent, name])
        if not parent or child in children:
            raise PermissionError("Unknown or duplicate checklist child")
        children[child] = {"parent": parent, "case_digest": digest(case)}
        covered.add(key)
    if covered != set(bound["parents"]):
        raise PermissionError("Incomplete checklist cases")
    return {"id": bound["id"], "plan": bound["plan"], "suite": suite, "children": children}


def review_entry(lane, handoff, bound, before, after, *, flagged=None, retained=(), reopened=(), accepted=()):
    """Disclosure-safe item ledger: approved expectations, not raw reviewer/model prose."""
    flagged = flagged or {}
    parent_ids = bound["parents"] if bound else {}
    rows = []
    for check in handoff["checks"]:
        key = check["id"]
        row = {"check": key, "parent": parent_ids.get(key), "owner": {
            "test_design": "tester", "code": "developer"}[lane]}
        if key in flagged:
            row.update(disposition="flagged", reason=flagged[key], requested=check["expect"])
        elif key in reopened:
            row.update(disposition="reopened", reason="shared_or_unproven_dependency")
        elif key in retained:
            row.update(disposition="unchanged", reason="exact_prior_artifact")
        elif key in accepted:
            row.update(disposition="reviewed", reason="independent_verdict")
        else:
            row.update(disposition="pending", reason="no_item_signoff")
        rows.append(row)
    return {"version": 1, "lane": lane, "task": handoff["task"],
            "plan": bound["plan"] if bound else None, "before": before, "after": after, "items": rows}
