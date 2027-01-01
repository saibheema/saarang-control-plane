"""Independent acceptance checks in disposable Docker workspaces."""
import ast
import hashlib
import json
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, field_validator
from saarang import audit, project

from . import checklist, evidence, native_evidence
from . import developer, policy, tools, versions
from .assertions import has_assertion
from .memory import Memory, model_reply
from .trace import Trace


class AcceptanceCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    check_id: str
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    driver: Literal["python", "serializer", "download", "reject", "graphify_http", "graphify_browser"]
    inputs: dict[str, JsonValue]
    expected: JsonValue
    exact: bool = False
    absent: list[str] = Field(default_factory=list, max_length=24)
    absent_or_null: list[str] = Field(default_factory=list, max_length=24)
    forbidden_text: list[str] = Field(default_factory=list, max_length=40)
    defect: str = Field(min_length=8, max_length=300)
    wrong_output: JsonValue


class AcceptancePlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cases: list[AcceptanceCase] = Field(min_length=1, max_length=80)


class FixtureFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    check_id: str
    case: str | None = None
    issue: Literal["incorrect_expectation", "missing_variant", "wrong_driver", "unexecutable", "other"]
    reason: str = Field(min_length=10, max_length=500)


class AcceptanceReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["pass", "block"]
    checks: list[str]
    findings: list[FixtureFinding | str] = Field(max_length=10)
    accepted: list[str] = Field(default_factory=list, max_length=100)


def fixture_flags(review, cases, handoff):
    assigned = {check["id"] for check in handoff["checks"]}
    authored = {case["name"]: case["check_id"] for case in cases}
    targets, seen = {}, set()
    for finding in review.findings:
        # Older single-check runs are unambiguous. Do not guess from prose on multi-check tasks.
        if isinstance(finding, str):
            if len(assigned) != 1:
                raise ValueError("Fixture findings require the exact approved check ID")
            key, name, issue = next(iter(assigned)), None, "reviewed_fixture_defect"
        else:
            key, name, issue = finding.check_id, finding.case, finding.issue
        if key not in assigned or (name is not None and authored.get(name) != key):
            raise ValueError("Fixture finding is outside the authored check or case")
        if (key,name) in seen or (key in targets and (name is None or None in targets[key]["cases"])):
            raise ValueError("Duplicate or overlapping fixture findings")
        seen.add((key,name))
        targets.setdefault(key, {"cases": [], "issue": issue})["cases"].append(name)
    if (len(set(review.accepted)) != len(review.accepted)
            or not set(review.accepted) <= assigned - targets.keys()):
        raise ValueError("Fixture sign-off conflicts with flagged scope")
    return targets


def fixture_correction(previous, revised, targets, *, ordered=False):
    def encode(case):
        return json.dumps(case, separators=(",", ":"), allow_nan=False) if ordered else policy.digest(case)

    def editable(case):
        selection = targets.get(case["check_id"])
        return selection and (None in selection["cases"] or case["name"] in selection["cases"])

    old = {case["name"]: case for case in previous}
    new = {case["name"]: case for case in revised}
    if (len(old) != len(previous) or len(new) != len(revised) or not old.keys() <= new.keys()
            or [c["name"] for c in revised if c["name"] in old] != list(old)):
        raise ValueError("Fixture correction must preserve exact existing identities and order")
    changed = set()
    for name, case in new.items():
        original = old.get(name)
        # A new variant is allowed only against an explicit whole-check finding.
        if original is None:
            if case["check_id"] not in targets or None not in targets[case["check_id"]]["cases"]:
                raise ValueError("Fixture correction added an unflagged case")
            changed.add(case["check_id"])
        elif encode(original) != encode(case):
            if original["check_id"] != case["check_id"] or not editable(original):
                raise ValueError("Fixture correction changed an unflagged case")
            changed.add(case["check_id"])
    if changed != set(targets) or any(
            name is not None and encode(old[name]) == encode(new[name])
            for item in targets.values() for name in item["cases"]):
        raise ValueError("Fixture correction did not change each flagged item")


def fixture_audit(bound, cases, suite):
    if not bound:
        return []
    return [{"check": row["check_id"], "name": row["name"],
             "parent": bound["parents"][row["check_id"]],
             "child": policy.digest([bound["parents"][row["check_id"]], row["name"]]),
             "case_digest": policy.digest(row), "suite": suite} for row in cases]


def accepts(case, actual):
    if case.absent and (not isinstance(actual, dict) or any(k in actual for k in case.absent)):
        return False
    if case.absent_or_null:
        if not isinstance(actual, dict) or any(actual.get(k) is not None for k in case.absent_or_null):
            return False
        actual = {k: v for k, v in actual.items() if k not in case.absent_or_null}
    if case.forbidden_text and contains_marker(actual, case.forbidden_text):
        return False
    if case.driver == "python" or case.exact:
        return policy.digest(actual) == policy.digest(case.expected)
    return matches_fields(actual, case.expected)


def contains_marker(value, markers):
    if isinstance(value, str):
        return any(marker in value for marker in markers)
    if isinstance(value, dict):
        return any(contains_marker(k, markers) or contains_marker(v, markers) for k, v in value.items())
    return isinstance(value, list) and any(contains_marker(item, markers) for item in value)


def journal_stages():
    # Planner timeline stages are a separate vocabulary; e.g. journal review is approval/waiting.
    return {stage for stage, _ in audit.STAGES.values()} | {"tester"}


def validate_download_journal(case):
    job = case.inputs["jobs"][0]
    valid = journal_stages()
    for event in case.inputs["events"]:
        if not isinstance(event, dict):
            raise ValueError(f"Download fixture {case.name} requires journal objects")
        if event.get("job") == job.get("id") and event.get("revision") == job.get("revision"):
            if event.get("stage") not in valid:
                raise ValueError(f"Download fixture {case.name} requires a journal stage from journal_stages")


def acceptance_target(case, browser):
    """Identify the public consumer used by an existing isolated fixture driver."""
    if case.driver == "python":
        return case.inputs["module"].replace(".", "/") + ".py"
    if browser == "job_export":
        return "saarang/ui/app.js"
    raise PermissionError("No approved browser consumer for this acceptance driver")


def validate_acceptance(plan, handoff, browser, *, with_host_coverage=False):
    """Only inert fixtures for approved public interfaces are allowed in the independent suite."""
    checks = {c["id"] for c in handoff["checks"]}
    if (len(checks) != len(handoff["checks"]) or {c.check_id for c in plan.cases} != checks
            or len({c.name for c in plan.cases}) != len(plan.cases)):
        raise ValueError("Require distinct fixtures covering every assigned check")
    limit = 256000 if with_host_coverage else 128000
    if len(json.dumps(plan.model_dump(), allow_nan=False).encode()) > limit:
        raise ValueError("Acceptance fixtures exceed the size limit")
    from . import graphify_observer, graphify_view
    if browser == graphify_view.PROFILE:
        named = {check["id"]:check for check in handoff["checks"]}
        if not graphify_view.ASSETS <= set(handoff["read_paths"]):
            raise PermissionError("Missing approved Graphify assets")
        for case in plan.cases:
            graphify_observer.validate(named[case.check_id], case, browser)
            if not case.defect.strip() or accepts(case, case.wrong_output):
                raise ValueError("Graphify fixture accepts its negative control")
        return
    if any(case.driver.startswith("graphify_") for case in plan.cases):
        raise PermissionError("Graphify cannot substitute for another acceptance driver")
    test_paths = {c["test_file"] for c in handoff["checks"]}
    for case in plan.cases:
        inputs = case.inputs
        omitted = case.absent + case.absent_or_null
        if omitted and (case.driver not in ("serializer", "download") or not isinstance(case.expected, dict)
                        or set(omitted).intersection(case.expected) or len(set(omitted)) != len(omitted)):
            raise ValueError("Only omitted document fields can be listed as absent")
        if case.forbidden_text and (case.driver not in ("serializer", "download", "reject")
                                    or not all(case.forbidden_text) or contains_marker(case.expected, case.forbidden_text)):
            raise ValueError("Use nonempty privacy markers outside the expected result")
        if case.driver == "python":
            if set(inputs) != {"module", "function", "args", "kwargs"}:
                raise ValueError("Require a public Python call with arguments")
            module, name = inputs["module"], inputs["function"]
            if (not isinstance(module, str) or not isinstance(name, str)
                    or not all(part.isidentifier() for part in module.split("."))
                    or not name.isidentifier() or name.startswith("_")
                    or acceptance_target(case, browser) not in set(handoff["read_paths"]) - test_paths
                    or not isinstance(inputs["args"], list) or not isinstance(inputs["kwargs"], dict)):
                raise ValueError("Invalid Python acceptance interface")
        else:
            if acceptance_target(case, browser) not in handoff["read_paths"]:
                raise PermissionError("Unapproved browser or serializer driver")
            if "store_fixture" in inputs:
                if (case.driver != "serializer" or set(inputs) != {"store_fixture"}
                        or inputs["store_fixture"] not in ("filed", "review")):
                    raise ValueError("Store input must select only filed or review for the serializer")
                required = {"saarang/store.py", "saarang/fixture.py"}
                if not required <= set(handoff["read_paths"]) - set(handoff["write_paths"]):
                    raise PermissionError("Store fixture requires pinned read-only dependencies")
            elif (not isinstance(inputs.get("jobs"), list) or not inputs["jobs"] or
                    not isinstance(inputs["jobs"][0], dict) or not isinstance(inputs.get("events"), list)):
                raise ValueError("Require a synthetic snapshot with jobs and events")
            if case.driver == "download" and with_host_coverage:
                validate_download_journal(case)
            if not isinstance(case.expected, dict) or not case.expected:
                raise ValueError("Require concrete observable fields")
            if case.driver == "reject":
                expected = {"alerts": 1, "downloads": 0}
                if "export_job_index" in inputs:
                    expected["selected"] = True
                if case.expected != expected:
                    raise ValueError("Require the selected Job, exactly one alert and no download")
                index = inputs.get("export_job_index", 0)
                if type(index) is not int or not 0 <= index < len(inputs["jobs"]):
                    raise ValueError("Require a valid browser fixture selection index")
                if with_host_coverage and (
                        not case.forbidden_text or not all(
                            contains_marker(inputs, [marker]) for marker in case.forbidden_text)):
                    raise ValueError(f"Reject fixture {case.name} must forbid a marker from its input")
            if case.driver in ("download", "reject") and "saarang/ui/index.html" not in handoff["read_paths"]:
                raise PermissionError("Browser fixture requires the approved page")
            if not isinstance(case.wrong_output, dict):
                raise ValueError("Require a synthetic incorrect document or rejection observation")
        if not case.defect.strip() or accepts(case, case.wrong_output):
            raise ValueError("Independent fixture accepts its negative control: " + case.name)


def export_contract():
    """Share the planned wire format, never a candidate's output, with design, review and implementation."""
    job = dict(id=41, revision=2, attempt=1, state="complete", ticket="story:example",
               story=True, executor="repository", task="Example task", approval=None,
               plan={"commit": "a"*40, "branch": "main", "files": ["saarang/ui/app.js"],
                     "scope": ["saarang/ui/app.js"], "expected_checks": ["left", "right"]},
               evidence={"candidate": "c"*64, "base": "b"*40, "suite": "d"*64,
                         "before": {"exit": 1, "checks": {"left": False, "right": True}},
                         "after": {"exit": 0, "checks": {"left": True, "right": True}}})
    build = dict(id=7, job=41, revision=2, attempt=1, run_id="a"*64, created=1700000007,
                 kind="building", stage="developer", status="running", detail={})
    check = dict(build, id=8, created=1700000008, kind="verification check", stage="tester", status="failed",
                 detail=dict(build=7, revision=2, attempt=1, phase="baseline", case="left", passed=False))
    entry = dict(request_id=job["ticket"], revision=2, run_id="b"*64, stage="test_plan",
                 status="passed", attempt=1, timestamp="2026-01-01 00:00:00+00")
    return {
        "journal_stages": sorted(journal_stages()),
        "journal_examples": {kind: {"stage": stage, "status": status}
                             for kind, (stage, status) in audit.STAGES.items()},
        "snapshot_example": dict(mode="off", runner=True, generation=1, desktop=True, sample="Example",
                                 repository="owner/project", pending_creations=[], linear_retries=[],
                                 jobs=[job], events=[check, build], planner_timelines={"41": [entry]}),
        "output_fields": {
            "job_id": "job.id", "revision": "job.revision", "run_id": "matching journal run_id",
            "outcome": "job.state", "requirements": ["job_id", "revision"],
            "events": ["id", "stage", "status", "created", "attempt"],
            "approvals": ["id", "kind", "action"], "planned_checks": "zero-based numeric positions",
            "verification_history": ["position", "attempt", "build", "phase", "passed"],
            "evidence": {"candidate": "digest", "base": "digest", "suite": "digest",
                         "before": {"exit": "integer", "checks": "boolean array"},
                         "after": {"exit": "integer", "checks": "boolean array"}},
            "planner": {"run_id": "independent ID", "timeline": ["stage", "status", "attempt", "timestamp"]}},
        "rules": [
            "Use the first job for the fixture driver. Include complete display fields on each event.",
            "requirements is an object. events, approvals, verification_history and planner.timeline are "
            "arrays of objects with the indicated keys. Do not export arbitrary labels or map keys.",
            "Sort by numeric event id. Pair approved/approve and complete/accept_story using detail.action.",
            "For verification check use detail.case identity within revision, attempt, build and phase. "
            "Position follows first occurrence in that group. Preserve null starts and true/false verdicts.",
            "Preserve ordered boolean arrays or map values independently for before and after. "
            "Fixture plans can have four checks and five recorded verdicts. Never infer evidence.base from plan.commit.",
            "Use planner_stages for valid stages. Match request_id to ticket and revision, order by timestamp. "
            "Omit planner for invalid identity or unsafe planner stage/status. Do not substitute invented values. "
            "Missing evidence can be omitted or null.",
        ],
        "driver_observations": {
            "download": "Real Chromium opens the Job timeline, asserts exactly one Export JSON button, clicks it "
                        "and parses exactly one download. The driver fails on page errors, alerts or side effects.",
            "protected_browser_gate": "Separately from model fixtures, the host always exercises completed and held "
                                      "jobs and invalid first planner identity in Chromium. On the completed job it "
                                      "clicks Download patch and compares the actual downloaded bytes with a local response.",
            "reject": "Expected counts are 1 alert and 0 downloads. forbidden_text is checked against raw alerts before redaction. "
                      "An explicit inputs.export_job_index selects that card by its unique task label. The driver checks "
                      "the Job heading before export and returns selected:true only for the intended card; if selection "
                      "is wrong, it returns selected:false with zero alerts and downloads without clicking export.",
            "serializer": "The host checks the entire source snapshot for mutation including array order. "
                          "Only a thrown rejection produces the driver's {error:true} observation. "
                          "Returning an error document fails.",
            "store_inputs": "Use serializer inputs {store_fixture:'filed'} for the extra queued attempt-zero "
                            "boundary and {store_fixture:'review'} for the A03 actual offline Store. The driver "
                            "files fixture.TASK, and for review advances, approves and advances again. "
                            "Both select job 1 revision 1. Host coverage_store cases compare actual Store identity, "
                            "event tuples, outcome and approvals, including the timestamps of the same snapshot. "
                            "Use separate synthetic snapshots for repository maps and recovery actions.",
            "comparison": "absent forbids a field. absent_or_null accepts omission or null and removes that key "
                          "before comparison, even with exact=true. Keep these keys outside expected. "
                          "forbidden_text rejects synthetic sentinels recursively in keys and strings, or raw "
                          "alert text for rejection cases. exact compares the remaining document."}}


