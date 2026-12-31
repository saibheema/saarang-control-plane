"""Host-only, read-only provenance and typed corrections for a rejected draft."""
import hashlib
import re
import unicodedata
from pathlib import Path
from dataclasses import dataclass

from langgraph.checkpoint.postgres import PostgresSaver
from pydantic import Field
from typing import Annotated, Literal

from . import policy, spec, trace

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Predecessor(spec.Record):
    catalog: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    run: Hash
    checkpoint: str = Field(pattern=r"^[a-f0-9-]{36}$")
    draft: Hash


class Target(spec.Record):
    scope: spec.Text
    repository: spec.Text
    ticket: spec.Text
    revision: int = Field(ge=2)
    source: str = Field(pattern=r"^[a-f0-9]{40}$")
    profiles: dict[str, Hash]


class Change(spec.Record):
    finding: int = Field(ge=1)
    path: list[str | int] = Field(min_length=1, max_length=3)
    before: Hash
    after: object
    result: Hash


class Disposition(spec.Record):
    finding: int = Field(ge=1)
    original: Hash
    disposition: Literal["proposed_correction"] = "proposed_correction"
    resolution: spec.Detail


class ReviewedWalkthrough(spec.Record):
    id: spec.Text
    origin: spec.Text = Field(alias="from")
    required: Literal[True]
    assigned_to_ordinary_qa: Literal[False]
    covers: spec.Refs
    bind: spec.Refs
    procedure: list[spec.Detail] = Field(min_length=1, max_length=20)
    verdicts: dict[Literal["PASS", "FAIL", "NOT TESTED"], spec.Detail]


class HostCheck(spec.Record):
    id: spec.Text
    covers: spec.Refs
    procedure: list[spec.Detail] = Field(min_length=1, max_length=20)
    from_checks: spec.Refs
    reviewed_walkthrough: ReviewedWalkthrough | None = None


class Packet(spec.Record):
    version: Literal[1]
    predecessor: Predecessor
    target: Target
    corrected: Hash
    dispositions: list[Disposition] = Field(min_length=1, max_length=100)
    changes: list[Change] = Field(min_length=1, max_length=250)
    host_checks: list[HostCheck] = Field(max_length=50)


MAX_GENERATIONS = 2

ROLES = ("planner", "developer", "reviewer", "tester", "delivery")
EDITABLE = {
    "acceptance": {"covers", "given", "when", "expect", "test_file", "test_case"},
    "tasks": {"steps", "checks"},
    "scenarios": {"flow", "expected", "checks"},
}


def profiles(db, scope, repository):
    return {role: policy.digest(policy.resolve(db, scope, repository, agent=role)) for role in ROLES}


def permissions(resolved):
    return {"scopes": resolved["scopes"], "paths": resolved["paths"], "images": resolved["images"],
            "grants": {name: (row["kind"], row["settings"] if name != "repo_read" else None)
                       for name, row in resolved["grants"].items() if row["enabled"]}}


def require(condition, reason):
    if not condition:
        raise PermissionError(reason)


def target_field(draft, path, after):
    if path == ("test_boundary",):
        return draft, "test_boundary"
    if len(path) == 2 and path[0] == "acceptance" and after is None:
        indices = [i for i, check in enumerate(draft["acceptance"]) if check["id"] == path[1]]
        require(len(indices) == 1, "Missing or ambiguous acceptance")
        return draft["acceptance"], indices[0]
    require(len(path) == 3 and path[0] in EDITABLE and path[2] in EDITABLE[path[0]],
            "Field outside ordinary draft repair")
    section, key, field = path
    if section == "scenarios":
        require(type(key) is int and 0 <= key < len(draft[section]), "Unknown scenario")
        return draft[section][key], field
    rows = [row for row in draft[section] if row["id"] == key]
    require(len(rows) == 1, "Missing or ambiguous repair target")
    return rows[0], field


def inline_targets(draft, review):
    """Scope native inline correction to AC text or a decision citation."""
    targets = []
    seen = set()
    for finding in review.targets:
        path = tuple(finding.path)
        if path in seen or not 1 <= finding.finding <= len(review.findings):
            raise ValueError("Duplicate or unbound plan repair field")
        seen.add(path)
        inline_field(draft, path)
        targets.append(finding.model_dump())
    if {t["finding"] for t in targets} != set(range(1, len(review.findings) + 1)):
        raise ValueError("Every plan finding needs a scoped field")
    return targets


def inline_field(draft, path):
    section, key, field = path
    if section == "acceptance" and field in ("given", "when", "expect"):
        items = [row for row in draft[section] if row["id"] == key]
    elif section == "decisions" and type(key) is int and 0 <= key < len(draft[section]) and field == "source":
        items = [draft[section][key]]
    else:
        raise ValueError("Field outside inline plan correction")
    if len(items) != 1:
        raise ValueError("Missing or ambiguous inline plan field")
    return items[0], field


