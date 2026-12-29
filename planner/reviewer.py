"""Read-only review of one candidate against its approved handoff."""
import ast
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from saarang import project

from . import policy, tools
from .assertions import has_assertion
from .memory import Memory
from .trace import Trace


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    line: int = Field(ge=1)
    defect: str = Field(min_length=10, max_length=500)
    check_id: str | None = Field(default=None, max_length=64)
    issue: Literal["missing_behavior", "incorrect_result", "invalid_input", "regression",
                   "missing_test", "source_only_test", "privacy", "other"] = "other"
    condition: Literal["missing_later_id", "malformed_id", "mixed_ids", "repeated_case_label",
                       "superseded_revision", "later_attempt", "cleared_evidence", "phase_order",
                       "planner_stages", "invalid_timestamp", "case_digest", "planned_commit"] | None = None


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    findings: list[Finding] = Field(max_length=10)


class State(TypedDict, total=False):
    findings: list
    retry: bool
    model: str
    correction: dict


REVIEW_CASES = {
    "test_export_completed_browser_download": {
        "case_digest": "Check valid before.case_digest and after.case_digest references on repository evidence.",
    },
    "test_export_privacy_allowlist_unit": {
        "planned_commit": "Check a valid plan.commit with missing evidence. Keep the planned reference "
                          "separate from observed build evidence and reject unapproved values.",
    },
    "test_export_revision_and_attempt_isolation": {
        "phase_order": "Compare the same two checks in opposite baseline and candidate order within one build. "
                       "Inspect positional identity across phases, including start and verdict pairs.",
    },
    "test_export_planner_identity_subtests": {
        "planner_stages": "Use matching planner entries with valid run IDs and the context and validate "
                          "stages from the browser fixture. Check that both entries survive in order.",
    },
    "test_export_missing_first_planner_id_browser": {
        "invalid_timestamp": "Open the Job timeline with a matching planner entry whose timestamp is "
                             "a JSON object instead of a date. Check rendering and the journal download.",
    },
}


def feedback(handoff, findings, edits=None):
    """Use trusted acceptance text and a bounded issue type, never raw reviewer prose."""
    checks = {c["id"]: c for c in handoff["checks"]}
    result = []
    for finding in findings:
        check = checks.get(finding.get("check_id"))
        item = {"path": finding["path"], "line": finding["line"], "issue": finding.get("issue", "other")}
        if check:
            item.update(check_id=check["id"], when=check["when"], expect=check["expect"])
            condition = finding.get("condition")
            case = REVIEW_CASES.get(check.get("test_case"), {}).get(condition)
            if case:
                item.update(condition=condition, reproduction=case)
            if condition and condition in {
                "test_export_planner_identity_subtests": {"missing_later_id", "malformed_id", "mixed_ids"},
                "test_export_revision_and_attempt_isolation": {"repeated_case_label", "superseded_revision",
                                                               "later_attempt", "cleared_evidence"},
            }.get(check.get("test_case"), ()):
                item["condition"] = condition
        else:
            item["checks"] = [c["id"] for c in handoff["checks"] if c["test_file"] == finding["path"]]
        if edits and finding["path"] == "saarang/ui/app.js":
            lines = edits[finding["path"]].splitlines()
            if "// BEGIN JOB EXPORT" in lines and "// END JOB EXPORT" in lines:
                start = lines.index("// BEGIN JOB EXPORT") + 1
                if start < finding["line"] <= lines.index("// END JOB EXPORT"):
                    item["previous_ui_function_line"] = finding["line"] - start
        result.append(item)
    return result


def inspect_tests(source, edits, handoff):
    """Protect existing assertions and require an assertion for each named case."""
    findings = []
    for path in {check["test_file"] for check in handoff["checks"]}:
        old = ast.parse(source[path])
        new = ast.parse(edits.get(path, source[path]))
        methods = {}
        for node in ast.walk(new):
            if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
                continue
            if node.name in methods:
                findings.append({"path": path, "line": node.lineno, "defect": "Duplicate test " + node.name})
            methods[node.name] = node
        required = {check.get("test_case") for check in handoff["checks"] if check["test_file"] == path}
        for name in sorted(required - methods.keys() - {None}):
            findings.append({"path": path, "line": 1, "defect": "Missing required test " + name})
        for node in ast.walk(old):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                if node.name not in methods or ast.dump(methods[node.name]) != ast.dump(node):
                    findings.append({"path": path, "line": node.lineno, "defect": "Existing test changed or removed"})
        for name, node in methods.items():
            if not has_assertion(node):
                findings.append({"path": path, "line": node.lineno, "defect": "Missing assertion in " + name})
    return findings


