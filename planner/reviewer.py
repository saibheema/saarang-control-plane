"""Read-only review of one candidate against its approved handoff."""
import ast
from typing import TypedDict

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


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    findings: list[Finding] = Field(max_length=10)


class State(TypedDict, total=False):
    findings: list
    retry: bool
    model: str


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
        model = tools.Model({"name": settings.get("name", "gpt-reserve" if retry else "gpt-6-luna")})
        with trace.step("review", task_id=task, candidate=digest, model=model.name, skills=versions) as step:
            try:
                verdict = model.structured(Verdict, skill + " Use only the supplied text. Do not use tools. "
                                           "Return an empty findings list if the change meets the contract. "
                                           "Report only actionable defects in edited files.",
                                           {"handoff": handoff, "source": source, "edits": edits,
                                            "history": trace.memory.recall(), "receipt": receipt},
                                           effort="medium" if retry else "low")
            except (project.InvalidModelOutput, ValidationError):
                if retry:
                    raise
                step.finish("failed", "invalid_review_response")
                return {"retry": True}
            findings = [item.model_dump() for item in verdict.findings]
            if any(item.path not in edits or item.line > len(edits[item.path].splitlines())
                   for item in verdict.findings):
                raise ValueError("Reviewer cited a location outside this candidate")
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
