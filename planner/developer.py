"""Local pilot for isolated candidate checks and read-only merge previews."""
import ast
import hashlib
import json
import math
import operator
import re
import subprocess
import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import images, policy


class Failure(BaseModel):
    """Only bounded codes and numeric references can cross the sandbox boundary."""
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["assertion", "exception", "import", "syntax", "missing_file", "subprocess",
                  "timeout", "missing_test", "duplicate_test", "skipped", "expected_failure",
                  "unexpected_success", "empty_suite", "configuration", "invalid_report", "process_exit"]
    index: int | None = Field(default=None, ge=0, lt=4096)
    line: int | None = Field(default=None, ge=1, le=1048576)
    subprocess_exit: int | None = Field(default=None, ge=-255, le=255)
    assertion_index: int | None = Field(default=None, ge=0, lt=1048576)
    assertion_kind: Literal["equal", "not_equal", "true", "false", "contains", "excludes",
                            "none", "not_none", "python_assert", "other"] | None = None
    assertion_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    subprocess_kind: Literal["syntax", "assertion", "missing_module", "node_exception", "unknown"] | None = None
    exception_type: Literal["KeyError", "IndexError", "TypeError", "ValueError", "AttributeError",
                            "NameError", "RuntimeError", "OverflowError", "other"] | None = None
    browser_stage: Literal["browser_launch", "page_load", "job_navigation", "control_navigation", "missing_planner_navigation",
                           "download", "side_effects", "parse", "privacy", "identity", "timeline",
                           "planner_identity", "held_isolation", "completed_evidence", "patch_control",
                           "page_errors"] | None = None
    browser_case: int | None = Field(default=None, ge=0, le=999)
    browser_error: Literal["timeout", "assertion", "renderer_startup", "navigation_startup", "selection_lost",
                           "aborted", "request_failed", "resources", "closed", "crashed", "type_error", "other"] | None = None


class Diagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    exit_code: int | None = Field(ge=-255, le=255)
    failures: list[Failure] = Field(min_length=1, max_length=4)


def test_timings(output, checks):
    """Read only bounded numeric observations and resolve names from the approved handoff."""
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    records = []
    seen = set()
    for match in re.finditer(r"^SAARANG_TIMING ([0-9]{1,4}) ([0-9]{1,6})$", output[-65536:], re.MULTILINE):
        index, elapsed = map(int, match.groups())
        if index >= len(checks) or index in seen or elapsed > 60000:
            continue
        seen.add(index)
        item = {"index": index, "elapsed_ms": elapsed}
        if "id" in checks[index]:
            item["check_id"] = checks[index]["id"]
        records.append(item)
        if len(records) == 130:
            break
    return records


def failure_report(result, count):
    """Never forward a traceback, test name, exception text, stdout or stderr."""
    code = result.returncode
    if type(code) is not int or not -255 <= code <= 255:
        code = None
    if code != 1:
        return {"exit_code": code, "failures": [{"kind": "process_exit" if code else "invalid_report"}]}
    try:
        last = result.stdout[-4096:].rstrip().rsplit("\n", 1)[-1]
        payload = last.removeprefix("SAARANG_FAILURE ")
        if payload == last:
            raise ValueError("Missing report")
        report = Diagnostic.model_validate_json(payload)
        if report.exit_code != code or any(f.index is not None and f.index >= count for f in report.failures):
            raise ValueError("Mismatched report")
        if any(f.assertion_index is not None or f.assertion_kind is not None or f.assertion_digest is not None
               for f in report.failures):
            raise ValueError("Unexpected assertion reference")
        return report.model_dump(exclude_unset=True)
    except (ValidationError, ValueError):
        return {"exit_code": code, "failures": [{"kind": "invalid_report"}]}


