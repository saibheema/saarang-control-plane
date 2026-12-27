"""Local pilot for isolated candidate checks and read-only merge previews."""
import hashlib
import json
import math
import operator
import re
import subprocess
import time
from uuid import uuid4

from . import images, policy


def verify_candidate(grants, handoff, snapshot, edits, *, trace=None):
    """When attached to a run, budget attempts and log the actual candidate checks."""
    if trace is None:
        return _verify_candidate(grants, handoff, snapshot, edits)
    task_id = handoff["task"]
    candidate = policy.digest(edits)
    with trace.step("sandbox", task_id=task_id, developer=handoff["developer"],
                    candidate=candidate, base=handoff["base_commit"]) as step:
        previous = trace.db.execute("""
            SELECT status,details->>'candidate' AS candidate FROM planner_steps
            WHERE run_id=%s AND task_id=%s AND step='sandbox' AND status<>'running'
            ORDER BY id""", (trace.run_id, task_id)).fetchall()
        if any(row["status"] == "passed" for row in previous):
            step.finish("stopped", "already_passed")
        elif any(row["status"] in ("stopped", "blocked") for row in previous):
            step.finish("stopped", "prior_terminal_result")
        elif len(previous) >= handoff["max_attempts"]:
            step.finish("stopped", "attempt_limit")
        elif any(row["candidate"] == candidate for row in previous):
            step.finish("stopped", "repeated_candidate")
        if step.status == "stopped":
            return {"task": task_id, "passed": False, "status": "stopped", "reason": step.reason}
        receipt = _verify_candidate(grants, handoff, snapshot, edits)
        step.details.update(test=receipt["test"], output_digest=receipt["output_digest"],
                            unit_count=receipt.get("unit_count", 0), acceptance_ids=receipt.get("acceptance_ids", []),
                            versions=receipt["tool_versions"])
        if not receipt["passed"]:
            step.finish("failed", "test_failed")
        return receipt


def _verify_candidate(grants, handoff, snapshot, edits):
    """Run a protected Python test file on a disposable workspace."""
    options = policy.require(grants, "dev_test", "tool")
    policy.require(grants, "dev_read", "tool")
    policy.require(grants, "dev_write", "tool")
    binding = grants.get("images", {}).get("developer")
    if not binding or binding["scope"] != grants["scopes"][0]:
        raise PermissionError("No active developer image for this repository")
    if binding != handoff.get("developer_image"):
        raise PermissionError("The developer image changed. Replan before execution.")
    test = options["test_file"]
    readable = set(handoff["read_paths"])
    writable = set(handoff["write_paths"])
    if not edits or set(edits) - writable or set(snapshot) != readable or not writable <= readable:
        raise PermissionError("Candidate exceeds the task handoff")
    if test not in readable or test in edits:
        raise PermissionError("The approved test must be present and protected")
    return run_suite(grants, handoff, snapshot, edits, test, ("dev_read", "dev_write", "dev_test"))


def run_suite(grants, handoff, snapshot, edits, test, capabilities):
    """Execute one approved suite. Callers enforce role-specific access before launch."""
    binding = grants["images"]["developer"]
    image = images.validate(binding["image"])
    readable = set(snapshot) | set(edits)
    if any(not re.fullmatch(r"[A-Za-z0-9_./-]+", name) or set(name.split("/")) & {"", ".", ".."}
           for name in readable):
        raise ValueError("Invalid workspace path")
    if sum(len(text.encode()) for text in [*snapshot.values(), *edits.values()]) > 1024 * 1024:
        raise ValueError("Workspace too large for this pilot")
    checks = [(check["test_file"], check["test_case"]) for check in handoff.get("checks", [])]
    units = [(unit["test_file"], unit["test_case"]) for unit in handoff.get("unit_tests", [])]
    if any(path not in readable or not path.endswith(".py") or not re.fullmatch(r"test_\w+", case)
           for path, case in checks + units):
        raise ValueError("Require named Python unittest checks in the approved snapshot")
    task_only = handoff.get("task_checks_only", False)
    if task_only and not checks:
        raise ValueError("A task-only sandbox needs named checks")
    data = {"files": {**snapshot, **edits}, "test": None if task_only else test, "checks": checks + units}
    runner = WORKSPACE + """
import unittest

class Report(unittest.TextTestResult):
    def startTest(self, test):
        super().startTest(test)
        self.executed.append(test.id().split(".")[-1])

def run_tests(path, names):
    test = pathlib.Path(path)
    suite = unittest.TestLoader().discover(str(test.parent), pattern=test.name)
    runner = unittest.TextTestRunner(resultclass=Report)
    Report.executed = []
    result = runner.run(suite)
    return (result.testsRun and result.wasSuccessful() and not result.skipped and
            not result.expectedFailures and all(Report.executed.count(name) == 1 for name in names))

if data["test"] and not run_tests(data["test"], set()):
    sys.exit(1)
for path in sorted({file for file, _ in data["checks"]}):
    names = {name for file, name in data["checks"] if file == path}
    if not run_tests(path, names):
        sys.exit(1)
print("SAARANG_CHECKS_PASSED")
"""
    started = time.monotonic()
    result = sandbox(image, data, runner)
    if result.returncode not in (0, 1):
        raise RuntimeError("Developer sandbox failed to run the approved suite")
    passed = result.returncode == 0 and result.stdout.rstrip().endswith("SAARANG_CHECKS_PASSED")
    return {"task": handoff["task"], "developer": handoff["developer"], "base": handoff["base_commit"],
            "candidate": policy.digest(edits), "test": None if task_only else test,
            "checks": len(checks), "unit_count": len(units), "passed": passed,
            "acceptance_ids": [c["id"] for c in handoff.get("checks", []) if "id" in c] if passed else [],
            "developer_image": binding,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "tool_versions": {name: grants["grants"][name]["version"]
                              for name in capabilities},
            "output_digest": hashlib.sha256((result.stdout + result.stderr).encode()).hexdigest()}