def acceptance_snapshot(db, run_id, handoff, browser, *, allow_pending=False):
    """Resolve the reviewed, run-bound fixtures from durable events, never from candidate files."""
    task = handoff["task"]
    rows = db.execute("""
        SELECT s.id, s.step, s.status, s.reason, s.details, e.agent, e.payload, e.digest, r.spec_hash, r.approved_by
        FROM planner_steps s JOIN planner_runs r ON r.id=s.run_id
        JOIN agent_events e ON e.run_id=s.run_id AND e.step_id=s.id AND e.task_id=s.task_id AND e.phase='finished'
        WHERE s.run_id=%s AND s.task_id=%s AND s.step IN ('test_plan','test_plan_review')
          AND s.status NOT IN ('waiting','stopped')
        ORDER BY s.id
    """, (run_id, task)).fetchall()
    if not rows:
        return None
    if not db.execute("""SELECT 1 FROM planner_steps WHERE run_id=%s AND step='approve'
                         AND status='passed' AND id<%s""", (run_id, rows[0]["id"])).fetchone():
        raise PermissionError("Independent tests require prior plan approval")
    # Invalid replies have no fixtures or review authority. Only a validated replacement counts.
    for stage in ("test_plan", "test_plan_review"):
        invalid = [r for r in rows if r["step"] == stage and r["reason"] == "invalid_test_response"]
        if not invalid:
            continue
        if len(invalid) > 1:
            raise ValueError("Independent test response correction limit reached")
        bad = invalid[0]
        if (bad["status"] != "failed" or bad["payload"].get("reason") != bad["reason"]
                or policy.digest(bad["payload"]) != bad["digest"]
                or bad["details"].get("spec_hash") != bad["spec_hash"]
                or bad["details"].get("handoff_digest") != policy.digest(handoff)):
            raise PermissionError("Invalid test correction history")
        replacement = next((r for r in rows if r["id"] > bad["id"]), None)
        if replacement and (replacement["step"] != stage or replacement["details"].get("corrects") != bad["id"]):
            raise PermissionError("Unlinked test response correction")
        rows.remove(bad)
    if not rows:
        return None
    if len(rows) > 4:
        raise PermissionError("Ambiguous independent test review")
    first = reviewed_design(rows[:2], run_id, handoff, browser)
    if first.get("rejected"):
        if len(rows) == 2:
            if allow_pending:
                return first
            raise PermissionError("Independent test design is still rejected")
        current = reviewed_design(rows[2:], run_id, handoff, browser)
        if (rows[2]["details"].get("revises") != rows[1]["id"] or current["digest"] == first["digest"]
                or current.get("rejected")):
            raise PermissionError("Independent test design correction failed")
        if first["targets"] is not None:
            expected = fixture_repair_pin(run_id, rows[2]["spec_hash"], handoff, first)
            if (rows[2]["details"].get("review_inputs_digest") != expected
                    or rows[2]["payload"].get("review_inputs_digest") != expected):
                raise PermissionError("Missing bound fixture correction")
            try:
                fixture_correction(first["cases"], current["authored_cases"], first["targets"],
                                   ordered=browser == "job_export")
            except ValueError as error:
                raise PermissionError("Changed scoped fixture correction") from error
        current["correction_review"] = {"rejection": first["rejected"], "prior_suite": first["digest"],
                                        "targets": first["targets"], "retained_reviewed": first["accepted"]}
    elif len(rows) > 2:
        raise PermissionError("Cannot replace an approved independent test design")
    else:
        current = first
    if current.get("pending") and not allow_pending:
        raise PermissionError("Independent test review incomplete")
    if db.execute("""SELECT 1 FROM planner_steps WHERE run_id=%s AND task_id=%s
                     AND step='implement' AND id<%s""", (run_id, task, rows[-1]["id"])).fetchone():
        raise PermissionError("Independent tests must precede implementation")
    if not current.get("pending") and not current.get("rejected"):
        bound = checklist.load(db, run_id, handoff)
        if bound:
            expected = checklist.mark(bound, current["cases"], current["digest"])
            for authored in rows[-2:]:
                if (authored["details"].get("checklist") != expected
                        or authored["payload"].get("checklist") != expected):
                    raise PermissionError("Independent suite checklist attestation changed")
    return current


def fixture_repair_pin(run_id, spec_hash, handoff, previous):
    return policy.digest([run_id, spec_hash, handoff, previous["rejected"], previous["digest"],
                          previous["targets"], previous["accepted"]])


def acceptance_digest(run_id, spec_hash, handoff, fixtures, *, ordered):
    # Hash a string rather than a JSON object when member order is observable by the exporter.
    data = json.dumps(fixtures, separators=(",", ":"), allow_nan=False) if ordered else fixtures
    return policy.digest([run_id, spec_hash, handoff, data])


def reviewed_design(rows, run_id, handoff, browser):
    stages = [row["step"] for row in rows]
    if stages not in (["test_plan", "test_plan_review"], ["test_plan"]):
        raise PermissionError("Missing or ambiguous independent test review")
    for row, role, schema in zip(rows, ("tester", "reviewer"), ("AcceptancePlan", "AcceptanceReview")):
        if (row["status"] not in (("passed", "blocked") if role == "reviewer" else ("passed",))
                or not row["approved_by"] or policy.digest(row["payload"]) != row["digest"]
                or row["payload"]["status"] != row["status"] or
                row["details"].get("handoff_digest") != policy.digest(handoff) or
                row["details"].get("spec_hash") != row["spec_hash"]):
            raise PermissionError("Unverified independent test evidence")
        turn = row["payload"].get("turn", {})
        if (row["agent"] != role or row["payload"].get("step") != row["step"] or
                turn.get("schema") != schema or policy.digest(turn.get("reply")) != row["details"].get("reply_digest")):
            raise PermissionError("Changed independent test reply")
    design = rows[0]
    turn = design["payload"]["turn"]
    reply = model_reply(turn)
    ordered = "ordered_reply" in turn
    plan = AcceptancePlan.model_validate(reply)
    if browser == "job_export":
        plan.cases.extend(export_controls(handoff, design["details"]["planner_stages"], complete=ordered))
        if design["details"].get("export_coverage") == 1:
            plan.cases.extend(export_coverage(handoff))
    validate_acceptance(plan, handoff, browser, with_host_coverage=design["details"].get("export_coverage") == 1)
    digest = acceptance_digest(run_id, design["spec_hash"], handoff, plan.model_dump(), ordered=ordered)
    if design["details"].get("rejected_controls") != [case.name for case in plan.cases]:
        raise PermissionError("Missing independent negative-control evidence")
    if any(row["details"].get("suite_digest") != digest or row["payload"].get("suite_digest") != digest
           for row in rows):
        raise PermissionError("Independent test review does not match the approved suite")
    if len(rows) == 1:
        return {"digest": digest, "cases": plan.model_dump()["cases"], "pending": True,
                "revises": design["details"].get("revises"), "authored_cases": reply["cases"],
                "design_step": design["id"]}
    review = rows[1]
    verdict = AcceptanceReview.model_validate(review["payload"]["turn"]["reply"])
    checks = [c["id"] for c in handoff["checks"]]
    if review["status"] == "blocked" and verdict.status == "block" and verdict.findings:
        return {"digest": digest, "rejected": review["id"], "findings": verdict.model_dump()["findings"],
                "cases": reply["cases"], "targets": (fixture_flags(verdict, reply["cases"], handoff)
                        if review["payload"].get("checklist_review") else None), "accepted": verdict.accepted}
    if review["status"] != "passed" or verdict.status != "pass" or verdict.findings or verdict.checks != checks:
        raise PermissionError("Independent test review does not match the approved suite")
    return {"digest": digest, "cases": plan.model_dump()["cases"], "design_step": design["id"], "authored_cases": reply["cases"]}


class InvalidFixture(ValueError):
    """A model-authored fixture violated the data contract."""


@contextmanager
def capture_invalid_response(step, run_id, task, stage):
    try:
        yield
    except (ValidationError, project.InvalidModelOutput, InvalidFixture) as error:
        reply = (step.turn or {}).get("reply", getattr(error, "model_response", None))
        step.turn = None
        step.details.pop("reply_digest", None)
        record = {"run": run_id, "task": task, "step": step.step_id, "stage": stage,
                  "response": reply, "error": str(error)}
        if isinstance(error, ValidationError):
            record["errors"] = error.errors(include_url=False)
            fields = {"checks", "findings", "status", "cases", "error", *AcceptanceCase.model_fields}
            failures = [{"code": item["type"], "path": [
                part if type(part) is int or part in fields else "field" for part in item["loc"][:5]]}
                for item in record["errors"][:8]]
        elif isinstance(error, project.InvalidModelOutput):
            if isinstance(error.__context__, json.JSONDecodeError):
                record["response"] = error.__context__.doc
            failures = [{"code": error.code, "line": error.line, "column": error.column}]
        else:
            failures = [{"code": "invalid_fixture", "issue": str(error)}]
        folder = versions.root() / "diagnostics"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, suffix=".json", delete=False) as output:
            json.dump(record, output, default=str)
        step.details.update(validation=failures, diagnostic_file=Path(output.name).name)
        step.finish("failed", "invalid_test_response")