def inline_delta(prior, proposed, targets):
    import copy

    expected = copy.deepcopy(prior)
    for target in targets:
        before, key = inline_field(expected, target["path"])
        after, _ = inline_field(proposed, target["path"])
        if before[key] == after[key]:
            raise ValueError("Flagged plan field is unchanged")
        before[key] = after[key]
    if expected != proposed:
        raise ValueError("Unflagged draft fields changed")


def corrected_draft(original, packet, findings, *, locked=(), retained_hosts=()):
    import copy

    expected = {i: policy.digest(text) for i, text in enumerate(findings, 1)}
    dispositions = {item.finding: item.original for item in packet.dispositions}
    require(dispositions == expected and len(dispositions) == len(packet.dispositions)
            and {edit.finding for edit in packet.changes} == set(expected),
            "Require one exact disposition and corrections for every original finding")
    draft = copy.deepcopy(original)
    seen = {tuple(path) for path in locked}
    removed = {}
    differences = []
    for edit in packet.changes:
        path = tuple(edit.path)
        require(not any(path[:len(old)] == old or old[:len(path)] == path for old in seen),
                "Duplicate, overlapping or previously resolved repair field")
        seen.add(path)
        row, key = target_field(draft, path, edit.after)
        require(policy.digest(row[key]) == edit.before and policy.digest(edit.after) == edit.result,
                "Changed repair preimage or result")
        require(edit.before != edit.result, "Repair field is unchanged")
        differences.append({**edit.model_dump(), "previous": copy.deepcopy(row[key])})
        if isinstance(row, list):
            removed[path[1]] = row.pop(key)
        else:
            row[key] = edit.after
    transfers = [(key,item) for item in packet.host_checks for key in item.from_checks]
    host = dict(transfers)
    require(set(host) == removed.keys() and len(host) == len(transfers)
            and len({item.id for item in packet.host_checks}) == len(packet.host_checks)
            and not {item.id for item in packet.host_checks}.intersection(h["id"] for h in retained_hosts),
            "Every removed acceptance must be retained in the required host lane")
    retained = {row["id"] for row in draft["acceptance"]}
    for key, item in host.items():
        require(set(removed[key]["covers"]) <= set(item.covers)
                and set(item.covers) <= {r["id"] for r in draft["requirements"]}
                and item.id not in retained, "Host lane lost or collided with acceptance coverage")
        walk = item.reviewed_walkthrough
        if walk:
            require(walk.id == item.id and walk.origin in item.from_checks and walk.covers == item.covers
                    and walk.procedure == item.procedure and walk.verdicts.keys() == {"PASS", "FAIL", "NOT TESTED"},
                    "Reviewed walkthrough differs from the host obligation")
    checked = spec.NativeDraft.model_validate(draft).model_dump(mode="json")
    require(policy.digest(checked) != policy.digest(original), "Corrected draft is unchanged")
    require(policy.digest(checked) == packet.corrected, "Corrected draft digest mismatch")
    return checked, differences