def review(db, run_id, grants, skill, versions, handoff, source, edits, receipt):
    task = handoff["task"]
    trace = Trace(db, run_id)
    trace.memory = Memory(db, run_id, "reviewer", task_id=task)
    policy.require(grants, "review_read", "tool")
    settings = policy.require(grants, "model", "tool")
    if set(source) != set(handoff["read_paths"]) or not set(edits) <= set(handoff["write_paths"]):
        raise PermissionError("Review scope differs from handoff")
    digest = policy.digest(edits)
    if not receipt["passed"] or receipt["candidate"] != digest:
        raise ValueError("Review requires the exact tested candidate")

    def inspect(state):
        with trace.step("review_static", task_id=task, candidate=digest) as step:
            findings = inspect_tests(source, edits, handoff)
            if findings:
                step.details["findings"] = findings
                step.finish("blocked", "test_integrity")
            return {"findings": findings}

    def assess(state):
        retry = state.get("retry", False)
        model = tools.Model({"name": settings.get("name", tools.DEFAULT_MODEL)})
        with trace.step("review", task_id=task, candidate=digest, model=model.name, skills=versions) as step:
            limits = {path: len(text.splitlines()) for path, text in edits.items()}
            feed = trace.memory.task_feed(handoff)
            step.details["episode_ids"] = [item["id"] for item in feed["episodes"]]
            review_source = source
            if receipt.get("browser"):
                from .build import export_sources
                # Compare the two edited files against their originals and the actual data producers.
                review_source = {path: source[path] for path in edits}
            context = {"handoff": handoff, "source": review_source, "edits": edits, "line_limits": limits,
                       "task_feed": feed, "receipt": receipt}
            if receipt.get("browser"):
                from .tester import export_contract
                context["producers"] = export_sources(source)
                context["export_contract"] = export_contract()
            if retry:
                context["correction"] = state["correction"]
            try:
                verdict = model.structured(Verdict, skill + " Use only the supplied text. Do not use tools. "
                                           "Return an empty findings list if the change meets the contract. "
                                           "Report only actionable defects in edited files. Give each finding "
                                           "an approved check_id and issue category. For export findings, supply "
                                           "the matching condition from the schema only when the approved check "
                                           "requires that behavior. Treat export_contract.output_fields as the "
                                           "wire allowlist; producer fields do not become requirements merely "
                                           "because they exist in a snapshot. Do not require a case_digest or "
                                           "planned_commit field outside the approved wire contract. For A07 use "
                                           "missing_later_id, malformed_id, mixed_ids or planner_stages. "
                                           "For A04 use repeated_case_label, phase_order, superseded_revision, "
                                           "later_attempt or cleared_evidence. For A08 use invalid_timestamp "
                                           "when malformed planner timestamps prevent navigation. "
                                           "Cite one-based lines in the "
                                           "complete edited file within line_limits. On correction retain real "
                                           "defects and repair the references.",
                                           context, effort="medium" if retry or receipt.get("browser") else "low")
            except (project.InvalidModelOutput, ValidationError):
                if retry:
                    raise
                step.finish("failed", "invalid_review_response")
                return {"retry": True, "correction": {"reason": "Return a complete schema-valid verdict."}}
            findings = [item.model_dump() for item in verdict.findings]
            invalid = [i for i, item in enumerate(verdict.findings)
                       if item.path not in limits or item.line > limits[item.path]]
            if invalid:
                step.details["invalid_indices"] = invalid
                step.finish("failed", "invalid_review_location")
                if retry:
                    raise ValueError("Reviewer cited a location outside this candidate")
                return {"retry": True, "correction": {"reason": "Correct invalid locations in the full verdict.",
                        "invalid_indices": invalid, "previous_findings": [
                            {"issue": f.issue, "check_id": f.check_id if f.check_id in
                             {c["id"] for c in handoff["checks"]} else None,
                             "path": f.path if f.path in limits else None,
                             "line": f.line if f.path in limits and f.line <= limits[f.path] else None}
                            for f in verdict.findings]}}
            assigned = {c["id"] for c in handoff["checks"]}
            if any((f.check_id is not None and f.check_id not in assigned) or
                   (receipt.get("browser") and (not f.check_id or f.issue == "other"))
                   for f in verdict.findings):
                if retry:
                    raise ValueError("Reviewer cited an unassigned check")
                step.finish("failed", "invalid_review_check")
                return {"retry": True, "correction": {"reason": "Use approved check IDs and a specific issue.",
                                                       "previous_findings": [{"issue": f.issue}
                                                                             for f in verdict.findings]}}
            if retry and state["correction"].get("previous_findings") and not findings:
                raise ValueError("Corrected review dropped all previously reported defects")
            step.details["findings"] = findings
            if findings:
                step.finish("blocked", "changes_required")
            return {"findings": findings, "retry": False, "model": model.name}

    graph = StateGraph(State)
    graph.add_node("inspect", inspect)
    graph.add_node("assess", assess)
    graph.add_edge(START, "inspect")
    graph.add_conditional_edges("inspect", lambda s: END if s["findings"] else "assess", [END, "assess"])
    graph.add_conditional_edges("assess", lambda s: "assess" if s["retry"] else END, ["assess", END])
    result = graph.compile().invoke({})
    return {"passed": not result["findings"], "findings": result["findings"], "candidate": digest,
            "model": result.get("model"), "skills": versions}