def locate_assertions(report, checks, files):
    """Resolve an assertion ordinal only for one unambiguous call in the named test."""
    for failure in report["failures"]:
        if failure["kind"] != "assertion" or failure.get("index") is None or not failure.get("line"):
            continue
        path, name = checks[failure["index"]]
        try:
            tree = ast.parse(files[path])
        except (ValueError, SyntaxError, RecursionError):
            continue
        methods = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name]
        if len(methods) != 1:
            continue
        assertions = sorted((node for node in ast.walk(methods[0]) if isinstance(node, ast.Assert) or
                             (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                              and node.func.attr.startswith("assert"))), key=lambda node: (node.lineno, node.col_offset))
        matches = [pos for pos, node in enumerate(assertions) if node.lineno == failure["line"]]
        if len(matches) == 1:
            failure["assertion_index"] = matches[0]
            node = assertions[matches[0]]
            kinds = {"assertEqual": "equal", "assertNotEqual": "not_equal", "assertTrue": "true",
                     "assertFalse": "false", "assertIn": "contains", "assertNotIn": "excludes",
                     "assertIsNone": "none", "assertIsNotNone": "not_none"}
            failure["assertion_kind"] = "python_assert" if isinstance(node, ast.Assert) else kinds.get(
                node.func.attr, "other")
            failure["assertion_digest"] = policy.digest(ast.dump(node))
    return report


def retry_diagnostic(trace, task, candidate, count):
    """Read only the last failed sandbox for the same run, task and exact candidate."""
    row = trace.db.execute("""
        SELECT attempt,status,details FROM planner_steps
        WHERE run_id=%s AND task_id=%s AND step='sandbox' ORDER BY id DESC LIMIT 1
        """, (trace.run_id, task)).fetchone()
    if (not row or row["status"] != "failed" or not isinstance(row["details"], dict)
            or row["details"].get("candidate") != candidate):
        raise PermissionError("No matching sandbox failure")
    details = row["details"]
    try:
        report = Diagnostic.model_validate(details["diagnostic"])
        if any(f.index is not None and f.index >= count for f in report.failures):
            raise ValueError("Unknown test reference")
        evidence = {"run_id": trace.run_id, "task_id": task, "attempt": row["attempt"],
                    "candidate": candidate, "output_digest": details["output_digest"],
                    "diagnostic": report.model_dump(exclude_unset=True)}
        if not re.fullmatch(r"[0-9a-f]{64}", evidence["output_digest"]):
            raise ValueError("Invalid output reference")
        if policy.digest(evidence) != details["diagnostic_digest"]:
            raise ValueError("Changed failure record")
    except (KeyError, ValueError, TypeError):
        raise PermissionError("Invalid sandbox failure record") from None
    return evidence


def resume_feedback(trace, task, attempts, handoff):
    """Recover the last bounded observation across a CLI restart, scoped to this task."""
    proposal = trace.db.execute("""SELECT id,details FROM planner_steps WHERE run_id=%s AND task_id=%s
        AND step='implement' AND attempt=%s""", (trace.run_id, task, attempts)).fetchone()
    if not proposal or not proposal["details"].get("candidate"):
        return None
    candidate = proposal["details"]["candidate"]
    if not re.fullmatch("[a-f0-9]{64}", candidate):
        raise PermissionError("Invalid retry candidate")
    last = trace.db.execute("""SELECT step,reason,details FROM planner_steps
        WHERE run_id=%s AND task_id=%s AND id>%s AND step='sandbox' AND status='failed'
        ORDER BY id DESC LIMIT 1""", (trace.run_id, task, proposal["id"])).fetchone()
    if not last or last["details"].get("candidate") != candidate:
        return None
    if last["reason"] == "TimeoutExpired":
        failure = Diagnostic.model_validate(last["details"]["diagnostic"]).failures[0]
        if failure.kind != "timeout":
            raise PermissionError("Invalid timeout record")
        index = failure.index
        check = handoff["checks"][index]["id"] if index is not None and index < len(handoff["checks"]) else None
        return {"issue": "The sandbox exceeded 60 seconds. Batch browser cases in one session. "
                         "Use short local timeouts and preserve every assertion.",
                "diagnostic": {"candidate": candidate, "kind": "timeout", "check_id": check}}
    if last["reason"] != "test_failed":
        return None
    count = len(handoff["checks"]) + proposal["details"]["unit_count"]
    return {"issue": "Correct the failed checks in the original handoff order, followed by units.",
            "diagnostic": retry_diagnostic(trace, task, candidate, count)}


