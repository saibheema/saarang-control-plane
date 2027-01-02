"""Shared SQLite journal helpers and exceptions for Saarang Store."""
import hashlib
import json
import re
import sqlite3
import time

from . import audit, project


def approval(job, generation=None):
    values = [job["id"], job["nonce"], job["ticket"], job["revision"], job["attempt"], job["task"],
              job["state"], job["plan"], job["evidence"]]
    if job["ticket"].startswith(("linear:", "story:")):
        values.append(generation)
    return digest(values)


class Conflict(ValueError):
    """The action no longer matches the current job or machine."""

def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))

def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()

def event(db, job, kind, detail=None):
    row = db.execute("SELECT ticket,revision,attempt FROM jobs WHERE id=?", (job,)).fetchone() if job else None
    context = audit.metadata(row, kind, detail)
    db.execute("""INSERT INTO events(job,created,kind,detail,run_id,revision,attempt,stage,status)
                  VALUES (?,?,?,?,?,?,?,?,?)""", (job, time.time(), kind, encode(detail), *context))

def event_cursor(row):
    # A reused numeric ID in a restored or replacement journal must not match by accident.
    return f"{row['id']}:{digest(dict(row))}" if row else "0"

def event_detail(text):
    try:
        return project.read_json(text)
    except (ValueError, RecursionError, project.PlanningError):
        return {"error": "Unreadable journal event"}

def event_fields(text):
    data = event_detail(text)
    return data if isinstance(data, dict) else {"error": "Unreadable journal event"}

def check_story_review(db, row):
    """Check the latest build, allowing only explicit handbacks and resumes after review."""
    for item in db.execute("SELECT kind,detail FROM events WHERE job=? AND kind IN ('review','building') "
                           "ORDER BY id DESC", (row["id"],)):
        if item["kind"] == "building":
            break
        detail = event_detail(item["detail"])
        if (isinstance(detail, dict) and detail.get("action") in ("handback", "resume")
                and set(detail) == {"action", "approval"}):
            continue
        if item["detail"] == row["evidence"]:
            return
        break
    raise Conflict("The candidate differs from its recorded review")

def can_continue_draft(intent):
    return bool(intent and type(intent["app_id"]) is int and intent["app_id"] > 0
                and isinstance(intent["head"], str) and re.fullmatch("[0-9a-f]{40}", intent["head"])
                and intent["pr_sent"] in (0, 2, 3))

def story_export_digest(db, row, patch):
    """Bind the exact patch, completed job and acceptance event without the live power generation."""
    check_story_review(db, row)
    receipt = db.execute("SELECT detail FROM events WHERE job=? AND kind='complete' ORDER BY id DESC",
                         (row["id"],)).fetchone()
    detail = event_detail(receipt["detail"]) if receipt else {}
    if (not isinstance(detail, dict) or set(detail) != {"action", "approval"}
            or detail["action"] not in ("accept_story", "release_story") or not isinstance(detail["approval"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", detail["approval"])):
        raise Conflict("Missing story acceptance")
    repository = db.execute("SELECT repository FROM stories WHERE job=?", (row["id"],)).fetchone()
    return digest([approval(row), repository["repository"], detail, patch])

def find(db, job_id):
    if type(job_id) is not int or not 1 <= job_id < 2**63:
        raise Conflict("Invalid job identifier")
    job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job is None:
        raise Conflict("Unknown job")
    return job

def database_timeout():
    deadline = project.recovery_deadline.get()
    timeout = min(5, deadline - time.monotonic()) if deadline is not None else 5
    if timeout <= 0:
        raise sqlite3.OperationalError("Database recovery deadline reached")
    return timeout