WORKSPACE = """
import json, pathlib, sys
data = json.load(sys.stdin)
for name, text in data["files"].items():
    path = pathlib.Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
sys.path.insert(0, str(pathlib.Path.cwd()))
"""


def sandbox(image, data, runner):
    name = "saarang-dev-" + uuid4().hex
    command = [
        "docker", "run", "--name", name, "--rm", "-i", "--network=none", "--pull=never",
        "--read-only", "--user=65534:65534", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=64", "--cpus=1",
        "--memory=512m", "--tmpfs=/work:rw,nosuid,nodev,noexec,size=64m,uid=65534,gid=65534,mode=0700",
        "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=32m", "--workdir=/work",
        "--entrypoint=python", image, "-I", "-B", "-c", runner
    ]
    try:
        result = subprocess.run(command, input=json.dumps(data), text=True, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
        raise
    return result


def measure(grants, files, targets, *, capability="dev_test"):
    """Execute an approved repository probe in a fresh container and compare on the host."""
    profile = policy.require(grants, capability, "tool")
    path = profile.get("metric_file")
    if not path or path not in files:
        raise PermissionError("Missing protected measurement file")
    image = images.validate(grants["images"]["developer"]["image"])
    runner = WORKSPACE + """
import runpy
values = runpy.run_path(data["probe"])["measure"]()
print(json.dumps(values, allow_nan=False))
"""
    result = sandbox(image, {"files": files, "probe": path}, runner)
    if result.returncode or len(result.stdout) > 16384:
        raise ValueError("Metric probe failed")
    values = json.loads(result.stdout)
    if not isinstance(values, dict):
        raise ValueError("Expected a metric object")
    operators = {"<=": operator.le, ">=": operator.ge, "==": operator.eq}
    measurements = []
    for target in targets:
        value = values.get(target.name)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("Missing or invalid measurement: " + target.name)
        passed = operators[target.operator](value, target.target)
        measurements.append({**target.model_dump(), "actual": value, "passed": passed})
    return measurements


def merge_preview(repository, base, main, candidate, *, trace=None, task_id=None):
    """Inspect a merge without changing refs, the index or the working tree."""
    if trace is None:
        return _merge_preview(repository, base, main, candidate)
    with trace.step("merge_preview", task_id=task_id) as step:
        result = _merge_preview(repository, base, main, candidate)
        step.details.update(base=base, main=main, candidate=candidate, conflicts=len(result["conflicts"]))
        if result["status"] == "conflict":
            step.finish("blocked", "merge_conflict")
        else:
            step.finish("passed", "integration_tests_required")
        return result


def _merge_preview(repository, base, main, candidate):
    for sha in (base, main, candidate):
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Expected explicit Git commit IDs")

    def git(*args):
        return subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True,
                              timeout=30)

    if git("merge-base", "--all", main, candidate).stdout.strip() != base:
        raise ValueError("Unexpected merge base. Replan against the current integration head.")
    result = git("merge-tree", "--write-tree", "--name-only", main, candidate)
    if result.returncode not in (0, 1):
        raise RuntimeError("Git could not evaluate the merge")
    tree, _, details = result.stdout.partition("\n")
    if not re.fullmatch(r"[0-9a-f]{40}", tree):
        raise RuntimeError("Missing Git merge result")
    conflicts = details.split("\n\n", 1)[0].splitlines() if result.returncode else []
    return {"base": base, "main": main, "candidate": candidate, "conflicts": conflicts,
            "status": "conflict" if result.returncode else "needs_integration_tests",
            "tree": tree if result.returncode == 0 else None}