def verify_candidate(grants, handoff, snapshot, edits, *, trace=None, observations=None):
    """When attached to a run, budget attempts and log the actual candidate checks."""
    if trace is None:
        return _verify_candidate(grants, handoff, snapshot, edits, **({"observations": observations} if observations is not None else {}))
    task_id = handoff["task"]
    candidate = policy.digest(edits)
    with trace.step("sandbox", task_id=task_id, developer=handoff["developer"],
                    candidate=candidate, base=handoff["base_commit"]) as step:
        previous = trace.db.execute("""
            SELECT s.attempt,s.status,s.details->>'candidate' AS candidate,
                   EXISTS(SELECT 1 FROM planner_steps r WHERE r.run_id=s.run_id AND r.task_id=s.task_id
                          AND ((r.step IN ('review','review_static') AND r.status='blocked')
                               OR (r.step IN ('browser_gate','test_behavior','test_acceptance') AND r.status='failed'))
                          AND r.details->>'candidate'=s.details->>'candidate' AND r.id>s.id) AS rejected
            FROM planner_steps s WHERE s.run_id=%s AND s.task_id=%s AND s.step='sandbox' AND s.status<>'running'
            ORDER BY s.id""", (trace.run_id, task_id)).fetchall()
        if any(row["status"] == "passed" and not row.get("rejected", False) for row in previous):
            step.finish("stopped", "already_passed")
        elif any(row["status"] in ("stopped", "blocked") for row in previous):
            step.finish("stopped", "prior_terminal_result")
        elif len(previous) >= handoff["max_attempts"]:
            step.finish("stopped", "attempt_limit")
        elif any(row["candidate"] == candidate for row in previous):
            step.finish("stopped", "repeated_candidate")
        if step.status == "stopped":
            return {"task": task_id, "passed": False, "status": "stopped", "reason": step.reason}
        try:
            receipt = _verify_candidate(grants, handoff, snapshot, edits, **({"observations": observations} if observations is not None else {}))
        except (subprocess.TimeoutExpired, OSError, ValueError, PermissionError, RuntimeError) as error:
            kind = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "configuration"
            failure = {"kind": kind}
            if kind == "timeout":
                output = error.stdout or b""
                if isinstance(output, bytes):
                    output = output.decode("utf-8", "replace")
                markers = re.findall(r"^SAARANG_RUNNING ([0-9]{1,4})$", output[-4096:], re.MULTILINE)
                checks = handoff["checks"] + handoff.get("unit_tests", [])
                step.details["test_timings"] = test_timings(output, checks)
                completed = {item["index"] for item in step.details["test_timings"]}
                if markers and int(markers[-1]) < len(checks) and int(markers[-1]) not in completed:
                    failure["index"] = int(markers[-1])
                    if "id" in checks[failure["index"]]:
                        step.details["failed_check_ids"] = [checks[failure["index"]]["id"]]
            step.details["diagnostic"] = {"exit_code": None, "failures": [failure]}
            raise
        if "browser_replay" in receipt:
            step.details["browser_replay"] = receipt["browser_replay"]
        step.details.update(test=receipt["test"], output_digest=receipt["output_digest"],
                            test_timings=receipt.get("test_timings", []),
                            unit_count=receipt.get("unit_count", 0), acceptance_ids=receipt.get("acceptance_ids", []),
                            versions=receipt["tool_versions"])
        if not receipt["passed"]:
            step.finish("failed", "test_failed")
            failure = {"run_id": trace.run_id, "task_id": task_id, "attempt": len(previous) + 1,
                       "candidate": candidate, "output_digest": receipt["output_digest"],
                       "diagnostic": receipt["diagnostic"]}
            step.details.update(diagnostic=receipt["diagnostic"], diagnostic_digest=policy.digest(failure))
            checks = handoff.get("checks", [])
            step.details["failed_check_ids"] = [checks[f["index"]]["id"]
                for f in receipt["diagnostic"]["failures"] if f.get("index") is not None
                and f["index"] < len(checks) and "id" in checks[f["index"]]]
            if receipt["diagnostic"]["exit_code"] not in (0, 1):
                raise RuntimeError("Developer sandbox failed to run the approved suite")
        return receipt


