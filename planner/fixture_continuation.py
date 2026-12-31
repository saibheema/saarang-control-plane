"""Read-only verification of scoped runtime recovery evidence.

This is a prerequisite, not an executor, grant, approval command or alternate
runtime selection path. Ordinary build and delivery gates remain authoritative.
"""

from . import checklist, policy, trace


def reviewed_runtime(db, run_id, handoff, checkpoint, *, original, installed, review_step):
    """Resolve one independently reviewed successor for this exact checkpoint."""
    bound = checklist.load(db, run_id, handoff)
    if bound is None or original == installed:
        raise PermissionError("Recovery requires a sealed checklist and distinct runtime pins")
    task = handoff["task"]
    saved = db.execute("SELECT payload,digest FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                       (run_id, task)).fetchone()
    if (not saved or saved["digest"] != checkpoint or policy.digest(saved["payload"]) != checkpoint
            or saved["payload"].get("runtime_pin") != original
            or saved["payload"]["receipt"]["passed"] is not True
            or saved["payload"]["receipt"]["candidate"] != policy.digest(saved["payload"]["edits"])):
        raise PermissionError("Missing or changed recovery checkpoint")
    candidate = saved["payload"]["receipt"]["candidate"]
    # These input records are digests of independently verified executable
    # manifests supplied by the host, never paths or instructions to execute.
    pins = (original, installed, checkpoint, candidate)
    if any(not isinstance(pin, str) or len(pin) != 64 or set(pin) - set("0123456789abcdef") for pin in pins):
        raise PermissionError("Malformed recovery digest")
    expected = policy.digest(["runtime-review-v1", run_id, task, bound["plan"],
                              bound["id"], policy.digest(handoff), *pins])
    predecessor = saved["payload"]["receipt"].get("independent_acceptance", {})
    step_id = predecessor.get("step_id")
    if type(step_id) is not int or type(review_step) is not int or step_id >= review_step:
        raise PermissionError("Recovery review must follow the exact acceptance")
    executed = trace.finished_evidence(db, run_id, step_id, "test_acceptance", task, "tester")
    if (executed["status"] != "passed" or executed["details"].get("gate") != "developer"
            or executed["payload"].get("candidate") != candidate
            or not predecessor.get("results_digest")
            or executed["payload"].get("results_digest") != predecessor["results_digest"]):
        raise PermissionError("Recovery requires the original passed acceptance")
    event = trace.finished_evidence(db, run_id, review_step, "review_runtime", task, "reviewer")
    if event["status"] != "passed" or event["payload"].get("review_inputs_digest") != expected:
        raise PermissionError("Recovery review does not match the successor scope")
    return {"candidate": candidate, "original_runtime": original, "reviewed_runtime": installed,
            "review_event": event["digest"], "checkpoint": checkpoint}