@dataclass(frozen=True)
class Repair:
    packet: Packet
    draft: dict
    original_inputs: dict
    findings: list[str]
    origin_source: str
    differences: list[dict]
    inherited: dict | None = None

    @property
    def pin(self):
        return policy.digest([self.packet.model_dump(mode="json", by_alias=True), hashlib.sha256(Path(__file__).read_bytes()).hexdigest()])

    def host_checks(self):
        prior = {edit["path"][1]: edit["previous"] for edit in self.differences
                 if len(edit["path"]) == 2 and edit["path"][0] == "acceptance"}
        inherited = self.inherited["host_checks"] if self.inherited else []
        return [*inherited, *[{**item.model_dump(by_alias=True, exclude_none=True),
                               "original_checks": [prior[key] for key in item.from_checks]}
                              for item in self.packet.host_checks]]

    def lineage(self):
        """Pre-review facts sealed into the native reviewer event and terminal checkpoint."""
        prior = self.inherited or {}
        return {"generation": prior.get("generation", 0) + 1, "pin": self.pin,
                "source": self.packet.target.source, "profiles": self.packet.target.profiles,
                "draft": self.packet.corrected, "finding_digests": [policy.digest(f) for f in self.findings],
                "tokens": sorted({*prior.get("tokens", []), *(finding_token(f) for f in self.findings)}),
                "locked": [*prior.get("locked", []), *(d["path"] for d in self.differences)],
                "reviewed_resolutions": prior.get("reviewed_resolutions", []),
                "host_checks": self.host_checks()}

    def check_current(self, db, scope, job):
        target = self.packet.target
        require(profiles(db, scope, job["repository"]) == target.profiles,
                "Repair profiles changed before handoff or seal")

    def review_audit(self, review):
        """Show exact field-level decisions without exporting model prose or edit bytes."""
        resolutions = {item.finding: item.status for item in review.resolutions}
        items = []
        for change in self.differences:
            number = change["finding"]
            path = change["path"]
            key = policy.digest(self.findings[number - 1])
            items.append({"finding": key, "field": path, "before": change["before"], "after": change["result"],
                          "owner": "planner", "disposition": resolutions.get(key, "pending"),
                          "reason": "independent_finding", "requested": "Verify the corrected field against its approved scope."})
        return {"version": 1, "lane": "plan", "before": self.packet.predecessor.draft,
                "after": self.packet.corrected, "prior_run": self.packet.predecessor.run,
                "prior_revision": self.packet.target.revision - 1, "items": items,
                "retained_fields": (self.inherited or {}).get("locked", []),
                "retained_reviewed": {row["finding"]: resolutions.get(row["finding"], "pending")
                                      for row in (self.inherited or {}).get("reviewed_resolutions", [])}}

    def context(self):
        packet = self.packet
        return {"predecessor": packet.predecessor.model_dump(), "predecessor_source": self.origin_source,
                "target": packet.target.model_dump(), "corrected": packet.corrected,
                "findings": self.findings, "dispositions": [d.model_dump() for d in packet.dispositions],
                "changes": self.differences,
                "required_host_checks": self.host_checks(),
                "generation": self.lineage()["generation"],
                "retained_resolutions": (self.inherited or {}).get("reviewed_resolutions", []),
                "retained_fields": (self.inherited or {}).get("locked", []),
                "historical_input_keys": sorted(set(self.original_inputs) - {"title", "description"})}


def finding_token(text):
    words = re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold())
    return policy.digest(words)


def next_rejection(review, lineage):
    """Only concrete new findings with all earlier items explicitly resolved may continue."""
    expected = {*lineage["finding_digests"], *(r["finding"] for r in lineage["reviewed_resolutions"])}
    keys = [item.finding for item in review.resolutions]
    if len(keys) != len(expected) or set(keys) != expected:
        return "invalid_repair_review"
    unresolved = any(item.status != "resolved" for item in review.resolutions)
    if review.status == "pass":
        return "draft_repair_no_progress" if unresolved or review.findings else None
    tokens = [finding_token(finding) for finding in review.findings]
    if review.status in ("repair", "clarify") and set(tokens).intersection(lineage["tokens"]):
        return "draft_repair_no_progress"
    if review.status != "repair":
        return None
    if unresolved or not tokens or len(set(tokens)) != len(tokens):
        return "draft_repair_no_progress"
    if lineage["generation"] >= MAX_GENERATIONS:
        return "draft_repair_followup_limit"
    return "unresolved_draft_repair"


