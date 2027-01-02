"""Journal metadata. A revision keeps the same correlation ID across retries."""
import hashlib
import json

STAGES = {
    "filed": ("intake", "accepted"),
    "revised": ("intake", "revised"),
    "Linear import": ("intake", "accepted"),
    "planning": ("planner", "running"),
    "graphify_index": ("planner", "passed"),
    "design": ("approval", "waiting"),
    "approved": ("approval", "approved"),
    "building": ("developer", "running"),
    "review": ("approval", "waiting"),
    "draft": ("delivery", "draft"),
    "complete": ("delivery", "complete"),
    "publish_pending": ("delivery", "queued"),
    "publishing": ("delivery", "running"),
    "release_waiting": ("delivery", "waiting"),
    "publication_pending": ("delivery", "waiting"),
    "blocked": ("planner", "blocked"),
    "failed": ("developer", "failed"),
    "interrupted": ("worker", "interrupted"),
    "held": ("approval", "held"),
    "rejected": ("approval", "rejected"),
    "queued": ("worker", "queued"),
    "superseded": ("worker", "superseded"),
}


def metadata(job, kind, detail):
    stage, status = STAGES.get(kind, ("worker", kind))
    if kind == "verification check":
        passed = detail["passed"]
        stage, status = "tester", "running" if passed is None else "passed" if passed else "failed"
    elif kind == "model call":
        stage, status = ("planner" if detail["phase"] == "planning" else "developer"), "started"
    elif kind.startswith(("CI ", "draft ", "branch ", "publication ")):
        stage = "delivery"
    elif kind.startswith("Linear "):
        stage = "intake"
    if not job:
        return (None, None, None, "runner", kind)
    revision = job["revision"]
    key = json.dumps([job["ticket"], revision]).encode()
    return (hashlib.sha256(key).hexdigest(), revision, job["attempt"], stage, status)
