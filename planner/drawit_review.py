"""Optional architecture evidence scoped to a durable reviewer decision."""
import json
import logging
from copy import deepcopy

from . import policy, trace


_LIMIT = 524288
_LOG = logging.getLogger(__name__)


def _bounded(value):
    if len(json.dumps(value, allow_nan=False)) > _LIMIT:
        raise ValueError("Diagram exceeds storage limit")
    return value


def _binding(db, run_id, task, step_id, candidate, reviewer):
    row = db.execute("""SELECT r.revision,s.attempt FROM planner_runs r
        JOIN planner_steps s ON s.run_id=r.id WHERE r.id=%s AND s.id=%s
        AND s.task_id=%s AND s.step='review'""", (run_id, step_id, task)).fetchone()
    return {"run_id": run_id, "revision": row["revision"], "attempt": row["attempt"],
            "candidate": candidate, "task": task, "reviewer": reviewer, "review_id": step_id}


def _store(step, binding, record):
    artifact = _bounded({"binding": binding, "record": record})
    digest = policy.digest(artifact)
    step.details.update(drawit=artifact, drawit_digest=digest)


def capture(db, run_id, task, step, source, edits, reviewer, *, blocked=False):
    try:
        from saarang import drawit

        if not drawit.enabled():
            return
        with db.transaction():
            binding = _binding(db, run_id, task, step.step_id, policy.digest(edits), reviewer)
        if binding["candidate"] != step.details["candidate"]:
            return
        try:
            arguments = {key: value for key, value in binding.items() if key != "review_id"}
            record = drawit.review(deepcopy(source), deepcopy(edits),
                                   evidence="review:" + str(step.step_id), **arguments)
            if record.get("status") not in ("pending", "failed"):
                raise ValueError("Invalid review artifact")
            if blocked and record["status"] == "pending":
                record = drawit._failed(drawit._record_metadata(record), sources=record["sources"],
                                        diff_digest=record["diff_digest"], refs=record["refs"])
            _store(step, binding, record)
        except Exception:
            _LOG.warning("Diagram review failed")
            _store(step, binding, {"status": "failed"})
    except Exception:
        _LOG.warning("Diagram capture failed")
        return


def _read(db, binding, step_id, qa=False):
    name, role = ("test_drawit", "tester") if qa else ("review", "reviewer")
    row = trace.finished_evidence(db, binding["run_id"], step_id, name, binding["task"], role)
    details, event = row["details"], row["payload"]
    artifact = _bounded(details["drawit"])
    if (artifact["binding"] != binding or policy.digest(artifact) != event["drawit_digest"]
            or details["drawit_digest"] != event["drawit_digest"]
            or event["candidate"] != binding["candidate"] or details["candidate"] != binding["candidate"]
            or (not qa and (event["model"] != binding["reviewer"] or details["model"] != event["model"]))):
        raise ValueError("Invalid diagram reference")
    record = artifact["record"]
    if any(record.get(key, binding[key]) != binding[key]
           for key in ("run_id", "revision", "attempt", "candidate", "task", "reviewer")):
        raise ValueError("Invalid diagram scope")
    if qa:
        if details.get("review_id") != binding["review_id"]:
            raise ValueError("Invalid diagram review reference")
        if (row["status"], record["status"]) not in (("passed", "ready"), ("failed", "failed")):
            raise ValueError("Invalid diagram validation")
    elif row["status"] not in ("passed", "blocked") or record["status"] not in ("pending", "failed"):
        raise ValueError("Invalid diagram review")
    return row, record


def _validation(db, binding):
    return db.execute("""SELECT id FROM planner_steps WHERE run_id=%s AND task_id=%s
        AND step='test_drawit' AND details->>'review_id'=%s ORDER BY id DESC LIMIT 2""",
        (binding["run_id"], binding["task"], str(binding["review_id"]))).fetchall()


def verify(db, run_id, grants, task, files, edits, review):
    try:
        from saarang import drawit

        if not drawit.enabled():
            return
        policy.require(grants, "qa_read", "tool")
        task_id, review_id = task["task"], review["impact"]["step_id"]
        with db.transaction():
            latest = db.execute("""SELECT id FROM planner_steps WHERE run_id=%s AND task_id=%s
                AND step='review' ORDER BY id DESC LIMIT 1 FOR UPDATE""", (run_id, task_id)).fetchone()
            if not latest or latest["id"] != review_id:
                return
            candidate = policy.digest(edits)
            if review.get("candidate") != candidate:
                raise ValueError("Diagram candidate mismatch")
            binding = _binding(db, run_id, task_id, review_id, candidate, review["model"])
            row, record = _read(db, binding, binding["review_id"])
            if (row["status"] != "passed" or row["details"]["impact_review"] != review["impact"]
                    or record["status"] != "pending" or _validation(db, binding)):
                return
            source = {path: files[path] for path in task["read_paths"]}
            arguments = {key: binding[key] for key in ("run_id", "revision", "attempt", "candidate")}
            with trace.Trace(db, run_id).step("test_drawit", task_id=task_id, review_id=review_id,
                                              candidate=binding["candidate"]) as step:
                sealed = {**binding, "reference": row["payload"]["drawit_digest"]}
                try:
                    result = drawit.qa(deepcopy(record), deepcopy(source), deepcopy(edits), **arguments)
                    if result.get("status") == "failed":
                        public = drawit.public(result)
                        if not public.get("refs") or public["refs"] != record["refs"]:
                            raise ValueError("Invalid diagram failure evidence")
                        _store(step, sealed, result)
                        step.finish("failed", "drawit_validation")
                    elif result.get("status") == "ready" and result.get("svg"):
                        _store(step, sealed, result)
                    else:
                        raise ValueError("Diagram validation failed")
                except Exception:
                    _LOG.warning("Diagram validation failed")
                    _store(step, sealed, {"status": "failed"})
                    step.finish("failed", "drawit_validation")
    except Exception:
        _LOG.warning("Diagram verification failed")
        return


