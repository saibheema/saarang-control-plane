"""Independent acceptance checks in disposable Docker workspaces."""
import ast
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, field_validator
from saarang import project

from . import developer, policy, tools
from .memory import Memory
from .trace import Trace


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
    retry: bool
    issue: str


def validate_scenarios(scenarios, tasks):
    names = [name for assigned in scenarios.cases.values() for name in assigned]
    if (set(scenarios.cases) != set(tasks) or not all(scenarios.cases.values()) or
            len(names) > 100 or len(names) != len(set(names))):
        raise ValueError("Require distinct independent scenarios for every task")
    tree = ast.parse(scenarios.source)
    methods = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    for name in names:
        if not name.startswith("test_") or name not in methods or not any(
                isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                and child.func.attr.startswith("assert") for child in ast.walk(methods[name])):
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


def verify(db, run_id, grants, skill, versions, handoffs, files, units, targets, final):
    """Use the immutable candidate and independently authorized test profile."""
    policy.require(grants, "qa_read", "tool")
    profile = policy.require(grants, "qa_test", "tool")
    policy.require(grants, "developer", "script")
    settings = policy.require(grants, "model", "tool")
    trace = Trace(db, run_id)
    tasks = [task["task"] for task in handoffs]
    candidate = policy.digest(files)
    checks = [check for task in handoffs for check in task["checks"]]
    test = profile["test_file"]
    if set(files) != set(grants["paths"]) or test not in files:
        raise PermissionError("Tester requires the approved snapshot and protected suite")
    if any(task["developer_image"] != grants["images"]["developer"] for task in handoffs):
        raise PermissionError("Tester image changed")
    gate = {"task": "integration", "developer": "tester", "base_commit": handoffs[0]["base_commit"],
            "checks": checks, "unit_tests": units}

    def security(state):
        with trace.step("security_scan", candidate=candidate, tasks=tasks) as step:
            report = scan(grants, files)
            step.details.update(report)
            if not report["passed"]:
                step.finish("blocked", "security_threshold")
                return {"receipt": {"passed": False, "security": report}}
            return {"receipt": {"security": report}}

    def regression(state):
        with trace.step("test_wave", candidate=candidate, tasks=tasks, skills=versions) as step:
            receipt = developer.run_suite(grants, gate, files, {}, test, ("qa_read", "qa_test"))
            receipt["candidate"] = candidate
            step.details.update(acceptance_ids=receipt["acceptance_ids"], units=receipt["unit_count"])
            if not receipt["passed"]:
                raise ValueError("Independent regression or acceptance checks failed")
            return {"receipt": {**state["receipt"], **receipt}}

    def design(state):
        retry = state.get("retry", False)
        model = tools.Model({"name": settings.get("name", "gpt-reserve" if retry else "gpt-6-luna")})
        with trace.step("test_design", candidate=candidate, model=model.name, skills=versions) as step:
            contracts = [{key: task[key] for key in ("task", "action", "requirements", "checks", "read_paths")}
                         for task in handoffs]
            interfaces = {path: [node.name + "(" + ast.unparse(node.args) + ")"
                                 for node in ast.parse(files[path]).body if isinstance(node, ast.FunctionDef)]
                          for path in {p for task in handoffs for p in task["write_paths"]}
                          if path.endswith(".py") and path not in {c["test_file"] for c in checks}}
            try:
                result = model.structured(Scenarios, skill + " Map each task ID to an array of bare method names "
                                          "in cases, for example T1 maps to [test_price]. Define each named "
                                          "method inside a unittest.TestCase class and call self.assertEqual "
                                          "directly inside each method. Return the complete module in source.",
                                          {"contracts": contracts, "interfaces": interfaces,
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
            return {"scenarios": result.model_dump(), "retry": False}

    def scenarios(state):
        path = "test_saarang_independent.py"
        if path in files:
            raise PermissionError("Independent test filename collides with the repository")
        cases = state["scenarios"]["cases"]
        suite = {**gate, "checks": [{"test_file": path, "test_case": name}
                                     for assigned in cases.values() for name in assigned],
                 "unit_tests": [], "task_checks_only": True}
        with trace.step("test_scenarios", candidate=candidate, cases=cases) as step:
            result = developer.run_suite(grants, suite, files, {path: state["scenarios"]["source"]},
                                         test, ("qa_read", "qa_test"))
            if not result["passed"]:
                raise ValueError("Independent scenarios failed")
            step.details["output_digest"] = result["output_digest"]
            return {"receipt": {**state["receipt"], "independent_cases": cases,
                               "scenario_digest": policy.digest(state["scenarios"])}}

    def measure(state):
        with trace.step("measure", candidate=candidate) as step:
            values = developer.measure(grants, files, targets, capability="qa_test")
            step.details["metrics"] = values
            if not all(item["passed"] for item in values):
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
    result = graph.compile().invoke({}, {"recursion_limit": 7})["receipt"]
    for task in tasks:
        memory = Memory(db, run_id, "tester", task_id=task)
        memory.record("qa:" + candidate, "test_wave", "passed" if result["passed"] else "blocked",
                      evidence_ref=candidate)
    return result