def _verify_candidate(grants, handoff, snapshot, edits, *, observations=None):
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
    return run_suite(grants, handoff, snapshot, edits, test, ("dev_read", "dev_write", "dev_test"), observations=observations)


def run_suite(grants, handoff, snapshot, edits, test, capabilities, *, incremental=False, observations=None):
    """Execute one approved suite. Callers enforce role-specific access before launch."""
    binding = grants["images"]["developer"]
    image = images.validate(binding["image"])
    readable = set(snapshot) | set(edits)
    if any(not re.fullmatch(r"[A-Za-z0-9_./-]+", name) or set(name.split("/")) & {"", ".", ".."}
           for name in readable):
        raise ValueError("Invalid workspace path")
    if sum(len(text.encode()) for text in [*snapshot.values(), *edits.values()]) > 1024 * 1024:
        raise ValueError("Workspace too large for this pilot")
    checks = [(check["test_file"], check["test_case"].rsplit(".", 1)[-1]) for check in handoff.get("checks", [])]
    units = [(unit["test_file"], unit["test_case"].rsplit(".", 1)[-1]) for unit in handoff.get("unit_tests", [])]
    if any(path not in readable or not path.endswith(".py") or not re.fullmatch(r"test_\w+", case)
           for path, case in checks + units):
        raise ValueError("Require named Python unittest checks in the approved snapshot")
    task_only = handoff.get("task_checks_only", False)
    if task_only and not checks:
        raise ValueError("A task-only sandbox needs named checks")
    baseline = {}
    for path in {file for file, _ in checks} & snapshot.keys() & edits.keys():
        baseline[path] = sorted(node.name for cls in ast.parse(snapshot[path]).body if isinstance(cls, ast.ClassDef)
                                for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                                and node.name.startswith("test_"))
    data = {"files": {**snapshot, **edits}, "test": None if task_only else test,
            "checks": checks + units, "baseline": baseline, "incremental": incremental,
            "failfast": incremental and not handoff.get("issue_retries")}
    if observations is not None:
        data["host_observations"] = observations
    runner = WORKSPACE + OBSERVATION_BRIDGE + """
import subprocess
import time
import unittest

failures = []
indices = {tuple(check): index for index, check in enumerate(data["checks"])}

def record(kind, index=None, line=None, subprocess_exit=None, subprocess_kind=None, browser_stage=None,
           exception_type=None, browser_case=None, browser_error=None):
    if len(failures) < 4:
        item = {"kind": kind, "index": index, "line": line, "subprocess_exit": subprocess_exit}
        if subprocess_kind:
            item["subprocess_kind"] = subprocess_kind
        if browser_stage:
            item["browser_stage"] = browser_stage
        if browser_case is not None:
            item.update(browser_case=browser_case, browser_error=browser_error)
        if exception_type:
            item["exception_type"] = exception_type
        # Repeated subtests at one assertion must leave room for other failing methods.
        if item not in failures:
            failures.append(item)

class Report(unittest.TextTestResult):
    def startTest(self, test):
        super().startTest(test)
        name = test.id().split(".")[-1]
        self.executed.append(name)
        if (self.path, name) in indices:
            self.started = time.monotonic()
            print("SAARANG_RUNNING", indices[self.path, name], flush=True)

    def stopTest(self, test):
        name = test.id().split(".")[-1]
        if (self.path, name) in indices:
            print("SAARANG_TIMING", indices[self.path, name], round((time.monotonic()-self.started)*1000), flush=True)
        super().stopTest(test)

    def problem(self, test, err):
        kind = {AssertionError: "assertion", ImportError: "import", ModuleNotFoundError: "import",
                SyntaxError: "syntax", FileNotFoundError: "missing_file", TimeoutError: "timeout",
                subprocess.TimeoutExpired: "timeout", subprocess.CalledProcessError: "subprocess"}.get(
                    err[0], "exception")
        index = indices.get((self.path, test.id().split(".")[-1]))
        line = None
        frame = err[2]
        while frame:
            if frame.tb_frame.f_code.co_filename == str(pathlib.Path(self.path).absolute()):
                line = frame.tb_lineno
            frame = frame.tb_next
        code = err[1].returncode if kind == "subprocess" else None
        subtype = stage = browser_case = browser_error = None
        if isinstance(err[1], (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
            message = err[1].stderr or ""
            if isinstance(message, bytes):
                message = message[-4096:].decode("utf-8", "replace")
            message = message[-4096:]
            fields = message.rstrip().rsplit("\\n", 1)[-1].split(":")
            if kind == "timeout" and len(fields) == 3 and fields[2] == "active":
                fields[2] = "timeout"
        if kind == "subprocess":
            subtype = next((label for marker, label in (
                ("SyntaxError", "syntax"), ("AssertionError", "assertion"),
                ("MODULE_NOT_FOUND", "missing_module"), ("TypeError", "node_exception"),
                ("ReferenceError", "node_exception")) if marker in message), "unknown")
        if isinstance(err[1], (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
            if fields[0] in ("browser_launch", "page_load", "job_navigation", "control_navigation", "missing_planner_navigation",
                           "download", "side_effects", "parse", "privacy", "identity", "timeline",
                           "planner_identity", "held_isolation", "completed_evidence", "patch_control",
                           "page_errors"):
                if len(fields) == 1:
                    stage = fields[0]
                elif (len(fields) == 3 and fields[1].isascii() and fields[1].isdigit()
                      and len(fields[1]) <= 3 and fields[2] in ("timeout", "assertion", "renderer_startup",
                                                                "navigation_startup", "selection_lost", "aborted",
                                                                "request_failed", "resources", "closed", "crashed",
                                                                "type_error", "other")):
                    stage, browser_case, browser_error = fields[0], int(fields[1]), fields[2]
        error_type = None
        if kind == "exception":
            error_type = {KeyError: "KeyError", IndexError: "IndexError", TypeError: "TypeError",
                          ValueError: "ValueError", AttributeError: "AttributeError", NameError: "NameError",
                          RuntimeError: "RuntimeError", OverflowError: "OverflowError"}.get(err[0], "other")
        record(kind, index, line, code, subtype, stage, error_type, browser_case, browser_error)

    def addFailure(self, test, err):
        self.problem(test, err)
        super().addFailure(test, err)

    def addError(self, test, err):
        self.problem(test, err)
        super().addError(test, err)

    def addSubTest(self, test, subtest, err):
        if err:
            self.problem(test, err)
        super().addSubTest(test, subtest, err)

def run_tests(path, names):
    test = pathlib.Path(path)
    loader = unittest.TestLoader()
    suite = loader.discover(str(test.parent), pattern=test.name)
    if data["incremental"]:
        cases = {case.id().split(".")[-1]: case for group in suite for cls in group for case in cls}
        suite = unittest.TestSuite(cases[name] for file, name in data["checks"] if file == path)
    runner = unittest.TextTestRunner(resultclass=Report, failfast=data["failfast"])
    Report.executed = []
    Report.path = path
    result = runner.run(suite)
    if data["incremental"] and not result.wasSuccessful():
        return False
    if not result.testsRun:
        record("empty_suite")
    for name in sorted(names):
        count = Report.executed.count(name)
        if count != 1:
            record("missing_test" if not count else "duplicate_test", indices.get((path, name)))
    if result.skipped:
        record("skipped")
    if result.expectedFailures:
        record("expected_failure")
    if result.unexpectedSuccesses:
        record("unexpected_success")
    return (result.testsRun and result.wasSuccessful() and not result.skipped and
            not result.expectedFailures and all(Report.executed.count(name) == 1 for name in names))

def stop():
    print("SAARANG_FAILURE " + json.dumps({"exit_code": 1, "failures": failures}))
    sys.exit(1)

try:
    if data["test"] and not run_tests(data["test"], set()):
        stop()
    for path in sorted({file for file, _ in data["checks"]}):
        names = {name for file, name in data["checks"] if file == path}
        if not data["incremental"]:
            names.update(data["baseline"].get(path, ()))
        if not run_tests(path, names):
            stop()
except Exception:
    record("configuration")
    stop()
print("SAARANG_CHECKS_PASSED")
"""
    started = time.monotonic()
    diagnostic = {}
    for replay in range(2):
        result = sandbox(image, data, runner)
        passed = (result.returncode == 0 and result.stdout.rstrip().rsplit("\n", 1)[-1]
                  == "SAARANG_CHECKS_PASSED")
        if passed:
            break
        report = failure_report(result, len(data["checks"]))
        failed = {item.get("index") for item in report["failures"]}
        if replay or not handoff.get("issue_retries") or not any(
                index in failed and check.get("id") == "A06" for index, check in enumerate(handoff["checks"])):
            break
        # Re-run the exact snapshot, edits, tests and image within the same attempt.
        diagnostic["browser_replay"] = {"candidate": policy.digest(edits or snapshot), "failure": report,
                                        "test_timings": test_timings(result.stdout, handoff["checks"])}
    if not passed:
        diagnostic["diagnostic"] = locate_assertions(report, data["checks"], data["files"])
    return {"task": handoff["task"], "developer": handoff["developer"], "base": handoff["base_commit"],
            **diagnostic,
            "candidate": policy.digest(edits), "test": None if task_only else test,
            "checks": len(checks), "unit_count": len(units), "passed": passed,
            "test_timings": test_timings(result.stdout, handoff.get("checks", []) + handoff.get("unit_tests", [])),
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


# Host-owned values only. The calling workflow verifies the producing
# receipt and snapshot before this isolated assertion process is launched.
OBSERVATION_BRIDGE = """
if "host_observations" in data:
    import types
    bridge = types.ModuleType("saarang_observations")
    observations = data["host_observations"]
    if observations.get("version") == 1:
        checks, assertions = observations["checks"], observations["assertions"]
    else:
        checks, assertions = observations, {}

    def read(namespace, key):
        if key not in namespace:
            raise ValueError("No verified observation for this check")
        return json.loads(json.dumps(namespace[key]))

    def cases_for(check_id):
        # Existing unambiguous alias callers still work, but a declared
        # current plan ID always resolves to that plan's own observation.
        return read(checks if check_id in checks else assertions, check_id)

    def assertions_for(alias):
        return read(assertions, alias)

    bridge.cases_for = cases_for
    bridge.assertions_for = assertions_for
    sys.modules[bridge.__name__] = bridge
"""



def sandbox(image, data, runner, *, isolated_fixture=None):
    name = "saarang-dev-" + uuid4().hex
    command = [
        # Reap Chromium children and leave headroom for renderer threads under the 64 PID limit.
        "docker", "run", "--init", "--env", "UV_THREADPOOL_SIZE=1",
        "--name", name, "--rm", "-i", "--network=none", "--pull=never",
        "--read-only", "--user=65534:65534", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=64", "--cpus=1",
        "--memory=512m", "--tmpfs=/work:rw,nosuid,nodev,noexec,size=64m,uid=65534,gid=65534,mode=0700",
        "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=32m", "--workdir=/work",
        "--entrypoint=python", image, "-I", "-B", "-c", runner
    ]
    if isolated_fixture is not None:
        if not re.fullmatch(r"saarang-startup-[a-f0-9]{32}", isolated_fixture):
            raise PermissionError("Invalid disposable startup fixture")
        network = subprocess.check_output(["docker", "inspect", "--format", "{{.HostConfig.NetworkMode}}",
                                           isolated_fixture], text=True, timeout=5).strip()
        if network != "none":
            raise PermissionError("Startup fixture must use an isolated namespace")
        command[command.index("--network=none")] = "--network=container:" + isolated_fixture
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