def load(db, path, scope, job, request):
    from saarang.project import read_json

    with path.open("rb") as stream:
        raw = stream.read(512001)
    require(len(raw) <= 512000, "Draft repair packet is too large")
    packet = Packet.model_validate(read_json(raw.decode("utf-8")))
    predecessor, target = packet.predecessor, packet.target
    require(not request.skill and not request.layer and not request.github_issue,
            "Repair is limited to ordinary local planning")
    require((target.scope, target.repository, target.ticket, target.revision)
            == (scope, job["repository"], job["id"], job["revision"]), "Foreign repair target")
    current = {role: policy.resolve(db, scope, job["repository"], agent=role) for role in ROLES}
    grants = current["planner"]
    require(policy.require(grants, "repo_read", "tool") == {"local": True, "commit": target.source}
            and profiles(db, scope, job["repository"]) == target.profiles,
            "Repair source/profile pin changed")
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.execute("SELECT set_config('search_path', quote_ident(%s), true)", (predecessor.catalog,))
        require(db.execute("SELECT current_schema() AS name").fetchone()["name"] == predecessor.catalog,
                "Predecessor catalog is unavailable")
        old = db.execute("""SELECT r.* FROM planner_runs r JOIN scopes s ON s.id=r.scope
                           WHERE r.id=%s AND r.scope=%s AND r.request_id=%s AND r.revision=%s
                           AND s.repository=%s AND r.mode='plan'""",
                         (predecessor.run, scope, job["id"], job["revision"] - 1, job["repository"])).fetchone()
        require(old and not old["paused"] and old["approved_by"] is None and old["spec_hash"] is None
                and old["spec"] is None, "Missing, foreign or approved predecessor")
        previous = {role: policy.resolve(db, scope, job["repository"], agent=role) for role in ROLES}
        old_read = policy.require(previous["planner"], "repo_read", "tool")
        require(old_read.get("local") is True and set(old_read) == {"commit", "local"}
                and policy.digest(previous["planner"]) == old["policy_hash"]
                and all(permissions(current[role]) == permissions(previous[role]) for role in ROLES),
                "Repair cannot change authorized paths, role tools or images")
        saved = PostgresSaver(db).get_tuple({"configurable": {"thread_id": predecessor.run, "checkpoint_ns": ""}})
        require(saved and saved.config["configurable"]["checkpoint_id"] == predecessor.checkpoint,
                "Stale predecessor checkpoint")
        state = saved.checkpoint["channel_values"]
        result = state.get("result", {})
        findings = result.get("findings")
        reason = result.get("reason")
        require(result.get("status") == "blocked" and reason in ("review_repair_limit", "unresolved_draft_repair")
                and findings and all(isinstance(item, str) for item in findings),
                "Require eligible terminal independent review findings")
        require(len({finding_token(f) for f in findings}) == len(findings),
                "Repeated predecessor findings are not an eligible repair")
        original = spec.NativeDraft.model_validate(state["draft"]).model_dump(mode="json")
        require(policy.digest(original) == predecessor.draft, "Rejected draft changed")
        inputs = state["inputs"]
        require(all(inputs.get(k) == job[k] for k in ("title", "description")),
                "Repair cannot change intake requirements")
        pair = db.execute("""SELECT id,step,status,reason,details FROM planner_steps WHERE run_id=%s
                              ORDER BY id DESC LIMIT 2""", (predecessor.run,)).fetchall()
        # In this journal a model step is opened after its enclosing handoff step.
        require(len(pair) == 2 and pair[0]["step"] == "model" and pair[0]["status"] == "passed"
                and pair[0]["details"].get("capability") == "handoff_review"
                and pair[1]["step"] == "handoff_review" and pair[1]["status"] == "blocked"
                and pair[1]["reason"] == reason, "Missing terminal review trace")
        review = trace.finished_evidence(db, predecessor.run, pair[0]["id"], "model", None, "planner")
        trace.finished_evidence(db, predecessor.run, pair[1]["id"], "handoff_review", None, "planner")
        turn = review["payload"].get("turn", {})
        reply = turn.get("reply", {})
        require(reply.get("status") == "repair" and reply.get("findings") == findings
                and review["payload"].get("capability") == "handoff_review"
                and review["payload"].get("reply_digest") == policy.digest(reply),
                "Independent findings changed")
        details = pair[0]["details"]
        previous_job = {**job, "revision": old["revision"]}
        original_key = [scope, previous_job, request.model_dump(), old["policy_hash"],
                        details.get("model"), details.get("provider"), None]
        identity = policy.digest(original_key)
        inherited = None
        if reason == "unresolved_draft_repair":
            lineage = state.get("repair_lineage")
            require(turn.get("schema") == "RepairReview" and lineage
                    and review["payload"].get("review_inputs_digest") == policy.digest(lineage)
                    and lineage["draft"] == predecessor.draft
                    and lineage["source"] == target.source and lineage["profiles"] == target.profiles,
                    "Missing or changed reviewed repair lineage")
            verdict = spec.RepairReview.model_validate(reply)
            require(next_rejection(verdict, lineage) == reason, "Follow-up made no review progress")
            identity = policy.digest([identity, lineage["pin"]])
            inherited = {**lineage, "reviewed_resolutions": [
                *lineage["reviewed_resolutions"], *[item.model_dump() for item in verdict.resolutions]]}
        else:
            require(turn.get("schema") == "Review" and spec.Review.model_validate(reply).findings == findings,
                    "Independent findings changed")
        require(identity == predecessor.run, "Repair cannot change the predecessor request")
        require(old_read["commit"] == state["graph"]["commit"], "Predecessor source pin changed")
        retained = inherited or {}
        repaired, differences = corrected_draft(original, packet, findings, locked=retained.get("locked", ()),
                                                retained_hosts=retained.get("host_checks", ()))
    return Repair(packet, repaired, inputs, findings, state["graph"]["commit"], differences, inherited)


def host_review(plan, run, candidate):
    """No generic trusted host receipt producer is installed; never promote missing proof."""
    return [{"id": item["id"], "status": "NOT TESTED", "run": run,
             "revision": plan["request"]["revision"], "candidate": candidate, "plan": policy.digest(plan),
             "source": plan["commit"], "reason": "Independent host acceptance has no verified receipt",
             "owner": "Human Review"} for item in plan.get("required_host_acceptance", [])]
