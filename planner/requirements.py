"""Host-owned immutable requirements before a sealed checklist exists."""
import json
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter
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


class FixturePrecondition(spec.Record):
    check_id: spec.Text
    field: Literal["given"]
    kind: Literal["fixture_precondition"]


class ProposedRequirements(Requirements):
    version: Literal[2]
    proposal_fields: list[FixturePrecondition] = Field(min_length=1, max_length=30)


DOCUMENT = TypeAdapter(Requirements | ProposedRequirements)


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
    declared = [row.check_id for row in getattr(payload, "proposal_fields", ())]
    if len(declared) != len(set(declared)) or not set(declared) <= ordinary:
        raise ValueError("Duplicate or unknown fixture proposal")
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
    payload = DOCUMENT.validate_python(read_json(raw.decode("utf-8")))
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
    return ref, DOCUMENT.validate_python(row["document"])


def obligations(payload):
    """Reference data, not scope/approval; the current plan still passes normal validators."""
    draft = payload.reference.model_dump(mode="json")
    return {key: draft[key] for key in ("goal", "actors", "exclusions", "requirements",
                                       "acceptance", "tasks", "scenarios", "test_boundary")} | {
        "host": [row.model_dump(mode="json") for row in payload.host]}


def verify(draft, payload, *, fixture_changes=()):
    original = payload.reference.model_dump(mode="json")
    by_id = {row["id"]: row for row in original["acceptance"]}
    for change in fixture_changes:
        by_id[change["path"][1]]["given"] = change["value"]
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


def eligible(payload, targets):
    declared = {("acceptance", item.check_id, item.field) for item in payload.proposal_fields}
    return bool(targets) and all(tuple(item["path"]) in declared for item in targets)


def review_pin(run_id, reference, draft_digest):
    return policy.digest(["fixture-proposal-review-v1", run_id, reference, draft_digest])


def proposal_chain(db, run_id, reference, payload, stage):
    """Reopen exact same-run events, never trust a model or checkpoint to authorize its own delta."""
    from .draft_repair import inline_delta, inline_targets
    from .trace import finished_evidence

    if not isinstance(payload, ProposedRequirements) or stage not in ("flagged", "corrected", "accepted"):
        raise PermissionError("Expected an opted-in fixture proposal and a known review stage")
    steps = ["specs", "handoff_review"]
    if stage != "flagged":
        steps.append("specs")
    if stage == "accepted":
        steps.append("handoff_review")
    if stage != "accepted" and not db.execute(
            "SELECT 1 FROM planner_runs WHERE id=%s AND spec_hash IS NULL AND approved_by IS NULL",
            (run_id,)).fetchone():
        raise PermissionError("Fixture corrections require a pre-approval run")
    rows = list(reversed(db.execute("""SELECT id,details->>'capability' AS capability FROM planner_steps
        WHERE run_id=%s AND step='model' AND details->>'capability' IN ('specs','handoff_review')
        ORDER BY id DESC LIMIT %s""", (run_id, len(steps))).fetchall()))
    if [row["capability"] for row in rows] != steps:
        raise PermissionError("Missing or stale fixture review lineage")

    def reopen(index, schema):
        number = rows[index]["id"]
        evidence = finished_evidence(db, run_id, number, "model", None, "planner")
        event = evidence["payload"]
        turn = event.get("turn", {})
        if (evidence["status"] != "passed" or turn.get("schema") != schema.__name__
                or event.get("reply_digest") != policy.digest(turn.get("reply"))
                or evidence["details"].get("reply_digest") != event["reply_digest"]
                or event.get("capability") != steps[index]):
            raise PermissionError("Unverified fixture review event")
        return schema.model_validate(turn["reply"]), event

    def review(index, draft, status):
        verdict, event = reopen(index, spec.ProposalReview)
        if (verdict.status != status or verdict.disposition != "fixture_only"
                or verdict.reviewed_draft != policy.digest(draft)
                or event.get("review_inputs_digest") != review_pin(run_id, reference, verdict.reviewed_draft)):
            raise PermissionError("Independent review did not attest this exact fixture draft")
        return verdict

    original = reopen(0, spec.NativeDraft)[0].model_dump(mode="json")
    verify(original, payload)
    flagged = review(1, original, "repair")
    targets = inline_targets(original, flagged)
    if not flagged.findings or not eligible(payload, targets):
        raise PermissionError("Review targets require an owner decision")
    if stage == "flagged":
        return original, targets

    corrected = reopen(2, spec.NativeDraft)[0].model_dump(mode="json")
    inline_delta(original, corrected, targets)
    before = {item["id"]: item["given"] for item in original["acceptance"]}
    after = {item["id"]: item["given"] for item in corrected["acceptance"]}
    changes = [{"path": target["path"], "before": policy.digest(before[target["path"][1]]),
                "after": policy.digest(after[target["path"][1]]), "value": after[target["path"][1]],
                "finding": policy.digest(flagged.findings[target["finding"] - 1])} for target in targets]
    verify(corrected, payload, fixture_changes=changes)
    if stage != "accepted":
        return corrected, changes

    accepted = review(3, corrected, "pass")
    if accepted.findings or accepted.targets:
        raise PermissionError("Fixture correction still has open findings")
    lineage = {"version": 1, "steps": [row["id"] for row in rows],
               "before": policy.digest(original), "after": policy.digest(corrected),
               "changes": [{k: v for k, v in item.items() if k != "value"} for item in changes]}
    return corrected, lineage


def verify_plan(db, scope, job, plan, *, run_id=None):
    ref, payload = resolve(db, scope, job, source=plan["commit"], expected=plan.get("intake_requirements"))
    lineage = plan.get("fixture_proposal")
    if not ref:
        if lineage is not None:
            raise PermissionError("Fixture lineage has no filed reference")
        return
    if ref.model_dump() != plan.get("intake_requirements"):
        raise PermissionError("Sealed plan lacks requirements reference")
    if lineage is None:
        verify(plan, payload)
    else:
        if not isinstance(payload, ProposedRequirements) or not run_id:
            raise PermissionError("Fixture lineage requires an opted-in run")
        row = db.execute("""SELECT scope,request_id,revision,spec_hash FROM planner_runs WHERE id=%s""",
                         (run_id,)).fetchone()
        if (not row or (row["scope"], row["request_id"], row["revision"]) != binding(scope, job)
                or row["spec_hash"] not in (None, policy.digest(plan))):
            raise PermissionError("Fixture lineage is outside the current plan")
        draft, verified = proposal_chain(db, run_id, ref.model_dump(), payload, "accepted")
        if verified != lineage or any(plan.get(key) != value for key, value in draft.items()):
            raise PermissionError("Sealed fixture draft or lineage differs from independent review")
    if plan.get("required_host_acceptance") != obligations(payload)["host"]:
        raise PermissionError("Sealed host requirements changed")
