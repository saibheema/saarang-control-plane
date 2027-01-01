"""Host-owned immutable requirements before a sealed checklist exists."""
import json
from typing import Annotated, Literal

from pydantic import Field
from psycopg.types.json import Jsonb

from . import policy, spec, tools

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
MAX_BYTES = 128 * 1024


class HostRequirement(spec.Record):
    id: spec.Text
    covers: spec.Refs
    procedure: list[spec.Detail] = Field(min_length=1, max_length=20)
    from_checks: list[spec.Text] = Field(default_factory=list, max_length=50)


class Requirements(spec.Record):
    version: Literal[1]
    reference: spec.NativeDraft
    host: list[HostRequirement] = Field(max_length=20)


class Reference(spec.Record):
    version: Literal[1]
    id: Hash
    digest: Hash


def binding(scope, job):
    return scope, job["id"], job["revision"]


def lock(db, scope, job):
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
               (policy.digest(["requirements-intake-v1", *binding(scope, job)]),))


def validate_payload(payload, paths):
    if len(json.dumps(payload.model_dump(mode="json"), separators=(",", ":")).encode()) > MAX_BYTES:
        raise ValueError("Requirements exceed 128 KiB")
    draft = payload.reference
    for rows in (draft.requirements, draft.acceptance, draft.tasks, payload.host):
        if len({row.id for row in rows}) != len(rows):
            raise ValueError("Duplicate requirements identity")
    requirements = {row.id for row in draft.requirements}
    ordinary = {row.id for row in draft.acceptance}
    migrated = [key for row in payload.host for key in row.from_checks]
    if (len(migrated) != len(set(migrated)) or ordinary.intersection(migrated)
            or any(row.id in ordinary or not set(row.covers) <= requirements for row in payload.host)):
        raise ValueError("Invalid required host coverage")
    if any(check.test_file not in paths for check in draft.acceptance) or any(
            not set(task.files + task.read_files) <= paths for task in draft.tasks):
        raise PermissionError("Requirements reference a path outside the authorized repository scope")


def _ref(scope, job, source, document):
    digest = policy.digest(document)
    return Reference(version=1, id=policy.digest([1, *binding(scope, job), policy.digest(job), source, digest]),
                     digest=digest)


def _text(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _text(item)
    elif isinstance(value, list):
        for item in value:
            yield from _text(item)


def register(db, scope, job, raw):
    from saarang.project import read_json

    if len(raw) > MAX_BYTES:
        raise ValueError("Requirements exceed 128 KiB")
    payload = Requirements.model_validate(read_json(raw.decode("utf-8")))
    grants = policy.resolve(db, scope, job["repository"])
    policy.require(grants, "flow", "script")
    settings = policy.require(grants, "repo_read", "tool")
    if set(settings) != {"local", "commit"} or settings["local"] is not True:
        raise PermissionError("Requirements registration needs a pinned local source")
    validate_payload(payload, set(grants["paths"]))
    document = payload.model_dump(mode="json")
    if tools.intake_findings(policy.require(grants, "intake_guard", "script"), job["title"],
                             ". ".join(_text(document))):
        raise ValueError("Requirements must pass the existing intake guard")
    source = settings["commit"]
    ref = _ref(scope, job, source, document)
    with db.transaction():
        lock(db, scope, job)
        prior, _ = resolve(db, scope, job, source=source)
        if prior:
            if ref != prior:
                raise PermissionError("Requirements are immutable for this intake revision")
            return prior
        if db.execute("SELECT 1 FROM planner_runs WHERE scope=%s AND request_id=%s AND revision=%s",
                      binding(scope, job)).fetchone():
            raise PermissionError("Cannot attach requirements after planning starts")
        db.execute("""INSERT INTO intake_requirements
            (scope, request_id, revision, intake_digest, source, id, digest, document)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                   (*binding(scope, job), policy.digest(job), source, ref.id, ref.digest, Jsonb(document)))
    return ref


def resolve(db, scope, job, *, source, expected=None):
    row = db.execute("""SELECT id,digest,source,intake_digest,document FROM intake_requirements
                        WHERE scope=%s AND request_id=%s AND revision=%s""", binding(scope, job)).fetchone()
    if not row and expected is None:
        return None, None
    if not row or row["source"] != source or row["intake_digest"] != policy.digest(job):
        raise PermissionError("Missing or stale requirements reference")
    ref = _ref(scope, job, source, row["document"])
    if (row["id"] != ref.id or row["digest"] != ref.digest
            or expected is not None and Reference.model_validate(expected) != ref):
        raise PermissionError("Foreign or changed requirements reference")
    return ref, Requirements.model_validate(row["document"])


def obligations(payload):
    """Reference data, not scope/approval; the current plan still passes normal validators."""
    draft = payload.reference.model_dump(mode="json")
    return {key: draft[key] for key in ("goal", "actors", "exclusions", "requirements",
                                       "acceptance", "tasks", "scenarios", "test_boundary")} | {
        "host": [row.model_dump(mode="json") for row in payload.host]}


def verify(draft, payload):
    original = payload.reference.model_dump(mode="json")
    for key in ("requirements", "acceptance", "tasks"):
        required = original[key]
        actual = draft[key]
        # Requirement source citations may be refreshed; ID and business text may not.
        if key == "requirements":
            required, actual = ([{k: row[k] for k in ("id", "statement")} for row in rows]
                                for rows in (required, actual))
        if sorted(required, key=lambda row: row["id"]) != sorted(actual, key=lambda row: row["id"]):
            raise ValueError("Persisted " + key + " obligations changed")

    for key in ("goal", "actors", "exclusions", "scenarios", "test_boundary"):
        if draft[key] != original[key]:
            raise ValueError("Persisted " + key + " obligations changed")


def verify_plan(db, scope, job, plan):
    ref, payload = resolve(db, scope, job, source=plan["commit"], expected=plan.get("intake_requirements"))
    if ref:
        if ref.model_dump() != plan.get("intake_requirements"):
            raise PermissionError("Sealed plan lacks requirements reference")
        verify(plan, payload)
        if plan.get("required_host_acceptance") != obligations(payload)["host"]:
            raise PermissionError("Sealed host requirements changed")