def design_acceptance(db, run_id, handoff, spec_hash, source, quality, instructions, check):
    """Design tests from the approved contract, then review them under the separate reviewer grant."""
    browser = policy.require(quality["tester"], "qa_test", "tool").get("browser")
    saved = acceptance_snapshot(db, run_id, handoff, browser, allow_pending=True)
    if saved and not saved.get("pending") and not saved.get("rejected"):
        return saved
    task = handoff["task"]
    if db.execute("""SELECT 1 FROM planner_steps WHERE run_id=%s AND task_id=%s
                     AND step='implement'""", (run_id, task)).fetchone():
        raise PermissionError("Missing independent tests for an existing implementation")
    bound = checklist.load(db, run_id, handoff)
    details = {"spec_hash": spec_hash, "handoff_digest": policy.digest(handoff)}
    test_paths = {c["test_file"] for c in handoff["checks"]}
    interfaces = {path: [node.name + "(" + ast.unparse(node.args) + ")" for node in ast.parse(source[path]).body
                         if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")]
                  for path in handoff["read_paths"] if path.endswith(".py") and path not in test_paths}
    data = {"handoff": handoff, "public_interfaces": interfaces, "browser_profile": browser}
    if browser == "graphify_metadata":
        from . import graphify_observer
        data["fixed_observer_cases"] = [graphify_observer.contract(check) for check in handoff["checks"]]

    if browser == "job_export":
        data["planner_stages"] = planner_stages(source)
        data["export_contract"] = export_contract()
    required = export_coverage(handoff) if browser == "job_export" else []
    if required:
        data["required_coverage"] = coverage_inventory(required)
    trace = Trace(db, run_id)
    if saved and saved.get("rejected"):
        if saved["targets"] is None:
            raise PermissionError("Independent test design needs a new review with explicit correction scope")
        details["revises"] = saved["rejected"]
        data["correction"] = {"findings": saved["findings"], "previous_cases": saved["cases"],
                              "targets": saved["targets"], "prior_suite": saved["digest"]}
    elif saved:
        data["fixtures"] = {"cases": saved["cases"]}
        details["suite_digest"] = saved["digest"]
        if bound:
            details["checklist"] = checklist.mark(bound, saved["cases"], saved["digest"])
        if saved.get("revises"):
            details["revises"] = saved["revises"]
        if saved.get("correction_review"):
            data["correction_review"] = saved["correction_review"]
    for role, stage in (("tester", "test_plan"), ("reviewer", "test_plan_review")):
        if saved and saved.get("pending") and role == "tester":
            continue
        check()
        grants = quality[role]
        policy.require(grants, "qa_read" if role == "tester" else "review_read", "tool")
        model = tools.Model(policy.require(grants, "model", "tool"))
        trace.memory = Memory(db, run_id, role, task_id=task)
        if role == "reviewer" and trace.memory.reference_only:
            pending = acceptance_snapshot(db, run_id, handoff, browser, allow_pending=True)
            if not pending or not pending.get("pending") or pending["digest"] != details["suite_digest"]:
                raise PermissionError("Missing or changed fixture handoff")
            data["fixtures"] = {"cases": pending["cases"]}
            data["fixture_envelope"] = {"step_id": pending["design_step"], "digest": pending["digest"]}
        skill, versions = instructions[role]
        previous = db.execute("""SELECT id,reason,details FROM planner_steps WHERE run_id=%s
            AND task_id=%s AND step=%s AND status NOT IN ('waiting','stopped') ORDER BY id DESC LIMIT 1""",
            (run_id, task, stage)).fetchone()
        retry = previous and previous["reason"] == "invalid_test_response"
        with trace.step(stage, task_id=task, model=model.name, skills=versions, **details) as step, \
                capture_invalid_response(step, run_id, task, stage):
            context = {**data, "task_feed": trace.memory.task_feed(handoff)}
            if retry:
                step.details["corrects"] = previous["id"]
                context["invalid_response"] = {
                    "validation": previous["details"]["validation"],
                    "instruction": "Correct the indicated fields and return the entire required JSON object. "
                                   "Use the supplied public contract and independent synthetic examples. "
                                   "Do not return an error field, a question or prose."}
            if role == "tester":
                if saved and saved.get("rejected"):
                    skill += (" Keep all unflagged cases byte-equivalent and preserve names and order. "
                              "Only change the explicitly flagged cases or add a variant under a whole-check flag.")
                if browser == "graphify_metadata":
                    skill += (" Copy each fixed_observer_cases contract exactly. Only the case name, "
                              "defect and counterexample are authored; never replace the fixed driver.")
                plan = model.structured(AcceptancePlan, skill + """
This is test_plan. Return AcceptancePlan data only, never source or an executable script.
Design independent, executable data fixtures before implementation. Cover every check ID. Use
distinct names, concrete inputs and expected output values derived from the approved criteria.
Include meaningful edge cases and negative controls. No code or developer tests. A python case
uses inputs {module,function,args,kwargs} for a public function in an approved Python file and
expected is the exact JSON return value. For the job_export profile use a complete synthetic snapshot
as inputs. Use download for a real button click, reject for an alert and no download with expected
{alerts:1,downloads:0}, or serializer for the production serializer independently of Playwright.
For download and serializer expected is a nonempty subset of JSON fields with full ordered lists.
Use absent for top-level fields that must be omitted, or exact=true to forbid extra fields recursively.
For job_export use export_contract.snapshot_example as the input layout and output_fields as the
wire format. Derive concrete expected values from your synthetic inputs. Never request a real job
or candidate code. For A01, A02 and A08 use download. Use reject for invalid browser inputs.
Use export_contract.driver_observations for executable assertions, including both Store inputs.
For Store cases the entire inputs object is {"store_fixture":"filed"} or {"store_fixture":"review"}.
For other cases use compact complete snapshots. Enumerate each check's named variants before
returning. Give each isolated mutation, control and recovery action its own case. Do not substitute
one negative scenario for another. On correction keep existing case names, fix their assertions and
add the missing variants as new cases under the original check ID.
Use serializer for independent structural and privacy fixtures. The developer separately tests the
actual Store, all named variants and patch download. The host adds phase_local_verdicts and
all_planner_stages after your reply. Do not reuse these names. Still supply every assigned ID.
Use {error:true} for a serializer rejection. Journal events use export_contract.journal_stages
and journal_examples (review is stage approval with status waiting), not planner_stages.
Do not use a success download for an invalid selected journal. Include reversed
check order with distinct verdicts and a valid multi-stage planner timeline when applicable.
When required_coverage is supplied the host adds those executable cases separately. Do not
recreate or rename them. Supply one compact complementary case per assigned check, and focus
corrections on flaws in your own cases. A reject case may use forbidden_text with synthetic
markers; the host checks those against the alerts without recording the alert text.
For required_coverage, every reject case must include a synthetic input marker in forbidden_text.
For EVERY case, describe one plausible implementation defect in defect. Supply wrong_output,
the concrete synthetic JSON result that defect would produce on these exact inputs. Keep
unrelated values correct. It must fail the same comparison as the actual result would.
For browser or serializer cases use an object. Include kind on every displayed journal event.
On correction, retain each unflagged fixture exactly while resolving the scoped findings.
Return the complete revised set in the same order, appending only explicitly authorized variants.
""", context, effort="high")
                ordered = browser == "job_export"
                if ordered:
                    step.turn["ordered_reply"] = plan.model_dump_json()
                if saved and saved.get("rejected"):
                    step.details["review_inputs_digest"] = fixture_repair_pin(run_id, spec_hash, handoff, saved)
                    try:
                        fixture_correction(saved["cases"], plan.model_dump()["cases"], saved["targets"], ordered=ordered)
                    except ValueError as error:
                        step.finish("failed", "invalid_scoped_fixture_correction")
                        raise ValueError("Independent test design correction rejected: " + str(error)) from error
                    step.details["checklist_review"] = checklist.review_entry(
                        "test_design", handoff, bound, saved["digest"], None,
                        reopened=saved["targets"],
                        retained={c["id"] for c in handoff["checks"]} - saved["targets"].keys())
                    step.details["checklist_review"]["retained_reviewed"] = saved["accepted"]
                    step.details["checklist_review"]["source_review_step"] = saved["rejected"]
                try:
                    validate_acceptance(plan, handoff, browser)
                    if browser == "job_export":
                        step.details["planner_stages"] = data["planner_stages"]
                        plan.cases.extend(export_controls(handoff, data["planner_stages"], complete=ordered))
                        if required:
                            step.details["export_coverage"] = 1
                            plan.cases.extend(required)
                        validate_acceptance(plan, handoff, browser, with_host_coverage=bool(required))
                except ValueError as error:
                    raise InvalidFixture(str(error)) from error
                data["fixtures"] = plan.model_dump()
                native_evidence.diagnostic(step.details, "native_fixture_handoff", lambda:
                    validate_acceptance(evidence.consumer_round_trip(data["fixtures"], AcceptancePlan.model_validate),
                                        handoff, browser, with_host_coverage=bool(required)))
                details["suite_digest"] = acceptance_digest(run_id, spec_hash, handoff, data["fixtures"], ordered=ordered)
                if saved and saved["digest"] == details["suite_digest"]:
                    raise ValueError("Independent test design repeated a rejected suite")
                names = [case.name for case in plan.cases]
                step.details.update(suite_digest=details["suite_digest"], case_ids=names, rejected_controls=names)
                if "checklist_review" in step.details:
                    audit = step.details["checklist_review"]
                    audit["after"] = details["suite_digest"]
                    audit["children"] = fixture_audit(bound, data["fixtures"]["cases"], details["suite_digest"])
                if bound:
                    details["checklist"] = checklist.mark(bound, data["fixtures"]["cases"], details["suite_digest"])
                    step.details["checklist"] = details["checklist"]
            else:
                if required:
                    # The host fixtures are not in the model's response and cannot be repaired by
                    # the Creator. Show their callable observations and review the agent's additions.
                    host_cases = [*export_controls(handoff, data["planner_stages"], complete=True), *required]
                    names = {case.name for case in host_cases}
                    context["host_observations"] = [
                        {"check_id": case.check_id, "case": case.name, "driver": case.driver,
                         "expected": case.expected, "exact": case.exact,
                         "absent": case.absent, "absent_or_null": case.absent_or_null,
                         "rejected_defect": case.defect,
                         "checks_alert_or_output_markers": bool(case.forbidden_text)}
                        for case in host_cases
                    ]
                    context["fixtures"] = {"cases": [case for case in data["fixtures"]["cases"]
                                                      if case["name"] not in names]}
                if "correction_review" in context or "correction" in context:
                    skill += (" Assess the exact correction against the previous findings. "
                              "Do not treat unchanged, individually reviewed fixtures as rewritten. "
                              "Report genuinely new failures rather than manufacturing a pass.")
                review = model.structured(AcceptanceReview, skill + """
This is test_plan_review. There is no candidate yet. Give structured findings with the exact
check_id, case name (null only for a whole-check gap), issue and concrete reason.
For a blocked suite, accepted may name independently validated unflagged checks only.
Never use legacy prose findings for a multi-check suite.
Review the proposed fixtures before implementation. Compare every check with its approved
given, when and expect. Check exact values, isolation, failure cases, public interfaces and
the export_contract when supplied. Document expectations match object subsets and full ordered
lists. Inspect driver_observations for checks made by the host on every execution. Verify that
the selected driver covers each such assertion. exact requires the entire document. A reject
observation counts alerts and downloads and enforces forbidden_text against the message
before it is reduced to counts. If supplied, host_observations describes immutable
host controls that the runner executes with the agent fixtures. Check overall coverage
using both; assess concrete fixture inputs and counterexamples for the editable agent
fixtures. Do not require an agent case to repeat an assertion already made by a host
control (including the host's exact checks of the allowlist). For any genuine gap,
name the approved behavior and the additional executable agent
case needed. Do not ask the agent to replace or rewrite an immutable host control. The host separately checks real download bytes,
browser side effects and patch compatibility. Check the independent data fixtures for
whether an incorrect implementation could pass. Reject missing, ambiguous, tautological or
unexecutable fixtures. For each case verify that the stated defect realistically produces
wrong_output on the same inputs and differs on the required behavior. Reject unrelated
or arbitrary differences. Return checks in handoff order. Pass only with an empty findings list.
""", context, effort="high")
                if review.status == "block" and review.findings:
                    plan_cases = [case for case in data["fixtures"]["cases"]
                                  if case["name"] not in {case.name for case in
                                      ([*export_controls(handoff, data["planner_stages"], complete=True), *required]
                                       if browser == "job_export" else [])}]
                    try:
                        targets = fixture_flags(review, plan_cases, handoff)
                    except ValueError as error:
                        step.details["checklist_review"] = {
                            "version": 1, "lane": "test_design", "task": task, "owner": "tester",
                            "before": details["suite_digest"], "disposition": "unmapped",
                            "reason": "exact_fixture_target_required",
                        }
                        step.finish("failed", "unscoped_test_quality")
                        raise ValueError("Independent test design review lacks unique authorized targets") from error
                    flags = {key: item["issue"] for key,item in targets.items()}
                    audit = checklist.review_entry("test_design", handoff, bound, details["suite_digest"],
                                                   None, flagged=flags, accepted=review.accepted)
                    audit["target_cases"] = {key: item["cases"] for key,item in targets.items()}
                    audit["children"] = fixture_audit(bound, data["fixtures"]["cases"], details["suite_digest"])
                    step.details["checklist_review"] = audit
                    step.details["finding_count"] = len(review.findings)
                    step.finish("blocked", "test_quality")
                elif review.status == "pass" and not review.findings and review.checks == [c["id"] for c in handoff["checks"]]:
                    step.details["decision"] = "pass"
                    step.details["checklist_review"] = checklist.review_entry(
                        "test_design", handoff, bound, details["suite_digest"], details["suite_digest"], accepted=review.checks)
                    step.details["checklist_review"]["children"] = fixture_audit(
                        bound, data["fixtures"]["cases"], details["suite_digest"])
                else:
                    raise InvalidFixture("Return ordered assigned IDs and no findings for pass, or actionable findings for block")
            check()
        if step.reason == "invalid_test_response":
            check()
            return design_acceptance(db, run_id, handoff, spec_hash, source, quality, instructions, check)
        if step.status == "blocked":
            if review.status == "block" and review.findings and "revises" not in details:
                return design_acceptance(db, run_id, handoff, spec_hash, source, quality, instructions, check)
            raise ValueError("Independent test design requires correction before implementation")
    return acceptance_snapshot(db, run_id, handoff, browser)


class Scenarios(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str = Field(min_length=40, max_length=24000)
    cases: dict[str, list[str]] = Field(min_length=1, max_length=50)

    @field_validator("cases", mode="before")
    @classmethod
    def normalize_names(cls, value):
        if not isinstance(value, dict):
            return value
        return {key: [name.strip() for name in names.split(",")] if isinstance(names, str) else names
                for key, names in value.items()}


class State(TypedDict, total=False):
    receipt: dict
    scenarios: dict
    design_step: int
    retry: bool
    issue: str


def validate_scenarios(scenarios, tasks):
    names = [name for assigned in scenarios.cases.values() for name in assigned]
    if (set(scenarios.cases) != set(tasks) or not all(scenarios.cases.values()) or
            len(names) > 100 or len(names) != len(set(names))):
        raise ValueError("Require distinct independent scenarios for every task")
    tree = ast.parse(scenarios.source)
    methods = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in names]
    if (len(methods) != len(names) or {method.name for method in methods} != set(names)
            or any(not name.startswith("test_") for name in names)
            or any(not has_assertion(method) for method in methods)):
        raise ValueError("Require an executable unittest method with an assertion")


def scan(grants, files):
    """Keep scanner evidence to rule IDs and locations. Snippets can contain credentials."""
    settings = policy.require(grants, "safe_anything", "tool")
    if not files or any("safe-anything:ignore" in text for text in files.values()):
        raise ValueError("Require a nonempty snapshot without inline scan suppressions")
    script = b"""
import subprocess
report = subprocess.run(["safe-anything", "/source", "--offline", "--json", "--include-tests",
                         "--fail-on", "never"], capture_output=True, check=True, timeout=45)
print(report.stdout.decode())
"""
    report = tools.sandbox(script, sources=files, image=settings["image"])
    if (not isinstance(report, dict) or report.get("incomplete") or
            report.get("files_scanned") != len(files) or not isinstance(report.get("findings"), list)
            or report.get("dependency_check") != {"status": "skipped"}):
        raise ValueError("Incomplete Safe-anything snapshot scan")
    levels = ("low", "medium", "high", "critical")
    threshold = settings.get("fail_on", "high")
    findings = []
    for item in report["findings"]:
        if (not isinstance(item, dict) or item.get("path") not in files or item.get("severity") not in levels
                or not isinstance(item.get("rule"), str) or type(item.get("line")) is not int):
            raise ValueError("Invalid Safe-anything finding")
        findings.append({key: item[key] for key in ("rule", "severity", "path", "line")})
    return {"tool": "safe_anything", "version": grants["grants"]["safe_anything"]["version"],
            "image": settings["image"], "fail_on": threshold, "files_scanned": len(files),
            "dependency_check": "skipped_offline", "findings": findings,
            "passed": all(levels.index(item["severity"]) < levels.index(threshold) for item in findings)}


EXPORT_CASES = {"A01": "test_export_completed_browser_download", "A02": "test_export_held_browser_download",
                "A08": "test_export_missing_first_planner_id_browser"}


# This script is part of the versioned tester, independent of candidate-authored tests.
# Only the approved UI assets are copied into the browser sandbox.
EXPORT_BROWSER = r"""
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const crypto = require("node:crypto");
const root = "http://127.0.0.1";
const hash = x => crypto.createHash("sha256").update(x).digest("hex");
const marker = "PRIVATE_SYNTHETIC_";
const jobs = [
  {id: 41, revision: 2, state: "complete", attempt: 1, ticket: "story:" + marker + "FIRST",
   task: "Normalize a label", story: true, executor: "repository", approval: marker + "APPROVED",
   plan: {commit: "a".repeat(40), branch: "fixture", files: ["app.py"], scope: ["app.py"],
          expected_checks: ["case"], checks: ["check"], test_command: "python check.py"},
   evidence: {before:{checks:{[marker+"CASE"]:false},exit:1}, after:{checks:{case:true},exit:0},
              diff: marker+"DIFF", review: marker+"REVIEW", candidate:"c".repeat(64), passed:true}},
  {id: 77, revision: 3, state: "held", attempt: 0, ticket: "story:" + marker + "SECOND",
   task: "Hold a label", story: true, executor: "repository", approval: marker + "HELD",
   plan: null, evidence: null}
];
const events = [];
function event(job, id, kind, stage, status, action) {
  events.push({id,job:job.id,revision:job.revision,attempt:kind==="filed"?0:job.attempt,
    created:1700000000+id,run_id:hash(job.ticket+job.revision),kind,stage,status,
    detail:{action,approval:marker+"TOKEN",prompt:marker+"PROMPT"}});
}
event(jobs[0],1,"filed","intake","accepted");
event(jobs[1],2,"filed","intake","accepted");
event(jobs[0],3,"planning","planner","running");
event(jobs[1],4,"held","approval","held","takeover");
event(jobs[0],5,"design","approval","waiting");
event(jobs[0],6,"approved","approval","approved","approve");
event(jobs[0],7,"building","developer","running");
event(jobs[0],8,"review","approval","waiting");
event(jobs[0],9,"complete","delivery","complete","accept_story");
const snapshot = {mode:"off",runner:true,generation:1,desktop:true,jobs,events:[...events].reverse(),
  sample:"Sample",repository:"owner/project",coding_provider:"codex",pending_creations:[],linear_retries:{}};
const results = [];
let stage = "browser_launch";
async function download(page, label) {
  const pending = page.waitForEvent("download",{timeout:5000});
  await page.getByRole("button",{name:label,exact:true}).click();
  const file = await pending;
  assert.equal(await file.failure(),null);
  const path = await file.path();
  assert.ok(fs.statSync(path).size <= 262144);
  return {name:file.suggestedFilename(),bytes:fs.readFileSync(path)};
}
async function launch() {
  return chromium.launch({args:["--disable-gpu","--disable-software-rasterizer",
    "--renderer-process-limit=1","--disable-threaded-animation","--disable-threaded-scrolling","--num-raster-threads=1"]});
}
async function check(session, job, missingPlanner, input=snapshot, reject=false, control=false) {
  return withPage(session, page=>exercise(page,job,missingPlanner,input,reject,control));
}
async function withPage(session, run) {
  // Chromium can stall while allocating its first renderer. Recover only before
  // any page interaction, using a new context with no inherited storage.
  for(let attempt=0; attempt<2; attempt++){
    stage="browser_launch";
    const context=await session.browser.newContext({acceptDownloads:true});
    let timer;
    try {
      const page=await Promise.race([context.newPage(),new Promise((_,reject)=>{
        timer=setTimeout(()=>reject(new Error("renderer_startup")),4000);
      })]);
      clearTimeout(timer);
      return await run(page);
    } catch(error) {
      if(attempt || !["renderer_startup","navigation_startup"].includes(error.message)) throw error;
    } finally {
      clearTimeout(timer);
      await context.close();
    }
    await session.browser.close();
    session.browser=await launch();
  }
}
// Keep one browser and bound consecutive navigations on each page.
async function rejectBatch(session, inputs) {
  // A renderer crashed as early as the seventh load in the verification batch.
  const batchSize=6;
  while(results.length<inputs.length) {
    const end=Math.min(results.length+batchSize,inputs.length);
    await withPage(session, async page=>{
      const first=results.length;
      for (let index=first; index<end; index++) {
        caseIndex=index;
        const input=inputs[index];
        const selectedIndex = input.export_job_index ?? 0;
        const outcome=await exercise(page,input.jobs[selectedIndex],false,input,true,false,index,index===first);
        results.push(outcome);
      }
    });
  }
}
async function exercise(page, job, missingPlanner, input, reject, control, index=null, first=true) {
  page.setDefaultTimeout(5000);
  // The parent may kill Node before its error handler can report the active case.
  const mark = name => {
    stage=name;
    if(reject) process.stderr.write(stage+":"+index+":active\n");
  };
  let writes=0, errors=0, exports=0;
  let pageError;
  page.on("pageerror",error=>{
    errors++;
    pageError ??= error;
  });
  page.on("download",()=>exports++);
  const sample={...input};
  const alerts=[];
  page.on("dialog",async dialog=>{alerts.push(dialog.message());await dialog.dismiss();});
  // Keep the application's periodic refresh out of the export observation window.
  if(first) await page.addInitScript(()=>{
    window.setInterval=()=>0;
    if(location.origin==="http://127.0.0.1") {
      sessionStorage.clear();
      localStorage.clear();
    }
  });
  let snapshots=0;
  if(missingPlanner) sample.planner_timelines={[job.id]:[
    {id:"first",stage:"context",status:"passed",revision:job.revision,request_id:job.ticket,
     timestamp:"2026-01-01T00:00:00Z"},
    {id:"second",stage:"validate",status:"passed",revision:job.revision,request_id:job.ticket,
     timestamp:"2026-01-01T00:01:00Z",run_id:"d".repeat(64)}]};
  try {
    await page.route("**/*",async route=>{
      const req=route.request(),url=new URL(req.url());
      if(url.origin!==root) {errors++;return route.abort();}
      const path=url.pathname;
      if(path==="/") return route.fulfill({contentType:"text/html",body:fs.readFileSync("saarang/ui/index.html")});
      if(path==="/app.js") return route.fulfill({contentType:"text/javascript",body:fs.readFileSync("saarang/ui/app.js")});
      if(path==="/app.css") return route.fulfill({contentType:"text/css",body:""});
      if(path==="/snapshot" && req.method()==="GET") {
        snapshots++;
        return route.fulfill({json:sample});
      }
      if(path==="/story/patch" && req.method()==="POST"){
        writes++;
        const data=req.postDataJSON();
        if(data.id!==job.id || data.approval!==job.approval) errors++;
        return route.fulfill({json:{patch:"synthetic patch"}});
      }
      errors++;
      return route.abort();
    });
    mark("page_load");
    // The deferred application script is ready at DOMContentLoaded. Wait for the
    // actual snapshot and rendered controls rather than unrelated load events.
    try {
      await Promise.all([
        page.waitForResponse(response => response.url() === root+"/snapshot" && response.ok()),
        page.goto(root+"/?case="+(index ?? 0)+"#synthetic-local-fixture", {waitUntil:"domcontentloaded"})
      ]);
    } catch(error) {
      if(error.name==="TimeoutError" && !errors && !snapshots && !writes && !exports)
        throw new Error("navigation_startup");
      throw error;
    }
    mark("job_navigation");
    // Wait for the Job card after the snapshot has been applied by the app.
    await page.getByRole("button",{name:"Jobs",exact:true}).click();
    stage=control ? "control_navigation" : missingPlanner ? "missing_planner_navigation" : "job_navigation";
    await page.locator(".card").filter({hasText:job.task}).click();
    if(pageError) throw pageError;
    if(await page.locator("#title").textContent()==="Jobs") throw new Error("selection_lost");
    await page.getByRole("button",{name:"Timeline",exact:true}).waitFor();
    const explicitSelection = reject && input.export_job_index !== undefined;
    if (explicitSelection && (await page.locator("#view h1").textContent()) !== job.task)
      return {selected:false,alerts:[],downloads:0};
    const before=await page.evaluate(()=>[JSON.stringify(localStorage),JSON.stringify(sessionStorage)]);
    const requests=snapshots;
    mark("download");
    assert.equal(await page.getByRole("button",{name:"Export JSON",exact:true}).count(),1);
    if(reject){
      await page.getByRole("button",{name:"Export JSON",exact:true}).click();
      await page.waitForTimeout(80);
      assert.equal(errors,0);
      assert.equal(writes,0);
      assert.equal(snapshots,requests);
      assert.deepEqual(await page.evaluate(()=>[JSON.stringify(localStorage),JSON.stringify(sessionStorage)]),before);
      return {...(explicitSelection ? {selected:true} : {}),alerts,downloads:exports};
    }
    const file=await download(page,"Export JSON");
    stage="side_effects";
    assert.equal(exports,1);
    assert.equal(writes,0);
    assert.equal(snapshots,requests);
    assert.deepEqual(await page.evaluate(()=>[JSON.stringify(localStorage),JSON.stringify(sessionStorage)]),before);
    assert.match(file.name,/^[a-zA-Z0-9_.-]+\.json$/);
    stage="parse";
    const raw=file.bytes.toString("utf8"), parsed=JSON.parse(raw);
    if(control){
      assert.equal(exports,1);
      assert.equal(alerts.length,0);
      assert.equal(errors,0);
      return parsed;
    }
    stage="privacy";
    assert.ok(!raw.includes(marker) && !file.name.includes(marker));
    const ids=events.filter(e=>e.job===job.id);
    const other=events.find(e=>e.job!==job.id);
    assert.ok(!raw.includes(other.run_id));
    assert.ok(!raw.includes("synthetic patch"));
    stage="identity";
    const record=parsed.job || parsed;
    assert.equal(record.job_id ?? record.id ?? parsed.job_id,job.id);
    assert.equal(record.revision ?? parsed.revision,job.revision);
    assert.equal(record.run_id ?? parsed.run_id,ids[0].run_id);
    assert.equal(parsed.outcome ?? parsed.state ?? record.state,job.state);
    stage="timeline";
    const history=parsed.events ?? parsed.stages ?? parsed.timeline ?? parsed.journal?.events;
    assert.ok(Array.isArray(history));
    assert.deepEqual(history.map(e=>[e.id??e.event_id,e.stage,e.status,e.created??e.timestamp]),
                     ids.map(e=>[e.id,e.stage,e.status,e.created]));
    stage="planner_identity";
    if(missingPlanner) assert.ok(parsed.planner==null && parsed.planner_history==null && !raw.includes("d".repeat(64)));
    stage="held_isolation";
    if(job.state==="held"){
      assert.ok(parsed.evidence==null && !raw.includes("c".repeat(64)));
      assert.ok(!raw.includes("complete") && !raw.includes("approved"));
      assert.ok(!parsed.approvals || parsed.approvals.length===0);
      await page.getByRole("button",{name:"Hand back",exact:true}).waitFor();
    } else if(!missingPlanner){
      stage="completed_evidence";
      assert.ok(raw.includes("c".repeat(64)));
      assert.equal(parsed.approvals?.length,2);
      stage="patch_control";
      const patch=await download(page,"Download patch");
      assert.equal(patch.bytes.toString(),"synthetic patch");
      assert.equal(writes,1);
    }
    stage="page_errors";
    assert.equal(errors,0);
    const summary={id:job.id,revision:job.revision,run_id:ids[0].run_id,outcome:job.state,
                  events:ids.length,digest:hash(file.bytes),bytes:file.bytes.length};
    if(typeof inspectFields !== "undefined" && job.state==="complete" && !missingPlanner){
      // Only report presence, never values or arbitrary keys from a candidate download.
      summary.fields={
        planned_commit:Object.hasOwn(job.plan,"commit"),
        input_base:Object.hasOwn(job.evidence,"base"),
        output_base:Object.hasOwn(parsed.evidence??{},"base"),
        output_candidate:Object.hasOwn(parsed.evidence??{},"candidate")
      };
    }
    if (typeof collectBytes !== "undefined") summary.raw=raw;
    results.push(summary);
  } catch(error) {
    // A rendering exception can prevent the next locator from ever appearing.
    throw pageError ?? error;
  } finally {
    if(index===null) await page.close();
    else {
      await page.unrouteAll({behavior:"wait"});
      page.removeAllListeners("pageerror");
      page.removeAllListeners("dialog");
      page.removeAllListeners("download");
    }
  }
}
(async()=>{
  const session={browser:await launch()};
  try {await check(session,jobs[0],false);await check(session,jobs[1],false);await check(session,jobs[0],true);}
  finally {await session.browser.close();}
  process.stdout.write(JSON.stringify(results));
})().catch(()=>{process.stdout.write(JSON.stringify({failure:stage}));process.exitCode=1});
"""


class BrowserFailure(RuntimeError):
    def __init__(self, code):
        super().__init__("Independent browser download verification failed at " + code)
        self.code = code


def source_only_checks(checks, edits):
    """Identify direct source inspections in browser cases, including local helper calls."""
    failures = []
    for check in checks:
        if check["test_case"] not in EXPORT_CASES.values():
            continue
        tree = ast.parse(edits[check["test_file"]])
        methods = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        pending = [check["test_case"]]
        visited = set()
        reads_source = runs_process = False
        while pending:
            name = pending.pop()
            if name in visited or name not in methods:
                continue
            visited.add(name)
            for node in ast.walk(methods[name]):
                if not isinstance(node, ast.Call):
                    continue
                target = node.func
                if isinstance(target, ast.Name):
                    pending.append(target.id)
                elif isinstance(target, ast.Attribute):
                    pending.append(target.attr)
                    reads_source |= target.attr in {"read_text", "read_bytes"}
                    runs_process |= target.attr in {"run", "check_output", "Popen", "launch"}
        if reads_source and not runs_process:
            failures.append(check["id"])
    return failures


def browser_guidance():
    """Keep the model's context small. The host owns the actual browser driver."""
    return {
        "required": "Chromium independently checks a completed job, a held job and missing first "
                    "planner ID. Expect job_id, revision, run_id, outcome, events in numeric ID order, "
                    "approvals, evidence.candidate and separate positional before and after results. "
                    "Keep Download patch and Hand back functional. Omit invalid planner history.",
        "tests": "Exercise actual downloads and the production serializer. Use independent expected "
                 "values, named subtests and the actual fixture Store. Source text checks are invalid."
    }


def export_preflight(grants, files, code):
    """Check the assembled UI and pure serializer in the pinned offline developer image."""
    policy.require(grants, "dev_test", "tool")
    policy.require(grants, "dev_read", "tool")
    policy.require(grants, "dev_write", "tool")
    path = "saarang/ui/app.js"
    if path not in grants["paths"]:
        raise PermissionError("Missing export UI permission")
    probe = EXPORT_BROWSER.split("const results = [];")[0] + "\n" + code + """
const selected = jobs[0];
const copy = JSON.stringify(snapshot);
const doc = serializeJobExport(snapshot, selected.id);
assert.equal(doc.job_id, selected.id);
assert.equal(doc.revision, selected.revision);
assert.equal(doc.run_id, events[0].run_id);
assert.deepEqual(doc.events.map(e=>e.id), [1,3,5,6,7,8,9]);
assert.equal(JSON.stringify(snapshot), copy);
assert.throws(()=>serializeJobExport({...snapshot, events:[]}, selected.id));
"""
    runner = developer.WORKSPACE + """
import subprocess
for stage, args in [("javascript_syntax", ["--check", "saarang/ui/app.js"]),
                    ("serializer", ["-e", data["probe"]])]:
    result = subprocess.run(["node", *args], capture_output=True, timeout=10)
    if result.returncode:
        print(stage)
        sys.exit(1)
print("ok")
"""
    result = developer.sandbox(grants["images"]["developer"]["image"],
                               {"files": {path: files[path]}, "probe": probe}, runner)
    stage = result.stdout.strip()
    if result.returncode == 0 and stage == "ok":
        return None
    if result.returncode == 1 and stage in ("javascript_syntax", "serializer"):
        return stage
    raise RuntimeError("Export preflight unavailable")


def planner_stages(source):
    """Derive stage names from the pinned history producer, including the two run-log stages."""
    tree = ast.parse(source["planner/trace.py"])
    exits = next(node.value for node in tree.body if isinstance(node, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "EXITS" for t in node.targets))
    return sorted(set(ast.literal_eval(exits)) | {"control", "delivery"})


def export_controls(handoff, stages, *, complete=False):
    """Add known regression examples to the agent fixtures for the matching public contracts."""
    checks = {c["test_case"]: c["id"] for c in handoff["checks"]}
    job = dict(id=41, revision=2, state="complete", attempt=1, ticket="story:fixture")
    build = dict(id=7, job=41, revision=2, attempt=1, kind="building", stage="developer",
                 status="running", run_id="a"*64, created=1700000007)
    cases = []
    if check := checks.get("test_export_revision_and_attempt_isolation"):
        events = [build]
        history = []
        for phase, results in (("baseline", [("A", False), ("B", True)]),
                               ("candidate", [("B", True), ("A", False)])):
            for position, (label, verdict) in enumerate(results):
                for passed in (None, verdict):
                    status = "running" if passed is None else "passed" if passed else "failed"
                    detail = dict(revision=2, attempt=1, build=7, phase=phase, case=label, passed=passed)
                    events.append(dict(build, id=7 + len(events), kind="verification check",
                                       stage="tester", status=status, detail=detail))
                    history.append(dict(position=position, attempt=1, build=7, phase=phase, passed=passed))
        evidence = {"before": {"checks": {"A": False, "B": True}}, "after": {"checks": {"B": True, "A": False}}}
        fixture_job = job
        if complete:
            example = export_contract()["snapshot_example"]["jobs"][0]
            fixture_job = {**example, **job}
            evidence = {**example["evidence"], "before": {"exit": 1, **evidence["before"]},
                        "after": {"exit": 0, **evidence["after"]}}
        expected = {"verification_history": history, "evidence": {"before": {"checks": [False, True]},
                                                                   "after": {"checks": [True, False]}}}
        swapped = [dict(row, position=1-row["position"]) if row["phase"] == "candidate" else row for row in history]
        cases.append(AcceptanceCase(check_id=check, name="phase_local_verdicts", driver="serializer",
                                    inputs={"jobs": [dict(fixture_job, evidence=evidence)], "events": events},
                                    expected=expected, defect="Reuse the baseline positions after reversing case order.",
                                    wrong_output=dict(expected, verification_history=swapped)))
    if check := checks.get("test_export_planner_identity_subtests"):
        if not stages:
            raise ValueError("Missing planner history stages")
        timeline = [dict(stage=stage, status="passed", attempt=1,
                         timestamp=f"2026-01-01 00:00:00.{index * 1000:06d}+00")
                    for index, stage in enumerate(stages)]
        entries = [dict(row, request_id=job["ticket"], revision=2, run_id="b"*64) for row in reversed(timeline)]
        planner = {"run_id": "b"*64, "timeline": timeline}
        cases.append(AcceptanceCase(check_id=check, name="all_planner_stages", driver="serializer",
                                    inputs={"jobs": [job], "events": [build], "planner_timelines": {"41": entries}},
                                    expected={"planner": planner}, defect="Drop a valid stage from an outdated list.",
                                    wrong_output={"planner": dict(planner, timeline=timeline[:-1])}))
    return cases


EXPORT_VARIANT_METHODS = {
    **EXPORT_CASES,
    "A03": "test_export_check_positions_and_approval_pairs",
    "A04": "test_export_revision_and_attempt_isolation",
    "A05": "test_export_rejects_invalid_journal_identity",
    "A06": "test_export_rejects_verification_identity_mismatches",
    "A07": "test_export_planner_identity_subtests",
    "A09": "test_export_privacy_allowlist_unit",
}


def coverage_inventory(cases):
    inventory = {}
    for case in cases:
        inventory.setdefault(case.check_id, []).append(case.name)
    return inventory


def export_coverage(handoff):
    """Freeze executable variants for the registered nine-check export contract."""
    assigned = {check["id"]: check["test_case"] for check in handoff["checks"]}
    if assigned != EXPORT_VARIANT_METHODS:
        return []
    original = export_contract()["snapshot_example"]
    job = original["jobs"][0]
    check, build = original["events"]
    timeline = original["planner_timelines"]["41"]
    marker = "PRIVATE_SYNTHETIC_EXPORT_COVERAGE"
    cases = []

    def snapshot(*events, **changes):
        return {**original, "events": list(events), **changes}

    def fields(event):
        return {key: event[key] for key in ("id", "stage", "status", "created", "attempt")}

    def add(check_id, name, driver, inputs, expected, wrong, defect, **options):
        cases.append(AcceptanceCase(check_id=check_id, name="coverage_" + name, driver=driver,
                                    inputs=inputs, expected=expected, wrong_output=wrong,
                                    defect=defect, **options))

    def reject(check_id, name, inputs):
        defect = ("The exporter coerces an unsafe numeric build reference and continues without "
                  "requiring a real earlier building event."
                  if name == "unsafe_build" else "An invalid " + name.replace("_", " ") + " is accepted.")
        add(check_id, "reject_" + name, "reject", {**inputs, "sample": marker}, {"alerts": 1, "downloads": 0},
            {"alerts": 0, "downloads": 1}, defect, forbidden_text=[marker])

    held = dict(job, id=77, revision=3, attempt=0, state="held", task="Held export fixture",
                ticket="story:held-coverage", approval=marker, plan=None, evidence=None)
    held_run = "f" * 64
    filed = dict(build, id=2, job=77, revision=3, attempt=0, run_id=held_run, kind="filed",
                 stage="intake", status="accepted", detail={})
    takeover = dict(filed, id=4, kind="held", stage="approval", status="held",
                    detail={"action": "takeover", "label": marker})
    approved = dict(build, id=5, kind="approved", stage="approval", status="approved", detail={"action": "approve"})
    waiting = dict(build, id=9, kind="review", stage="approval", status="waiting", created=1700000009)
    accepted = dict(build, id=10, kind="complete", stage="delivery", status="complete",
                    created=1700000010, detail={"action": "accept_story"})
    completed = {"job_id": 41, "revision": 2, "run_id": build["run_id"], "outcome": "complete",
                 "verification_history": [{"position": 0, "attempt": 1, "build": 7,
                                           "phase": "baseline", "passed": False}],
                 "events": [fields(event) for event in (approved, build, check, waiting, accepted)],
                 "approvals": [{"id": event["id"], "kind": event["kind"], "action": event["detail"]["action"]}
                               for event in (approved, accepted)],
                 "planned_checks": [0, 1],
                 "evidence": {**{key: job["evidence"][key] for key in ("candidate", "base", "suite")},
                              "before": {"exit": 1, "checks": [False, True]},
                              "after": {"exit": 0, "checks": [True, True]}}}
    add("A01", "completed_digests", "download", snapshot(accepted, waiting, takeover, check, approved, filed, build,
        jobs=[job, held]), completed, {**completed, "evidence": {
            key: value for key, value in completed["evidence"].items() if key not in ("base", "suite")}},
        "The completed export drops the base and suite references.",
        forbidden_text=[marker, held_run, held["ticket"], held["task"]])
    held_expected = {"job_id": 77, "revision": 3, "run_id": held_run, "outcome": "held",
                     "requirements": {"job_id": 77, "revision": 3}, "events": [fields(filed), fields(takeover)],
                     "approvals": [], "planned_checks": [], "verification_history": []}
    borrowed = {**job["evidence"], "before": {"exit": 1, "checks": [False, True]},
                "after": {"exit": 0, "checks": [True, True]}}
    add("A02", "held_takeover", "download", snapshot(accepted, waiting, takeover, check, approved, filed, build,
        jobs=[held, job]), held_expected, {**held_expected, "evidence": borrowed},
        "The held job inherits the completed job's evidence.", exact=True, absent_or_null=["evidence"])

    add("A03", "store_review", "serializer", {"store_fixture": "review"},
        {"planned_checks": [0, 1, 2, 3], "evidence": {
            "before": {"exit": 1, "checks": [False] * 4 + [True]},
            "after": {"exit": 0, "checks": [True] * 5}}},
        {"planned_checks": [0, 1, 2, 3], "evidence": {
            "before": {"exit": 1, "checks": [False] * 4},
            "after": {"exit": 0, "checks": [True] * 5}}},
        "The exporter truncates Store results to the number of planned checks.")
    add("A03", "store_filed", "serializer", {"store_fixture": "filed"},
        {"job_id": 1, "revision": 1, "approvals": []},
        {"job_id": 1, "revision": 1, "approvals": [{"id": 1, "kind": "approved", "action": "approve"}]},
        "A newly filed job incorrectly exports an approval.", absent_or_null=["evidence"])
    recovery = [dict(build, id=11+i, kind=kind, stage="approval", status="waiting", detail={"action": action})
                for i, (kind, action) in enumerate((("held", "handback"), ("interrupted", "resume"),
                    ("reconciled", "reconcile"), ("draft", "approve"), ("approved", "resume"), ("complete", "approve")))]
    approvals = [{"id": e["id"], "kind": e["kind"], "action": e["detail"]["action"]} for e in (approved, accepted)]
    add("A03", "recovery_is_not_approval", "serializer", snapshot(*recovery, accepted, approved, build, check),
        {"approvals": approvals, "evidence": {"before": {"checks": [False, True]}, "after": {"checks": [True, True]}}},
        {"approvals": approvals + [{"id": 14, "kind": "draft", "action": "approve"}],
         "evidence": {"before": {"checks": [False, True]}, "after": {"checks": [True, True]}}},
        "An unmatched draft action is treated as approval.")

    planned_reference = "1" * 40
    partial_evidence = {key: value for key, value in job["evidence"].items() if key != "base"}
    add("A03", "no_base_from_planned_commit", "serializer", snapshot(build, jobs=[
        dict(job, plan=dict(job["plan"], commit=planned_reference), evidence=partial_evidence)]),
        {"evidence": {"candidate": partial_evidence["candidate"], "suite": partial_evidence["suite"],
                      "before": {"checks": [False, True]}, "after": {"checks": [True, True]}}},
        {"evidence": {"candidate": partial_evidence["candidate"], "suite": partial_evidence["suite"],
                      "before": {"checks": [False, True]}, "after": {"checks": [True, True]},
                      "base": planned_reference}},
        "An unobserved evidence base is invented from the pinned plan commit.", forbidden_text=[planned_reference])

    later = dict(build, id=10, attempt=2)
    old_revision = dict(build, id=2, revision=1, run_id="d"*64)
    early_build = dict(build, id=5)
    start = dict(check, id=6, detail={**check["detail"], "build": 5, "passed": None})
    end = dict(check, detail={**check["detail"], "build": 5})
    history = [dict(position=0, attempt=1, build=5, phase="baseline", passed=passed) for passed in (None, False)]
    add("A04", "superseded_revision", "serializer", snapshot(old_revision, end, start, early_build),
        {"events": [fields(e) for e in (early_build, start, end)], "verification_history": history},
        {"events": [fields(e) for e in (old_revision, early_build, start, end)], "verification_history": history},
        "A superseded revision is included in a current revision's ordered journal.")
    for state in ("queued", "building"):
        value = {"events": [fields(e) for e in (early_build, start, end, later)],
                 "outcome": state, "verification_history": history}
        current = dict(job, state=state, attempt=2, evidence=None)
        if state == "queued":
            current["plan"] = None
            value["planned_checks"] = []
        add("A04", "cleared_" + state, "serializer",
            snapshot(later, end, old_revision, start, early_build, jobs=[current]),
            value, dict(value, verification_history=[]), "A later attempt discards older recorded check events.",
            absent_or_null=["evidence"])

    current_evidence = {"before": {"exit": 1, "checks": [True, False]},
                        "after": {"exit": 0, "checks": [False, True]}}
    later_checks = [
        dict(check, id=11+position, attempt=2, status="passed" if passed else "failed",
             detail=dict(check["detail"], case=label, build=10, attempt=2, passed=passed))
        for position, (label, passed) in enumerate((("right", True), ("left", False)))
    ]
    full_history = history + [dict(position=i, attempt=2, build=10, phase="baseline",
                                   passed=e["detail"]["passed"]) for i, e in enumerate(later_checks)]
    current_events = [fields(e) for e in (early_build, start, end, later, *later_checks)]
    add("A04", "current_evidence_is_not_history", "serializer",
        snapshot(later, end, old_revision, start, early_build, *later_checks,
                 jobs=[dict(job, state="building", attempt=2, evidence=current_evidence)]),
        {"events": current_events, "evidence": current_evidence, "verification_history": full_history},
        {"events": current_events, "verification_history": full_history,
         "evidence": {**current_evidence, "before": {"exit": 1, "checks": [False]}}},
        "The earlier failed verification result replaces the current attempt's evidence.")

    unsafe = 2**53
    secret_event = dict(build, detail={"prompt": marker})
    reject("A05", "empty_journal", snapshot())
    for name, changes in (
        ("uppercase_run", {"run_id": "A"*64}), ("short_run", {"run_id": "a"*63}),
        ("unsafe_event_id", {"id": unsafe}),
        ("string_event_id", {"id": "7"}), ("null_event_id", {"id": None}),
        ("unsafe_event_attempt", {"attempt": unsafe}), ("string_event_attempt", {"attempt": "1"}),
    ):
        reject("A05", name, snapshot(dict(secret_event, **changes)))
    nonhex_secret = "private_synthetic_run_id".ljust(64, "z")
    add("A05", "reject_nonhex_run", "reject", snapshot(dict(secret_event, run_id=nonhex_secret)),
        {"alerts": 1, "downloads": 0}, {"alerts": 0, "downloads": 1},
        "The exporter accepts nonhex journal identity.", forbidden_text=[nonhex_secret])
    reject("A05", "missing_run", snapshot({k:v for k,v in secret_event.items() if k != "run_id"}))
    reject("A05", "missing_event_id", snapshot({k:v for k,v in secret_event.items() if k != "id"}))
    reject("A05", "mixed_run", snapshot(secret_event, dict(secret_event, id=8, run_id="b"*64)))
    reject("A05", "duplicate_event", snapshot(secret_event, dict(secret_event, status="failed")))
    for name, changes in (
        ("unsafe_job_id", {"id": unsafe}), ("string_job_id", {"id": "41"}),
        ("unsafe_revision", {"revision": unsafe}), ("string_revision", {"revision": "2"}),
        ("unsafe_job_attempt", {"attempt": unsafe}), ("null_job_id", {"id": None}),
    ):
        selected = dict(job, **changes)
        reject("A05", name, snapshot(dict(secret_event, job=selected["id"], revision=selected["revision"]),
                                     jobs=[selected]))
    missing_id = {k: v for k, v in held.items() if k != "id"}
    reject("A05", "missing_job_id", snapshot({k: v for k, v in filed.items() if k != "job"}, build, jobs=[missing_id, job]))
    second_missing_id = dict(missing_id, task="Second malformed job")
    add("A05", "reject_second_missing_job_id", "reject",
        snapshot({k: v for k, v in filed.items() if k != "job"}, build,
                 jobs=[missing_id, second_missing_id, job], export_job_index=1, sample=marker),
        {"selected": True, "alerts": 1, "downloads": 0},
        {"selected": False, "alerts": 0, "downloads": 0},
        "Clicking the second malformed card opens the first one instead.", forbidden_text=[marker])
    add("A05", "unrelated_event_control", "download",
        snapshot(dict(build, id=1, revision=1, run_id=None), dict(build, id=2, job=77, run_id=None), build),
        {"events": [fields(build)]}, {"driver_failure": "alert_or_missing_download"},
        "An unrelated row invalidates a selected job's valid journal, so the download driver would fail.")

    for name, changes in (
        ("detail_revision", {"revision": 3}), ("detail_attempt", {"attempt": 2}), ("unsafe_build", {"build": unsafe}),
        ("missing_build", {"build": None}), ("unknown_build", {"build": 99}),
    ):
        reject("A06", name, snapshot(build, dict(check, detail={**check["detail"], **changes, "label": marker})))
    for name, changes in (
        ("later_build", {"id": 9, "created": 1700000009}), ("not_building", {"kind": "filed"}),
        ("foreign_job", {"job": 77}), ("foreign_revision", {"revision": 3}),
        ("foreign_run", {"run_id": "b"*64}), ("foreign_attempt", {"attempt": 2}),
    ):
        reference = dict(check, detail={**check["detail"], "build": changes["id"]}) if "id" in changes else check
        if name == "foreign_run":
            add("A06", "reject_foreign_run", "reject", snapshot(dict(build, **changes), reference, sample=marker),
                {"alerts": 1, "downloads": 0}, {"alerts": 0, "downloads": 1},
                "An exporter drops both run fences: the selected journal admits mixed runs and "
                "the verification lookup accepts a building record from the wrong run.",
                forbidden_text=[marker])
        else:
            reject("A06", name, snapshot(dict(build, **changes), reference))
    verified = {"verification_history": [dict(position=0, attempt=1, build=7, phase="baseline", passed=False)]}
    add("A06", "prior_build_control", "download", snapshot(build, check), verified,
        {"verification_history": []}, "A valid earlier build loses its verification check.")

    planner_entry = timeline[0]
    for name, entries in (
        ("absent", []), ("foreign_revision", [dict(planner_entry, revision=1)]),
        ("missing_later_id", [planner_entry, {k:v for k,v in planner_entry.items() if k != "run_id"}]),
        ("uppercase", [dict(planner_entry, run_id="B"*64)]),
        ("malformed", [dict(planner_entry, run_id="b"*63)]),
        ("mixed", [planner_entry, dict(planner_entry, run_id="c"*64)]),
    ):
        add("A07", "planner_" + name, "serializer", snapshot(build, planner_timelines={"41": entries}),
            {"run_id": build["run_id"], "events": [fields(build)]},
            {"run_id": build["run_id"], "events": [fields(build)], "planner": {}},
            "Invalid planner identity adds planner data to the journal.", absent=["planner"])
    valid_stage = {k: planner_entry[k] for k in ("stage", "status", "attempt", "timestamp")}
    foreign_stage = dict(valid_stage, timestamp="2026-01-02 00:00:00+00")
    add("A07", "planner_filters_foreign_revision", "serializer", snapshot(
        build, planner_timelines={"41": [{**planner_entry, **foreign_stage, "revision": 1}, planner_entry]}),
        {"planner": {"run_id": planner_entry["run_id"], "timeline": [valid_stage]}},
        {"planner": {"run_id": planner_entry["run_id"], "timeline": [valid_stage, foreign_stage]}},
        "Planner history includes a foreign revision.")

    tagged = {k: marker for k in ("credentials", "prompt", "review", "diff", "logs", "approval")}
    digest_key = "e" * 64
    private_job = dict(job, **tagged, task=marker, ticket=marker, evidence={
        **job["evidence"], **tagged, "before": {"exit": 1, "checks": {digest_key: False, "right": True}}})
    private_timeline = [dict(planner_entry, **tagged, request_id=marker)]
    safe_document = {
        "job_id": 41, "revision": 2, "run_id": build["run_id"], "outcome": "complete",
        "requirements": {"job_id": 41, "revision": 2}, "events": [fields(build)], "approvals": [],
        "planned_checks": [0, 1], "verification_history": [],
        "evidence": {**completed["evidence"], "before": {"exit": 1, "checks": [False, True]},
                     "after": {"exit": 0, "checks": [True, True]}},
        "planner": {"run_id": planner_entry["run_id"], "timeline": [valid_stage]},
    }
    add("A09", "private_markers", "serializer", snapshot(dict(build, detail=tagged), jobs=[private_job],
        planner_timelines={"41": private_timeline}), safe_document,
        {**safe_document, "evidence": {**safe_document["evidence"], digest_key: False}},
        "A digest-shaped private check-map key is copied into an unapproved evidence field.",
        forbidden_text=[marker, digest_key], exact=True)
    add("A09", "private_outcome", "serializer", snapshot(build, jobs=[dict(job, state=marker)]),
        {"error": True}, {"job_id": 41, "outcome": marker},
        "An unsafe job state is copied into the output instead of rejecting the export.",
        forbidden_text=[marker])
    for field in ("stage", "status"):
        add("A09", "private_event_" + field, "serializer", snapshot(dict(build, **{field: marker})),
            {"error": True}, {"events": [dict(fields(build), **{field: marker})]},
            "An unsafe journal " + field + " appears in the export.", forbidden_text=[marker])
        add("A09", "private_planner_" + field, "serializer",
            snapshot(build, planner_timelines={"41": [dict(planner_entry, **{field: marker})]}),
            {"job_id": 41, "events": [fields(build)]},
            {"job_id": 41, "events": [fields(build)], "planner": {
                "run_id": planner_entry["run_id"], "timeline": [dict(valid_stage, **{field: marker})]}},
            "An unsafe planner " + field + " appears in the export.", absent=["planner"], forbidden_text=[marker])
    return cases


def export_regression_probe(grants, source, code):
    """Independent, deterministic checks for phase ordering and complete planner history."""
    policy.require(grants, "dev_test", "tool")
    policy.require(grants, "dev_read", "tool")
    stages = planner_stages(source)
    probe = EXPORT_BROWSER.split("const results = [];")[0] + "\n" + code + """
const selected = jobs[0], build = events.find(event => event.kind === "building");
const input = {jobs:[selected], events:[build]};
selected.evidence.before.checks = {A:false,B:true};
selected.evidence.after.checks = {B:true,A:false};
for (const [phase, verdicts] of [["baseline", selected.evidence.before.checks],
                                 ["candidate", selected.evidence.after.checks]]) {
  for (const [label, verdict] of Object.entries(verdicts)) {
    for (const passed of [null, verdict]) {
      input.events.push({...build,id:build.id+input.events.length,kind:"verification check",
        stage:"tester",status:passed === null ? "running" : passed ? "passed" : "failed",
        detail:{revision:build.revision,attempt:build.attempt,build:build.id,phase,case:label,passed}});
    }
  }
}
const stages = JSON.parse(fs.readFileSync(0,"utf8"));
const entries = stages.map((stage,index)=>({stage,request_id:selected.ticket,revision:selected.revision,
  run_id:build.run_id,status:"passed",attempt:1,timestamp:"2026-01-01 00:00:00."+String(index*10000).padStart(6,"0")+"+00"}));
input.planner_timelines = {[selected.id]: [...entries].reverse()};
const before = JSON.stringify(input);
const doc = serializeJobExport(input,selected.id);
assert.equal(JSON.stringify(input),before);
const rows = doc.verification_history.filter(row=>row.phase==="candidate");
const positions = rows.map(row=>row.position);
const verdicts = rows.filter(row=>row.passed!==null).map(row=>doc.evidence.after.checks[row.position]);
const history = doc.planner?.timeline || [];
const a04 = JSON.stringify(positions)==="[0,0,1,1]" && JSON.stringify(verdicts)==="[true,false]";
const a07 = history.length===entries.length && history.every((row,i)=>row.stage===entries[i].stage &&
  row.status===entries[i].status && row.timestamp===entries[i].timestamp);
console.log(JSON.stringify({A04:a04,A07:a07,positions,verdicts,planner_entries:history.length}));
"""
    runner = developer.WORKSPACE + """
import subprocess
subprocess.run(["node","-e",data["probe"]],input=json.dumps(data["stages"]),text=True,check=True,timeout=10)
"""
    result = developer.sandbox(grants["images"]["developer"]["image"],
                               {"files": {}, "probe": probe, "stages": stages}, runner)
    if result.returncode or len(result.stdout) > 1024:
        raise ValueError("Export regression probe failed to execute")
    report = json.loads(result.stdout)
    report["passed"] = report["A04"] is True and report["A07"] is True
    report["expected_entries"] = len(stages)
    return report


def export_rejection_probe(grants, files):
    """Click on real Job cards for malformed identity and cross-build negative controls."""
    profile = policy.require(grants, "qa_test", "tool")
    paths = ("saarang/ui/app.js", "saarang/ui/index.html")
    if profile.get("browser") != "job_export" or not set(paths) <= set(grants["paths"]):
        raise PermissionError("Require approved browser assets")
    job = dict(id=41, revision=2, task="Control", state="held", attempt=1, ticket="story:fixture",
               executor="repository", story=True, approval="synthetic")
    base = dict(jobs=[job], events=[], mode="off", runner=True, desktop=True, generation=1,
                sample="Sample", repository="owner/project", pending_creations=[], linear_retries={})
    missing = {**job}
    del missing["id"]
    event = dict(job=41, revision=2, attempt=1, run_id="a"*64, created=1700000001)
    build = dict(event, id=2, kind="building", stage="developer", status="running")
    verdict = dict(event, id=3, kind="verification check", stage="tester", status="passed",
                   detail=dict(revision=2, attempt=1, build=2, passed=True, phase="candidate", case="test"))
    cases = [dict(base, jobs=[missing], events=[dict(event, id=1, kind="filed", stage="intake", status="accepted")]),
             dict(base, events=[build, dict(verdict, detail={**verdict["detail"], "build": 99})]),
             dict(base, events=[dict(build, job=77), verdict])]
    data = {"files": {key: files[key] for key in paths}, "inputs": cases, "browser": export_runner()}
    result = developer.sandbox(grants["images"]["developer"]["image"], data, developer.WORKSPACE + """
import subprocess
result = subprocess.run(["node", "--v8-pool-size=1", "-e", data["browser"]], input=json.dumps(data["inputs"]),
                        capture_output=True, text=True, timeout=25)
if result.returncode:
    print(result.stderr.rsplit("\\n", 1)[-1][:100])
    sys.exit(1)
print(result.stdout[:4096])
""")
    if result.returncode:
        match = re.fullmatch(r"(browser_launch|page_load|job_navigation|download|side_effects):([0-2]):"
                             r"(selection_lost|timeout|renderer_startup|navigation_startup|assertion|other)",
                             result.stdout.strip())
        if match:
            return {"stage": match[1], "case": int(match[2]), "kind": match[3]}
        return {"stage": "rejection_probe"}
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or len(rows) != len(cases):
        raise ValueError("Missing browser rejection results")
    for index, row in enumerate(rows):
        if (row.get("downloads") != 0 or len(row.get("alerts", [])) != 1 or
                not row["alerts"][0].strip() or "synthetic" in row["alerts"][0].lower()):
            return {"stage": "rejection", "case": index}
    return None


def export_runner():
    browser, _ = EXPORT_BROWSER.rsplit("(async()=>{", 1)
    runner = "const collectBytes=true;\n" + browser + """
let caseIndex=0;
(async()=>{
  const inputs=JSON.parse(fs.readFileSync(0,"utf8"));
  const session={browser:await launch()};
  try {
    if (inputs === null) {
      await check(session,jobs[0],false);
      await check(session,jobs[1],false);
      await check(session,jobs[0],true);
    } else if (!Array.isArray(inputs)) {
      results.push(await check(session,inputs.jobs[0],false,inputs,false,true));
    } else {
      await rejectBatch(session,inputs);
    }
  } finally {await session.browser.close();}
  process.stdout.write(JSON.stringify(results));
})().catch(error=>{
  const message=String(error.message);
  const kind=error.name==="TimeoutError" ? "timeout" :
    error.name==="AssertionError" ? "assertion" :
    message.includes("ERR_ABORTED") ? "aborted" :
    message.includes("ERR_FAILED") ? "request_failed" :
    message.includes("ERR_INSUFFICIENT_RESOURCES") ? "resources" :
    message.includes("closed") ? "closed" :
    message.includes("crashed") ? "crashed" :
    error.name==="TypeError" ? "type_error" :
    error.message==="renderer_startup" ? "renderer_startup" :
    error.message==="navigation_startup" ? "navigation_startup" :
    error.message==="selection_lost" ? "selection_lost" : "other";
  process.stderr.write(stage+":"+caseIndex+":"+kind);
  process.exitCode=1;
});
"""
    return runner


def export_support():
    """Standalone local test drivers for the assigned Python file. No product logic."""
    runner = export_runner()
    return '''
import functools
import shutil

@functools.lru_cache(maxsize=1)
def _export_ready():
    if not shutil.which("node"):
        return False
    probe = """
try { require.resolve("playwright"); }
catch (error) {
  if (error.code === "MODULE_NOT_FOUND") process.exit(2);
  throw error;
}
require("playwright").chromium.launch({timeout: 5000}).then(browser => browser.close()).catch(error => {
  if (error.message.includes("Executable doesn't exist at")) process.exit(2);
  throw error;
});
"""
    result = subprocess.run(["node", "-e", probe], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, timeout=10)
    if result.returncode == 2:
        return False
    result.check_returncode()
    return True

def _export_node(script, data):
    result = subprocess.run(["node", "--v8-pool-size=1", "-e", script], input=json.dumps(data), capture_output=True,
                            text=True, cwd=Path(__file__).resolve().parents[1], timeout=25)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, "node", stderr=result.stderr[-4096:])
    return json.loads(result.stdout)

@functools.lru_cache(maxsize=1)
def _export_downloads():
    return [json.loads(record["raw"]) for record in _export_node(_EXPORT_BROWSER, None)]

def _export_rejections(snapshots):
    return _export_node(_EXPORT_BROWSER, snapshots)

def _export_control(snapshot):
    return _export_node(_EXPORT_BROWSER, snapshot)[0]

def _export_serialize(snapshot, job):
    text = (Path(__file__).resolve().parents[1] / "saarang/ui/app.js").read_text()
    block = text.split("// BEGIN JOB EXPORT\\n")[1].split("// END JOB EXPORT")[0]
    return _export_node(block + _EXPORT_SERIALIZER, [snapshot, job])

_EXPORT_SERIALIZER = r"""
const [snapshot,job] = JSON.parse(require("node:fs").readFileSync(0,"utf8"));
process.stdout.write(JSON.stringify(serializeJobExport(snapshot, job.id)));
"""
_EXPORT_BROWSER = ''' + repr(runner) + "\n"


def browser_evidence(grants, files, checks, *, inspect_fields=False):
    """The browser owns the download event. Candidate files cannot supply QA receipts."""
    profile = policy.require(grants, "qa_test", "tool")
    assigned = {c["id"]: c["test_case"] for c in checks}
    required = bool(set(assigned.values()) & set(EXPORT_CASES.values()))
    if not required and not profile.get("browser"):
        return None
    if profile.get("browser") != "job_export" or any(assigned.get(k) != v for k, v in EXPORT_CASES.items()):
        raise PermissionError("Require the approved browser profile and its three named checks")
    paths = ("saarang/ui/app.js", "saarang/ui/index.html")
    if not set(paths) <= set(grants["paths"]) or not set(paths) <= files.keys():
        raise PermissionError("Missing approved browser assets")
    assets = {k: files[k] for k in paths}
    runner = developer.WORKSPACE + """
import subprocess
result = subprocess.run(["node", "--v8-pool-size=1", "-e", data["browser"]], capture_output=True, timeout=45)
if len(result.stdout) > 4096:
    sys.exit(1)
sys.stdout.buffer.write(result.stdout)
sys.exit(result.returncode)
"""
    image = grants["images"]["developer"]["image"]
    try:
        script = "const inspectFields=true;\n" + EXPORT_BROWSER if inspect_fields else EXPORT_BROWSER
        result = developer.sandbox(image, {"files": assets, "browser": script}, runner)
        if len(result.stdout) > 4096:
            raise ValueError("Browser verification failed")
        records = json.loads(result.stdout)
        if result.returncode is None:
            raise ValueError("Browser verification did not finish")
        if result.returncode:
            allowed = {"browser_launch", "page_load", "job_navigation", "missing_planner_navigation", "download", "side_effects",
                       "parse", "privacy", "identity", "timeline", "planner_identity", "held_isolation",
                       "completed_evidence", "patch_control", "page_errors"}
            code = records.get("failure") if isinstance(records, dict) else None
            if isinstance(code, str) and code in allowed:
                raise BrowserFailure(code)
            raise ValueError("Browser verification failed")
        if not isinstance(records, list) or len(records) != 3:
            raise ValueError("Missing download records")
        fields = None
        if inspect_fields:
            fields = records[0].pop("fields", None) if isinstance(records[0], dict) else None
            if (not isinstance(fields, dict) or set(fields) != {"planned_commit", "input_base", "output_base",
                                                                 "output_candidate"}
                    or not all(type(value) is bool for value in fields.values())):
                raise ValueError("Invalid field observations")
        for item, expected in zip(records, [(41, 2, "complete", 7), (77, 3, "held", 2), (41, 2, "complete", 7)]):
            if (not isinstance(item, dict) or set(item) != {"id", "revision", "run_id", "outcome", "events", "digest", "bytes"}
                    or (item["id"], item["revision"], item["outcome"], item["events"]) != expected
                    or not all(type(item[k]) is int for k in ("id", "revision", "events", "bytes"))
                    or not 1 <= item["bytes"] <= 262144
                    or not all(re.fullmatch("[a-f0-9]{64}", item[k]) for k in ("run_id", "digest"))):
                raise ValueError("Invalid download record")
        first = hashlib.sha256(b"story:PRIVATE_SYNTHETIC_FIRST2").hexdigest()
        second = hashlib.sha256(b"story:PRIVATE_SYNTHETIC_SECOND3").hexdigest()
        if ([item["run_id"] for item in records] != [first, second, first]
                or records[0]["digest"] == records[1]["digest"]):
            raise ValueError("Download identity mismatch")
    except (ValueError, TypeError, OSError, TimeoutError, subprocess.TimeoutExpired):
        raise ValueError("Independent browser download verification failed") from None
    receipt = {"profile": "job_export", "candidate": policy.digest(files), "checks": list(EXPORT_CASES),
               "assets": policy.digest(assets), "downloads": records,
               "harness": hashlib.sha256(script.encode()).hexdigest()}
    if inspect_fields:
        receipt["fields"] = fields
    return receipt


def matches_fields(actual, expected):
    """Check selected object fields, ordered collection length and exact scalar types."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and matches_fields(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            matches_fields(a, b) for a, b in zip(actual, expected))
    return type(actual) is type(expected) and actual == expected


STORE_INPUT = """
from saarang import fixture
from saarang.store import Store
store = Store(pathlib.Path("fixture.sqlite"))
job_id = store.file(fixture.TASK, ticket="ABC-1")
if data["inputs"]["store_fixture"] == "review":
    generation = store.power("on")
    fixture.advance(store, generation)
    store.act(job_id, "approve", store.snapshot()["jobs"][0]["approval"])
    fixture.advance(store, generation)
data["inputs"] = store.snapshot()
"""


def observe_acceptance(grants, handoff, files, case):
    """Supply only the fixture inputs to a fresh sandbox. Compare outputs on the host."""
    paths = set(handoff["read_paths"]) - {c["test_file"] for c in handoff["checks"]}
    if not paths <= files.keys() or not paths <= set(grants["paths"]):
        raise PermissionError("Acceptance inputs exceed approved paths")
    assets = {key: files[key] for key in paths}
    data = {"files": assets, "inputs": case.inputs}
    if case.name in ("coverage_store_filed", "coverage_store_review"):
        data["verify_store_export"] = True
    if case.driver == "python":
        runner = developer.WORKSPACE + """
import importlib
spec = data["inputs"]
function = getattr(importlib.import_module(spec["module"]), spec["function"])
value = function(*spec["args"], **spec["kwargs"])
print(json.dumps(value, allow_nan=False))
"""
    else:
        if case.driver == "serializer":
            code = assets["saarang/ui/app.js"].split("// BEGIN JOB EXPORT\n")[1].split("// END JOB EXPORT")[0]
            data["driver"] = code + """
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const original = JSON.stringify(input);
let value, threw = false;
try { value = serializeJobExport(input, input.jobs[0].id); }
catch (error) { threw = true; value = {error:true}; }
if (JSON.stringify(input) !== original || (!threw && value?.error === true)) process.exit(1);
process.stdout.write(JSON.stringify([value]));
"""
        else:
            data["driver"] = export_runner()
            if case.driver == "reject":
                data["inputs"] = [case.inputs]
        setup = STORE_INPUT if case.driver == "serializer" and "store_fixture" in case.inputs else ""
        runner = developer.WORKSPACE + setup + """
import subprocess
result = subprocess.run(["node", "--v8-pool-size=1", "-e", data["driver"]], input=json.dumps(data["inputs"]),
                        capture_output=True, text=True, timeout=30)
if result.returncode:
    print(result.stderr[-100:])
    sys.exit(1)
rows = json.loads(result.stdout)
if len(rows) != 1:
    raise ValueError("Require one browser or serializer observation")
if data.get("verify_store_export"):
    # The fixture is generated by the pinned, read-only Store. Check actual event
    # tuples, approval pairs and identity without guessing dynamic timestamps.
    job = data["inputs"]["jobs"][0]
    events = sorted((e for e in data["inputs"]["events"]
                     if e.get("job") == job["id"] and e.get("revision") == job["revision"]),
                    key=lambda e: e["id"])
    approvals = [{"id": e["id"], "kind": e["kind"], "action": e["detail"]["action"]}
                 for e in events if (e["kind"], (e.get("detail") or {}).get("action"))
                 in (("approved", "approve"), ("complete", "accept_story"))]
    expect = {
        "job_id": job["id"], "revision": job["revision"], "run_id": events[0]["run_id"],
        "outcome": job["state"], "approvals": approvals,
        "events": [{k: e[k] for k in ("id", "stage", "status", "created", "attempt")} for e in events],
    }
    actual = rows[0]
    if not isinstance(actual, dict) or any(
            json.dumps(actual.get(k), sort_keys=True) != json.dumps(v, sort_keys=True) for k,v in expect.items()):
        raise ValueError("Export does not match the Store journal")
print(json.dumps(rows[0]))
"""
    result = developer.sandbox(grants["images"]["developer"]["image"], data, runner)
    if result.returncode and case.driver in ("download", "reject"):
        failure = re.fullmatch(r"(browser_launch|page_load|job_navigation|control_navigation|download|"
                               r"side_effects|parse):\d+:(timeout|type_error|assertion|selection_lost|"
                               r"renderer_startup|navigation_startup|other)", result.stdout.strip())
        if failure:
            raise BrowserFailure("_".join(failure.groups()))
    if result.returncode != 0 or len(result.stdout) > 262144:
        raise ValueError("Acceptance fixture did not complete")
    observed = json.loads(result.stdout)
    if case.driver == "reject":
        alerts = observed["alerts"]
        if not isinstance(alerts, list) or any(not isinstance(alert, str) or not alert.strip() for alert in alerts):
            raise ValueError("Missing rejection alert")
        if contains_marker(alerts, case.forbidden_text):
            raise BrowserFailure("sensitive_rejection_alert")
        outcome = {"alerts": len(alerts), "downloads": observed["downloads"]}
        if "export_job_index" in case.inputs:
            outcome["selected"] = observed.get("selected") is True
        return outcome
    return observed


def observation(value):
    """Bound trace values. Only numeric, boolean and null results are safe to echo verbatim."""
    if value is None or isinstance(value, (bool, int, float)):
        return {"value": value}
    return {"type": type(value).__name__, "length": len(value), "digest": policy.digest(value)}


def difference(expected, actual, path=()):
    """Report one concrete discrepancy, using only field names from the reviewed expectation."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(expected):
            if key not in actual:
                return {"path": [*path, key], "expected": observation(expected[key]), "observed": {"missing": True}}
            if not matches_fields(actual[key], expected[key]):
                return difference(expected[key], actual[key], (*path, key))
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        for index, (want, got) in enumerate(zip(expected, actual)):
            if not matches_fields(got, want):
                return difference(want, got, (*path, index))
    return {"path": list(path), "expected": observation(expected), "observed": observation(actual)}


def acceptance_evidence(db, run_id, handoff, suite, candidate, gate, step_id, status):
    """Validate the specific execution, including every reviewed fixture, across restarts."""
    row = db.execute("""
        SELECT s.details, e.payload, e.digest FROM planner_steps s JOIN agent_events e
          ON e.step_id=s.id AND e.run_id=s.run_id AND e.task_id=s.task_id
        WHERE s.run_id=%s AND s.task_id=%s AND s.id=%s AND s.step='test_acceptance'
          AND s.status=%s AND e.phase='finished' AND e.agent='tester'
    """, (run_id, handoff["task"], step_id, status)).fetchone()
    if not row or not suite:
        raise PermissionError("Missing independent acceptance evidence")
    details = row["details"]
    graph = any(case["driver"].startswith("graphify_") for case in suite["cases"])
    if graph:
        from . import graphify_observer, graphify_startup, startup_evidence
        sealed = db.execute("SELECT spec,spec_hash,approved_by FROM planner_runs WHERE id=%s",(run_id,)).fetchone()
        if not sealed["approved_by"] or policy.digest(sealed["spec"]) != sealed["spec_hash"]:
            raise PermissionError("Graphify evidence lacks its exact approved plan")
        pin = sealed["spec"]["execution"]["graphify_reader"]
        if (pin["observer"] != graphify_observer.pin()
                or not re.fullmatch(r"[0-9a-f]{64}",details.get("staged_snapshot",""))
                or row["payload"].get("review_inputs_digest") != policy.digest([pin, details["staged_snapshot"]])):
            raise PermissionError("Changed Graphify observer or snapshot binding")
    results = details.get("results", [])
    digest = policy.digest([step_id, gate, candidate, suite["digest"], results])
    if (details.get("gate") != gate or details.get("candidate") != candidate
            or details.get("suite_digest") != suite["digest"] or details.get("results_digest") != digest
            or row["payload"].get("results_digest") != digest or policy.digest(row["payload"]) != row["digest"]
            or row["payload"]["status"] != status or len(results) != len(suite["cases"])):
        raise PermissionError("Changed independent acceptance evidence")
    if (details.get("case_ids") != [case["name"] for case in suite["cases"]]
            or details.get("design_step") != suite["design_step"]
            or (status == "passed" and details.get("acceptance_ids") != [c["id"] for c in handoff["checks"]])):
        raise PermissionError("Incomplete independent acceptance coverage")
    for result, case in zip(results, suite["cases"]):
        if (result.get("case") != case["name"] or result.get("check_id") != case["check_id"]
                or result.get("fixture_digest") != policy.digest(case) or "observed" not in result
                or result.get("expected") != observation(case["expected"])
                or (result.get("passed") is not True and status == "passed")):
            raise PermissionError("Missing or mismatched independent fixture result")
        if graph and result["passed"]:
            check = next(item for item in handoff["checks"] if item["id"] == case["check_id"])
            design = AcceptanceCase.model_validate(case)
            graphify_observer.validate(check, design, "graphify_metadata")
            if (policy.digest(result.get("host_observation")) != policy.digest(design.expected)
                    or observation(result["host_observation"]) != result["observed"]):
                raise PermissionError("Missing verified Graphify observation")
            if design.inputs["scenario"] == "read_only":
                identity = [run_id, sealed["spec_hash"], handoff["task"], candidate, details["staged_snapshot"],
                            gate, step_id, case["name"]]
                startup_evidence.verify(result.get("startup"), graphify_startup.CONTROL, identity)
    bound = checklist.load(db, run_id, handoff)
    if bound:
        expected = checklist.mark(bound, suite["cases"], suite["digest"])
        if details.get("checklist") != expected or row["payload"].get("checklist") != expected:
            raise PermissionError("Execution checklist attestation changed")
    return results


def run_acceptance(db, run_id, grants, handoff, files, candidate, stage, *, evidence_base=None):
    """Replay the same independently reviewed fixtures at the task and integrated QA gates."""
    policy.require(grants, "qa_read", "tool")
    profile = policy.require(grants, "qa_test", "tool")
    suite = acceptance_snapshot(db, run_id, handoff, profile.get("browser"))
    if not suite:
        raise PermissionError("Missing reviewed independent tests")
    binding = None
    if profile.get("browser") == "graphify_metadata":
        from . import graphify_observer, graphify_view
        row = db.execute("SELECT spec,spec_hash,approved_by FROM planner_runs WHERE id=%s", (run_id,)).fetchone()
        spec = row["spec"]
        parent_hash = row["spec_hash"]
        binding = graphify_view.profile_binding(spec["source"], "repo", spec["request"]["repository"], grants)
        if (not row["approved_by"] or row["spec_hash"] != policy.digest(spec)
                or spec["execution"].get("graphify_reader") != binding):
            raise PermissionError("Graphify observer differs from the approved plan")
    trace = Trace(db, run_id)
    trace.memory = Memory(db, run_id, "tester", task_id=handoff["task"])
    with trace.step("test_acceptance", task_id=handoff["task"], gate=stage, candidate=candidate,
                    suite_digest=suite["digest"], case_ids=[c["name"] for c in suite["cases"]]) as step:
        bound = checklist.load(db, run_id, handoff)
        if bound:
            step.details["checklist"] = checklist.mark(bound, suite["cases"], suite["digest"])
        if binding:
            step.details["staged_snapshot"] = policy.digest(files)
            step.details["review_inputs_digest"] = policy.digest([binding, step.details["staged_snapshot"]])
        results = []
        for raw in suite["cases"]:
            case = AcceptanceCase.model_validate(raw)
            result = {"check_id": case.check_id, "case": case.name, "driver": case.driver,
                      "fixture_digest": policy.digest(raw),
                      "expected": observation(case.expected)}
            try:
                if binding:
                    check = next(check for check in handoff["checks"] if check["id"] == case.check_id)
                    actual = graphify_observer.observe(grants, handoff, files, check, case, binding)
                    result["host_observation"] = actual
                else:
                    actual = observe_acceptance(grants, handoff, files, case)
                result.update(observed=observation(actual), passed=accepts(case, actual))
                if binding and result["passed"] and case.inputs["scenario"] == "read_only":
                    from . import graphify_startup
                    identity = [run_id, parent_hash, handoff["task"], candidate, policy.digest(files),
                                stage, step.step_id, case.name]
                    startup = graphify_startup.observe(grants, files, spec, identity)
                    result["startup"] = startup
                    result["passed"] = startup["observed"] == graphify_startup.CONTROL["expected"]
                if not result["passed"]:
                    result.update(issue="incorrect_result", difference=difference(case.expected, actual))
            except BrowserFailure as error:
                result.update(passed=False, issue=error.code, observed={"error": error.code})
            except (ValueError, KeyError, IndexError, TypeError, subprocess.TimeoutExpired):
                result.update(passed=False, issue="execution_failed", observed={"error": "execution_failed"})
            results.append(result)
        digest = policy.digest([step.step_id, stage, candidate, suite["digest"], results])
        step.details.update(results=results, results_digest=digest, design_step=suite["design_step"])
        if bound:
            by_name = {item["case"]: item for item in results}
            rows = fixture_audit(bound, suite["cases"], suite["digest"])
            for row in rows:
                item = by_name[row["name"]]
                if item["passed"]:
                    status, why = "PASS", "observed_exact_expected"
                elif "error" in item["observed"]:
                    status, why = "NOT TESTED", "execution_unavailable"
                else:
                    status, why = "FAIL", "independent_assertion_failed"
                row.update(status=status, reason=why, evidence=digest)
            step.details["checklist_review"] = {"version": 1, "lane": "acceptance", "gate": stage,
                                                "task": handoff["task"], "plan": bound["plan"],
                                                "children": rows}
        if evidence_base is not None:
            binding = native_evidence.diagnostic(step.details, "native_binding", lambda:
                native_evidence.scope(db, run_id, evidence_base, files, grants))
            if binding:
                native_evidence.stamp(step, "developer" if stage == "developer" else "wave_qa", binding, results)

        failures = [item for item in results if not item["passed"]]
        if failures:
            step.details["failed_check_ids"] = sorted({f["check_id"] for f in failures})
            step.finish("failed", "independent_acceptance_failed")
        else:
            covered = {item["check_id"] for item in results}
            if covered != {check["id"] for check in handoff["checks"]}:
                raise PermissionError("Incomplete independent acceptance coverage")
            step.details["acceptance_ids"] = [c["id"] for c in handoff["checks"] if c["id"] in covered]
        return {"suite_digest": suite["digest"], "candidate": candidate, "gate": stage, "step_id": step.step_id,
                "results_digest": digest, "results": results,
                "case_ids": step.details["case_ids"], "passed": not failures, "failures": failures}



def graphify_bridge(db, run_id, tasks, receipts, snapshot, stage):
    """Only current, independently observed child results enter assertion processes."""
    if (stage not in ("developer", "qa") or not tasks or len(tasks) != len(receipts)
            or len({task["task"] for task in tasks}) != len(tasks)):
        raise PermissionError("Missing or ambiguous Graphify acceptance receipts")
    from .graphify_observer import assertion_aliases

    snapshot_digest = policy.digest(snapshot)
    aliases = assertion_aliases()
    checks, assertions = {}, {}
    check_owners, assertion_owners = {}, {}
    for task, receipt in zip(tasks, receipts, strict=True):
        suite = acceptance_snapshot(db, run_id, task, "graphify_metadata")
        if (not suite or not isinstance(receipt, dict) or type(receipt.get("step_id")) is not int
                or receipt.get("passed") is not True or receipt.get("failures") != []
                or receipt.get("gate") != stage or receipt.get("suite_digest") != suite["digest"]
                or receipt.get("case_ids") != [item["name"] for item in suite["cases"]]
                or stage == "qa" and receipt.get("candidate") != snapshot_digest):
            raise PermissionError("Missing or mismatched Graphify acceptance receipt")
        step_id, candidate = receipt["step_id"], receipt["candidate"]
        items = acceptance_evidence(db, run_id, task, suite, candidate, stage, step_id, "passed")
        event = db.execute("""SELECT details->>'staged_snapshot' AS snapshot FROM planner_steps
                              WHERE id=%s AND run_id=%s AND task_id=%s""",
                           (step_id, run_id, task["task"])).fetchone()
        if (event["snapshot"] != snapshot_digest
                or receipt.get("results_digest") != policy.digest([step_id, stage, candidate, suite["digest"], items])
                or policy.digest(items) != policy.digest(receipt.get("results"))):
            raise PermissionError("Graphify tests require fresh observations for the exact staged snapshot")
        named = {check["id"]: check["test_case"] for check in task["checks"]}
        for item in items:
            check_id = item["check_id"]
            name = named[check_id]
            owner = (task["task"], check_id)
            alias = aliases[name]
            if (check_owners.setdefault(check_id, owner) != owner
                    or assertion_owners.setdefault(alias, owner) != owner):
                raise PermissionError("Ambiguous Graphify observation within its identity namespace")
            checks.setdefault(check_id, []).append(item["host_observation"])
            assertions.setdefault(alias, []).append(item["host_observation"])
    return {"version": 1, "checks": checks, "assertions": assertions}



def verify(db, run_id, grants, skill, versions, handoffs, files, units, targets, final, *, evidence_base=None):
    """Use the immutable candidate and independently authorized test profile."""
    policy.require(grants, "qa_read", "tool")
    profile = policy.require(grants, "qa_test", "tool")
    policy.require(grants, "developer", "script")
    settings = policy.require(grants, "model", "tool")
    trace = Trace(db, run_id)
    tasks = [task["task"] for task in handoffs]
    memories = {task: Memory(db, run_id, "tester", task_id=task) for task in tasks}
    candidate = policy.digest(files)
    checks = [check for task in handoffs for check in task["checks"]]
    test = profile["test_file"]
    if set(files) != set(grants["paths"]) or test not in files:
        raise PermissionError("Tester requires the approved snapshot and protected suite")
    if any(task["developer_image"] != grants["images"]["developer"] for task in handoffs):
        raise PermissionError("Tester image changed")
    gate = {"task": "integration", "developer": "tester", "base_commit": handoffs[0]["base_commit"],
            "checks": checks, "unit_tests": units}
    if len(handoffs) == 1 and handoffs[0].get("issue_retries"):
        gate["issue_retries"] = handoffs[0]["issue_retries"]

    def security(state):
        with trace.step("security_scan", candidate=candidate, tasks=tasks) as step:
            report = scan(grants, files)
            step.details.update(report)
            if not report["passed"]:
                step.finish("blocked", "security_threshold")
                return {"receipt": {"passed": False, "security": report}}
            return {"receipt": {"security": report}}

    def native_scope(record):
        if evidence_base is not None:
            return native_evidence.diagnostic(record, "native_scope", lambda:
                native_evidence.scope(db, run_id, evidence_base, files, grants))
        return None

    def regression(state):
        with trace.step("test_wave", candidate=candidate, tasks=tasks, skills=versions) as step:
            graphify = profile.get("browser") == "graphify_metadata"
            independent = None
            options = {}
            if graphify:
                independent = [run_acceptance(db, run_id, grants, task, files, candidate, "qa", evidence_base=evidence_base)
                               for task in handoffs]
                if not all(item["passed"] for item in independent):
                    raise ValueError("Independent Graphify browser/HTTP or startup acceptance failed")
                options["observations"] = graphify_bridge(db, run_id, handoffs, independent, files, "qa")
                if not any(item.get("startup") for execution in independent for item in execution["results"]):
                    raise PermissionError("Graphify QA needs the separate startup and protected Store lane")
            suite_gate = {**gate, "task_checks_only": True} if graphify else gate
            receipt = developer.run_suite(grants, suite_gate, files, {}, test, ("qa_read", "qa_test"), **options)
            receipt["candidate"] = candidate
            if "browser_replay" in receipt:
                step.details["browser_replay"] = receipt["browser_replay"]
            step.details.update(acceptance_ids=receipt["acceptance_ids"], units=receipt["unit_count"],
                                test_timings=receipt["test_timings"])
            if receipt["passed"] is not True:
                step.details["diagnostic"] = receipt["diagnostic"]
                step.details["failed_check_ids"] = [
                    checks[item["index"]]["id"] for item in receipt["diagnostic"]["failures"]
                    if item.get("index") is not None and item["index"] < len(checks)]
                raise ValueError("Independent regression or acceptance checks failed")
            if independent is None:
                independent = [run_acceptance(db, run_id, grants, task, files, candidate, "qa", evidence_base=evidence_base)
                               for task in handoffs]
            if binding := native_scope(step.details):
                verdicts = {}
                for task, item in zip(handoffs, independent, strict=True):
                    native_evidence.diagnostic(verdicts, task["task"], lambda:
                        native_evidence.acceptance(db, "wave_qa", binding, task,
                            acceptance_snapshot(db, run_id, task, profile.get("browser")),
                            candidate, item["step_id"], "passed" if item["passed"] else "failed", "scenario_design"))
                step.details["native_qa_handoff"] = verdicts
            if not all(item["passed"] for item in independent):
                raise ValueError("Independent acceptance failed in QA")
            receipt["independent_acceptance"] = independent
            return {"receipt": {**state["receipt"], **receipt}}

    def browser(state):
        with trace.step("test_browser", candidate=candidate, tasks=tasks) as step:
            try:
                evidence = browser_evidence(grants, files, checks)
            except BrowserFailure as error:
                step.details.update(failure=error.code)
                raise
            if not evidence:
                raise ValueError("Missing independent browser evidence")
            step.details.update(evidence)
            return {"receipt": {**state["receipt"], "browser": evidence}}

    def design(state):
        retry = state.get("retry", False)
        model = tools.Model({"name": settings.get("name", tools.DEFAULT_MODEL)})
        with trace.step("test_design", candidate=candidate, model=model.name, skills=versions) as step:
            step.reader = memories[tasks[0]]
            contracts = [{key: task[key] for key in ("task", "action", "requirements", "checks", "read_paths")}
                         for task in handoffs]
            feeds = [memories[task["task"]].task_feed(task) for task in handoffs]
            step.details["episode_ids"] = {feed["task_id"]: [item["id"] for item in feed["episodes"]]
                                           for feed in feeds}
            interfaces = {path: [node.name + "(" + ast.unparse(node.args) + ")"
                                 for node in ast.parse(files[path]).body if isinstance(node, ast.FunctionDef)]
                          for path in {p for task in handoffs for p in task["write_paths"]}
                          if path.endswith(".py") and path not in {c["test_file"] for c in checks}}
            if profile.get("browser") == "graphify_metadata":
                interfaces["saarang_observations"] = [
                    "Use cases_for(check_id) for the current plan's assigned check ID. "
                    "Use assertions_for(alias) only for a fixed retained assertion alias. "
                    "Both return only verified observations for this snapshot."]
            if "browser" in state["receipt"]:
                interfaces["saarang_browser.py"] = [
                    "Use 'from saarang_browser import downloads' in independent unittest methods. "
                    "This public test fixture contains actual parsed Chromium download summaries from "
                    "the completed job (41, revision 2, 7 events), held job (77, revision 3, 2 events), "
                    "then job 41 with a missing first planner ID. Each dict has id: int, revision: int, "
                    "run_id: str, outcome: str, events: int, digest: str, bytes: int. Events and bytes "
                    "are integer counts. Compare events directly to the expected integer, for example "
                    "self.assertEqual(downloads[0]['events'], 7). Do not call len() on either count. "
                    "Test the observations directly. No product Python export API is assumed."
                ]
            try:
                result = model.structured(Scenarios, skill + " Map each task ID to an array of bare method names "
                                          "in cases, for example T1 maps to [test_price]. Define each named "
                                          "method inside a unittest.TestCase class and call self.assertEqual "
                                          "directly inside each method. Return the complete module in source.",
                                          {"contracts": contracts, "task_feeds": feeds, "interfaces": interfaces,
                                           "feedback": state.get("issue"),
                                           "metrics": [metric.model_dump() for metric in targets]},
                                          effort="medium" if retry else "low")
                validate_scenarios(result, tasks)
            except (project.InvalidModelOutput, ValueError, SyntaxError) as error:
                if retry:
                    raise ValueError("Independent test design failed twice") from error
                step.finish("failed", "invalid_scenario_design")
                return {"retry": True, "issue": "Use exact task IDs, distinct bare test_ names and direct assertions."}
            step.details["cases"] = result.cases
            designed = result.model_dump()
            if binding := native_scope(step.details):
                native_evidence.stamp(step, "scenario_design", binding, designed)
            return {"scenarios": designed, "design_step": step.step_id, "retry": False}

    def scenarios(state):
        path = "test_saarang_independent.py"
        if path in files:
            raise PermissionError("Independent test filename collides with the repository")
        cases = state["scenarios"]["cases"]
        suite = {**gate, "checks": [{"test_file": path, "test_case": name}
                                     for assigned in cases.values() for name in assigned],
                 "unit_tests": [], "task_checks_only": True}
        modules = {path: state["scenarios"]["source"]}
        if "browser" in state["receipt"]:
            if "saarang_browser.py" in files:
                raise PermissionError("Browser fixture filename collides with the repository")
            modules["saarang_browser.py"] = "downloads = " + repr(state["receipt"]["browser"]["downloads"])
        with trace.step("test_scenarios", candidate=candidate, cases=cases) as step:
            binding = native_scope(step.details)
            if binding:
                def resolve_design():
                    parsed = evidence.consumer_round_trip(state["scenarios"], Scenarios.model_validate)
                    validate_scenarios(parsed, tasks)
                    return native_evidence.aggregate(db, "scenario_design", binding, state["design_step"],
                                                     parsed.model_dump(), "scenario_execution")
                native_evidence.diagnostic(step.details, "native_design_handoff", resolve_design)

            options = {}
            if profile.get("browser") == "graphify_metadata":
                options["observations"] = graphify_bridge(
                    db, run_id, handoffs, state["receipt"]["independent_acceptance"], files, "qa")
            result = developer.run_suite(grants, suite, files, modules,
                                         test, ("qa_read", "qa_test"), **options)
            if result["passed"] is not True:
                step.details["diagnostic"] = result["diagnostic"]
                step.finish("failed", "independent_scenario_failure")
                raise ValueError("Independent scenarios failed")
            step.details["output_digest"] = result["output_digest"]
            digest = policy.digest(state["scenarios"])
            reference = {}
            if binding:
                native_evidence.stamp(step, "scenario_execution", binding,
                                      [digest, cases, result["output_digest"]])
                reference = {"native_scenario": [step.step_id, result["output_digest"]]}
            return {"receipt": {**state["receipt"], **reference, "independent_cases": cases,
                               "scenario_digest": digest}}

    def measure(state):
        with trace.step("measure", candidate=candidate) as step:
            values = developer.measure(grants, files, targets, capability="qa_test")
            step.details["metrics"] = values
            if len(values) != len(targets) or not all(item["passed"] is True for item in values):
                raise ValueError("Approved metric threshold failed")
            return {"receipt": {**state["receipt"], "metrics": values}}

    graph = StateGraph(State)
    graph.add_node("security", security)
    graph.add_node("regression", regression)
    graph.add_edge(START, "security")
    graph.add_conditional_edges("security", lambda s: "regression" if s["receipt"]["security"]["passed"]
                                else END, ["regression", END])
    if final:
        graph.add_node("design", design)
        graph.add_node("scenarios", scenarios)
        if profile.get("browser") == "job_export" or set(EXPORT_CASES.values()) & {c["test_case"] for c in checks}:
            graph.add_node("browser", browser)
            graph.add_edge("regression", "browser")
            graph.add_edge("browser", "design")
        else:
            graph.add_edge("regression", "design")
        graph.add_conditional_edges("design", lambda s: "design" if s["retry"] else "scenarios",
                                    ["design", "scenarios"])
        if targets:
            graph.add_node("measure", measure)
            graph.add_edge("scenarios", "measure")
            graph.add_edge("measure", END)
        else:
            graph.add_edge("scenarios", END)
    else:
        graph.add_edge("regression", END)
    # The outer graph counts waves. This graph needs up to six steps, including a design retry.
    try:
        result = graph.compile().invoke({}, {"recursion_limit": 8})["receipt"]
    except Exception:
        for memory in memories.values():
            memory.record("qa:blocked:" + candidate, "test_wave", "blocked", evidence_ref=candidate)
        raise
    for memory in memories.values():
        outcome = "passed" if result["passed"] else "blocked"
        key = "qa:" + candidate if result["passed"] else "qa:blocked:" + candidate
        memory.record(key, "test_wave", outcome, evidence_ref=candidate)
    return result