def project(db, run, steps):
    from saarang import drawit

    tasks = {}
    remaining = 2 * _LIMIT
    ordered = sorted(steps, key=lambda item: item["id"], reverse=True)
    development = {}
    for step in ordered:
        if step["run_id"] == run["id"] and step["task_id"] and step["step"] in ("implement", "sandbox"):
            development.setdefault(step["task_id"], step)
    for step in ordered:
        if step["step"] != "review" or step["run_id"] != run["id"] or not step["task_id"]:
            continue
        task, details = step["task_id"], step["details"]
        latest = task not in tasks
        if latest:
            if len(tasks) >= 32:
                continue
            tasks[task] = {"task": task, "current": None, "history": []}
        group = tasks[task]
        if len(group["history"]) >= 4:
            continue
        candidate = details.get("candidate")
        if not isinstance(candidate, str) or not candidate:
            continue
        proposal = development.get(task)
        latest = bool(latest and proposal and proposal["step"] == "sandbox"
                      and proposal["id"] < step["id"] and proposal["status"] in ("passed", "failed")
                      and isinstance(proposal.get("details"), dict)
                      and proposal["details"].get("candidate") == candidate)
        if not details.get("drawit_digest") or remaining <= 0:
            continue
        try:
            with db.transaction():
                binding = _binding(db, run["id"], task, step["id"], candidate, details["model"])
                if binding["revision"] != run["revision"] or binding["attempt"] != step["attempt"]:
                    continue
                row, record = _read(db, binding, step["id"])
                if (details["drawit_digest"] != row["payload"]["drawit_digest"]
                        or ("drawit" in details and policy.digest(details["drawit"]) != details["drawit_digest"])):
                    continue
                review_record = record
                try:
                    checks = _validation(db, binding)
                    if checks:
                        if len(checks) != 1 or row["status"] != "passed" or record["status"] != "pending":
                            raise ValueError("Invalid diagram validation reference")
                        sealed = {**binding, "reference": row["payload"]["drawit_digest"]}
                        _, record = _read(db, sealed, checks[0]["id"], qa=True)
                    public = drawit.public(record)
                    if not isinstance(public, dict) or public.get("status") != record["status"]:
                        raise ValueError("Invalid public diagram status")
                    if checks:
                        metadata = drawit.public(review_record)
                        if (metadata.get("status") != "pending" or not public.get("refs")
                                or any(public.get(key) != value for key, value in metadata.items()
                                       if key != "status")):
                            raise ValueError("Invalid diagram validation reference")
                    if record["status"] == "ready" and not public.get("svg"):
                        raise ValueError("Incomplete diagram validation")
                except Exception:
                    _LOG.warning("Diagram validation unavailable")
                    public = {"status": "failed"}
                if row["status"] == "blocked":
                    public = {**public, "status": "failed"}
                if public["status"] == "failed":
                    try:
                        metadata = drawit.public(review_record)
                        if isinstance(metadata, dict) and metadata.get("status") == review_record["status"]:
                            public = {**metadata, **public}
                    except Exception:
                        _LOG.warning("Diagram metadata unavailable")
                    created = public.get("created")
                    if type(created) not in (int, float) or not 0 < created < float("inf"):
                        from datetime import datetime

                        timestamp = step.get("finished_at") or step.get("started_at")
                        try:
                            if isinstance(timestamp, str):
                                timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                            created = timestamp.timestamp() if isinstance(timestamp, datetime) else 0.0
                        except (ValueError, OverflowError, OSError):
                            created = 0.0
                    public = {"sources": [], **public, "created": created,
                              "digest": row["payload"]["drawit_digest"],
                              "evidence": "review:" + str(binding["review_id"]),
                              "reason": public.get("reason") or "Diagram validation failed"}
                public = dict(public)
                public.pop("spec", None)
                if public["status"] != "ready":
                    public.pop("svg", None)
                item = {**public, **binding}
                size = len(json.dumps(item, allow_nan=False))
                if size > min(remaining, _LIMIT):
                    continue
                remaining -= size
                if latest:
                    group["current"] = item
                else:
                    group["history"].append(item)
        except Exception:
            _LOG.warning("Diagram projection validation failed")
            continue
    has_evidence = any(group["current"] or group["history"] for group in tasks.values())
    approved = set()
    if run.get("request_id") and run.get("approved_by"):
        approved = {item["id"] for item in (run.get("spec") or {}).get("tasks") or []
                    if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]}
    if not has_evidence and (len(approved) < 2 or not drawit.enabled()):
        return {"tasks": []}
    tasks = {task: group for task, group in tasks.items()
             if group["current"] or group["history"]}
    for step in ordered:
        if len(tasks) >= 32:
            break
        task = step.get("task_id")
        if (step["run_id"] == run["id"] and step.get("request_id", run.get("request_id")) == run.get("request_id")
                and task in approved and task not in tasks):
            tasks[task] = {"task": task, "current": None, "history": []}
    if not has_evidence and len(tasks) < 2:
        return {"tasks": []}
    return {"tasks": list(tasks.values())}
