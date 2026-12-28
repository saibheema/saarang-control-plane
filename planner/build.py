"""Run an approved plan in isolated developer workspaces, one verified wave at a time."""
from concurrent.futures import ThreadPoolExecutor
import ast
import os
import re
import subprocess
import time

from langgraph.graph import END, START, StateGraph
from psycopg import connect
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError
from typing import Literal, TypedDict

from saarang import project

from . import developer, images, policy, reviewer, router, spec, tester, tools
from .memory import Memory
from .trace import Trace, check_pause


class UnitTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    test_file: StrictStr
    test_case: str = Field(pattern=r"^test_[A-Za-z0-9_]+$")


class TextEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    before: StrictStr = Field(min_length=1, max_length=128000)
    after: StrictStr = Field(max_length=256000)


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_digest: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    edits: dict[str, list[TextEdit]] = Field(min_length=1, max_length=20)
    unit_tests: list[UnitTest] = Field(min_length=1, max_length=30)


class Rejection(BaseModel):
    """Safe retry data. Never include rejected values, exception messages or model text."""
    model_config = ConfigDict(extra="forbid", strict=True)
    category: Literal["response", "schema", "manifest", "transport", "edit", "review"]
    code: Literal["invalid_json", "incomplete_json", "duplicate_fields", "invalid_json_value",
                  "missing_message", "missing", "empty", "too_many", "wrong_type", "extra_field",
                  "invalid_name", "invalid_shape", "duplicate_unit", "acceptance_overlap",
                  "unit_file_outside_assignment", "unit_file_not_edited", "existing_unit",
                  "unit_not_defined", "duplicate_definition", "invalid_test_syntax",
                  "provider_failure", "provider_timeout", "provider_unavailable",
                  "missing_anchor", "ambiguous_anchor", "overlapping_anchors", "empty_patch",
                  "unchanged_edit", "removed_interface", "baseline_test_changed", "invalid_syntax",
                  "review_changes_required"]
    field: Literal["response", "edits", "unit_tests", "test_file", "test_case", "source_digest"] = "response"
    index: int | None = Field(default=None, ge=0, lt=30)
    line: int | None = Field(default=None, ge=1, le=1048576)
    column: int | None = Field(default=None, ge=1, le=1048576)
    path_index: int | None = Field(default=None, ge=0, lt=20)


class UnitManifestError(ValueError):
    def __init__(self, code, index=None):
        super().__init__("Require distinct developer unit tests in the assigned test files")
        self.rejection = Rejection(category="manifest", code=code, field="unit_tests", index=index)


def model_rejections(error):
    if isinstance(error, project.InvalidModelOutput):
        return [Rejection(category="response", code=error.code, line=error.line, column=error.column)]
    codes = {"missing": "missing", "too_short": "empty", "too_long": "too_many",
             "extra_forbidden": "extra_field", "string_pattern_mismatch": "invalid_name",
             "string_type": "wrong_type", "dict_type": "wrong_type", "list_type": "wrong_type",
             "model_type": "wrong_type", "model_attributes_type": "wrong_type"}
    failures = []
    for item in error.errors(include_input=False, include_context=False, include_url=False)[:4]:
        location = item["loc"]
        field = location[0] if location and location[0] in ("edits", "unit_tests", "source_digest") else "response"
        index = None
        if field == "unit_tests" and len(location) > 1 and type(location[1]) is int and location[1] < 30:
            index = location[1]
            if len(location) > 2 and location[2] in ("test_case", "test_file"):
                field = location[2]
        failures.append(Rejection(category="schema", code=codes.get(item["type"], "invalid_shape"),
                                  field=field, index=index))
    return failures


class EditError(ValueError):
    def __init__(self, code, path_index, line=None):
        super().__init__("Candidate edit rejected")
        self.rejection = Rejection(category="edit", field="edits", code=code, path_index=path_index, line=line)


def apply_edits(handoff, source, response):
    """Resolve disjoint, unique anchors against the original source before changing any text."""
    if response.source_digest != policy.digest(source):
        raise PermissionError("Candidate source digest differs from the approved snapshot")
    paths = handoff["write_paths"]
    if not set(response.edits) <= set(paths):
        raise PermissionError("Candidate exceeds the approved write paths")
    edits = {}
    for path, changes in response.edits.items():
        original = source[path]
        index = paths.index(path)
        if not 1 <= len(changes) <= 30:
            raise EditError("empty_patch" if not changes else "too_many", index)
        spans = []
        for change in changes:
            if "\0" in change.after:
                raise PermissionError("Invalid replacement text")
            start = original.find(change.before)
            if start < 0:
                raise EditError("missing_anchor", index)
            if original.find(change.before, start + 1) >= 0:
                raise EditError("ambiguous_anchor", index)
            if change.before == change.after:
                raise EditError("unchanged_edit", index)
            spans.append((start, start + len(change.before), change.after))
        spans.sort()
        if any(left[1] > right[0] for left, right in zip(spans, spans[1:])):
            raise EditError("overlapping_anchors", index)
        updated = original
        for start, end, replacement in reversed(spans):
            updated = updated[:start] + replacement + updated[end:]
        if updated == original:
            raise EditError("unchanged_edit", index)
        edits[path] = updated
    return edits


def preserve_baseline(handoff, source, edits):
    """Reject deleted entry points and changed baseline tests before executing candidate code."""
    for path, text in edits.items():
        index = handoff["write_paths"].index(path)
        if path.endswith((".js", ".cjs", ".mjs")):
            pattern = r"^(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("
            old = set(re.findall(pattern, source[path], re.MULTILINE))
            new = set(re.findall(pattern, text, re.MULTILINE))
            allowed = set(handoff.get("approved_removals", {}).get(path, []))
            if old - new - allowed:
                raise EditError("removed_interface", index)
        if path.endswith(".py") and path in {c["test_file"] for c in handoff["checks"]}:
            try:
                old = ast.parse(source[path])
                new = ast.parse(text)
            except (ValueError, SyntaxError, RecursionError):
                raise EditError("invalid_syntax", index) from None
            existing = {n.name: n for n in ast.walk(old) if isinstance(n, ast.FunctionDef)
                        and n.name.startswith("test_")}
            methods = [n for n in ast.walk(new) if isinstance(n, ast.FunctionDef) and n.name in existing]
            for name, node in existing.items():
                matches = [method for method in methods if method.name == name]
                if len(matches) != 1 or ast.dump(matches[0]) != ast.dump(node):
                    raise EditError("baseline_test_changed", index, node.lineno)


def candidate_contract(handoff, source=None):
    """Keep the transport shape and the task-specific manifest rules explicit on every attempt."""
    checks = handoff["checks"]
    return {
        "source_digest": policy.digest(source) if source is not None else None,
        "edits": "Map each changed write path to 1–30 non-overlapping edits. Each edit has before "
                 "and after strings. before must be an exact, unique fragment of the original file, "
                 "including whitespace. Replace only that fragment with after. To append, use a "
                 "unique final fragment and repeat it in after followed by the new content. "
                 "Everything outside the anchors is retained. Never return a full-file rewrite.",
        "allowed_paths": handoff["write_paths"],
        "required_test_files": sorted({check["test_file"] for check in checks}),
        "acceptance_methods": [{"test_file": c["test_file"], "test_case": c["test_case"]} for c in checks],
        "unit_tests": "Array of 1 to 30 unique objects with exactly test_file and test_case. "
                      "Use only newly added unittest methods in edited required_test_files. "
                      "Each test_case must be a bare test_ name. Exclude all acceptance_methods and existing tests.",
        "response": "Return exactly source_digest (copy it verbatim), edits and unit_tests. "
                    "Use escaped JSON strings, no prose or fences.",
        "preflight": "Check the final JSON parses. Compare the unit manifest to new methods in the "
                     "replacement files. Confirm every assigned acceptance method is present, and "
                     "at least one separate unit method is listed exactly once.",
    }


class TaskState(TypedDict, total=False):
    attempt: int
    previous: dict | None
    route: dict
    edits: dict
    units: list
    receipt: dict
    retry: bool


class State(TypedDict):
    wave: int
    files: dict
    receipts: list
    edits: dict


class Build:
    def __init__(self, db, scope, job, checksum, current_job):
        self.db = db
        self.scope = scope
        self.job = job
        self.current_job = current_job
        self.checksum = checksum
        self.deadline = time.monotonic() + 900
        row = db.execute("""
            SELECT * FROM planner_runs WHERE scope=%s AND request_id=%s AND revision=%s
            AND mode='plan' AND spec_hash=%s AND approved_by IS NOT NULL
            """, (scope, job["id"], job["revision"], checksum)).fetchone()
        if not row or policy.digest(row["spec"]) != checksum or row["spec"]["request"] != job:
            raise PermissionError("Require the exact approved spec for the current intake")
        self.run_id = row["id"]
        self.spec = row["spec"]
        self.execution = self.spec["execution"]
        self.waves = self.execution["waves"]
        self.trace = Trace(db, self.run_id)
        self.grants = self.check(db)
        self.quality = {}
        for role in ("reviewer", "tester"):
            grants = policy.resolve(db, scope, job["repository"], agent=role)
            for script in (role, "trace", "memory"):
                policy.require(grants, script, "script")
            for tool in ("memory_read", "memory_write", "model", "review_read" if role == "reviewer" else "qa_read"):
                policy.require(grants, tool, "tool")
            self.quality[role] = grants
        for name in ("build", "developer", "memory", "trace", "router"):
            policy.require(self.grants, name, "script")
        for name in ("dev_read", "dev_write", "memory_read", "memory_write"):
            policy.require(self.grants, name, "tool")
        self.model_settings = policy.require(self.grants, "model", "tool")
        self.routing = policy.require(self.grants, "dev_router", "tool")
        self.context = self.spec["developer_context"]
        self.skill, self.skill_versions = router.instructions(self.grants, self.spec["kind"], self.context)
        self.instructions = {role: router.instructions(grants, self.spec["kind"], self.context, role=role)
                             for role, grants in self.quality.items()}
        profile = policy.require(self.grants, "dev_test", "tool")
        self.test = profile["test_file"]
        qa = policy.require(self.quality["tester"], "qa_test", "tool")
        policy.require(self.quality["tester"], "safe_anything", "tool")
        policy.require(self.quality["tester"], "developer", "script")
        self.probe = qa.get("metric_file")
        self.protected = {self.test, qa["test_file"], self.probe, profile.get("metric_file")} - {None}
        self.metrics = [spec.Metric.model_validate(item) for item in self.spec["metrics"]]
        self.paths = set(self.grants["paths"])
        self.validate_schedule()

    def check(self, db):
        check_pause(db, self.run_id)
        if time.monotonic() >= self.deadline:
            raise TimeoutError("Build time limit reached")
        if self.current_job() != self.job:
            raise PermissionError("Intake changed during build")
        row = db.execute("SELECT approved_by,spec_hash,spec FROM planner_runs WHERE id=%s",
                         (self.run_id,)).fetchone()
        if not row["approved_by"] or row["spec_hash"] != self.checksum or policy.digest(row["spec"]) != self.checksum:
            raise PermissionError("Approval changed during build")
        repository = self.job["repository"]
        planner = policy.resolve(db, self.scope, repository)
        grants = policy.resolve(db, self.scope, repository, agent="developer")
        if policy.digest(planner) != self.spec["policy_hash"]:
            raise PermissionError("Planner policy changed. Replan and approve again.")
        if policy.digest(grants) != self.execution.get("developer_policy_hash"):
            raise PermissionError("Developer policy changed. Replan and approve again.")
        for role in ("reviewer", "tester"):
            quality = policy.resolve(db, self.scope, repository, agent=role)
            if policy.digest(quality) != self.execution.get("quality_policy_hashes", {}).get(role):
                raise PermissionError("Quality policy changed. Replan and approve again.")
        if not grants["images"]["developer"] or grants["images"]["developer"] != self.execution["developer_image"]:
            raise PermissionError("Require the pinned developer image for this repository")
        return grants

    def validate_schedule(self):
        if not self.protected <= self.paths or not self.waves:
            raise PermissionError("Require an approved protected suite and a nonempty schedule")
        if self.metrics and self.probe not in self.paths:
            raise PermissionError("Require an approved metric probe for every numeric target")
        finished = set()
        for wave in self.waves:
            tasks = wave["handoffs"]
            if not 1 <= len(tasks) <= 3:
                raise ValueError("Invalid wave width")
            reads, writes, batch = set(), set(), set()
            for handoff in tasks:
                task = handoff["task"]
                read = set(handoff["read_paths"])
                write = set(handoff["write_paths"])
                if (task in finished | batch or not set(handoff["depends_on"]) <= finished or
                        not write or not write <= read <= self.paths or self.protected & write or
                        write & reads or read & writes or handoff["base_commit"] != self.spec["commit"] or
                        handoff["developer_image"] != self.execution["developer_image"] or
                        handoff["max_attempts"] not in (1, 2, 3) or not handoff["checks"]):
                    raise PermissionError("Invalid task scope, dependency or wave conflict")
                reads.update(read)
                writes.update(write)
                batch.add(task)
            finished.update(batch)
        if finished != set(self.spec["task_order"]):
            raise ValueError("Incomplete schedule")

    def snapshot(self):
        self.check(self.db)
        repo = self.job["repository"]
        git = self.grants["images"]["git"]
        planner = policy.resolve(self.db, self.scope, repo)
        options = policy.require(planner, "repo_read", "tool")
        commit, files = images.read_snapshot(repo, sorted(self.paths), options, git,
                                             lambda: time.monotonic() < self.deadline)
        if commit != self.spec["commit"] or set(files) != self.paths:
            raise PermissionError("Repository changed. Replan and approve again.")
        return files

    def checkpoint(self, db, handoff, source, state):
        payload = {"input": policy.digest([self.checksum, handoff, source]),
                   "edits": state["edits"], "receipt": state["receipt"]}
        db.execute("""INSERT INTO build_checkpoints(run_id,task_id,payload,digest)
                      VALUES (%s,%s,%s,%s) ON CONFLICT (run_id,task_id) DO UPDATE
                      SET payload=excluded.payload,digest=excluded.digest""",
                   (self.run_id, handoff["task"], Jsonb(payload), policy.digest(payload)))

    def restore(self, db, trace, handoff, source):
        task = handoff["task"]
        saved = db.execute("SELECT payload,digest FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                           (self.run_id, task)).fetchone()
        if not saved:
            return None
        with trace.step("restore", task_id=task) as step:
            payload = saved["payload"]
            if (policy.digest(payload) != saved["digest"] or
                    payload["input"] != policy.digest([self.checksum, handoff, source])):
                raise PermissionError("Task checkpoint changed")
            edits, receipt = payload["edits"], payload["receipt"]
            if db.execute("""SELECT 1 FROM planner_steps WHERE run_id=%s AND task_id=%s
                AND step IN ('review','review_static') AND status='blocked' AND details->>'candidate'=%s""",
                (self.run_id, task, receipt["candidate"])).fetchone():
                raise PermissionError("Reviewer rejected this checkpoint")
            if (not set(edits) <= set(handoff["write_paths"]) or not receipt["passed"]
                    or receipt["candidate"] != policy.digest(edits)
                    or receipt["base"] != handoff["base_commit"] or receipt["task"] != task
                    or receipt["developer_image"] != handoff["developer_image"]
                    or receipt["acceptance_ids"] != [check["id"] for check in handoff["checks"]]):
                raise PermissionError("Invalid task checkpoint")
            preserve_baseline(handoff, source, edits)
            self.validate_units(handoff, receipt["unit_tests"], edits, source)
            if "review" in receipt and (not receipt["review"]["passed"] or
                                        receipt["review"]["candidate"] != receipt["candidate"]):
                raise PermissionError("Invalid checkpoint review")
            step.details.update(candidate=receipt["candidate"], reviewed="review" in receipt)
            return {"edits": edits, "receipt": receipt}

    def implement(self, handoff, files):
        task = handoff["task"]
        with connect(os.environ["SAARANG_PLANNER_DB"], autocommit=True, row_factory=dict_row) as db:
            trace = Trace(db, self.run_id)
            trace.memory = Memory(db, self.run_id, "developer", task_id=task)
            source = {path: files[path] for path in handoff["read_paths"]}
            self.check(db)
            saved = self.restore(db, trace, handoff, source)
            if saved and "review" in saved["receipt"]:
                return saved["edits"], saved["receipt"]
            attempts = db.execute("""SELECT count(*) AS used FROM planner_steps
                WHERE run_id=%s AND task_id=%s AND step='implement'""", (self.run_id, task)).fetchone()["used"]

            def select(state):
                self.check(db)
                attempt = state["attempt"] + 1
                with trace.step("route_model", task_id=task, attempt_number=attempt) as step:
                    if attempt > handoff["max_attempts"]:
                        raise ValueError("Task exhausted its candidate attempts")
                    route = router.choose(self.routing, self.context, handoff, source, attempt)
                    if self.model_settings.get("name", route["model"]) != route["model"]:
                        raise PermissionError("Selected model exceeds developer grant")
                    step.details.update(route)
                    return {"attempt": attempt, "route": route}

            def propose(state):
                route = state["route"]
                model = tools.Model({"name": route["model"]})
                skill, versions = self.skill, self.skill_versions
                if state["attempt"] > 1:
                    skill, versions = router.instructions(self.grants, self.spec["kind"], self.context, retry=True)
                with trace.step("implement", task_id=task, developer=handoff["developer"],
                                route=route, skills=versions, attempt_number=state["attempt"]) as step:
                    context = {
                        "handoff": handoff, "source": source, "history": trace.memory.recall(),
                        "failed_candidate": state["previous"], "protected_test": self.test,
                        "metrics": self.spec["metrics"],
                        "output_contract": candidate_contract(handoff, source),
                    }

                    def reject(reason, failures):
                        records = [item.model_dump(exclude_none=True) for item in failures]
                        step.details["validation"] = records
                        step.finish("failed", reason)
                        previous = state["previous"] or {}
                        return {"retry": True, "previous": {
                            "issue": "Correct the rejected fields and return a complete new candidate. "
                                     "Keep every acceptance test and a distinct new developer unit test.",
                            "validation": records,
                            **({"diagnostic": previous["diagnostic"]} if "diagnostic" in previous else {}),
                        }}

                    try:
                        response = model.structured(Candidate, skill, context, effort=route["effort"])
                    except (project.InvalidModelOutput, ValidationError) as error:
                        return reject("invalid_model_response", model_rejections(error))
                    except (project.PlanningError, OSError, subprocess.TimeoutExpired) as error:
                        code = "provider_failure"
                        if isinstance(error, subprocess.TimeoutExpired) or str(error) == "Repository operation timed out":
                            code = "provider_timeout"
                        elif isinstance(error, (project.NotLaunched, OSError)):
                            code = "provider_unavailable"
                        step.details["validation"] = [Rejection(category="transport", code=code).model_dump(
                            exclude_none=True)]
                        raise
                    units = [unit.model_dump() for unit in response.unit_tests]
                    try:
                        edits = apply_edits(handoff, source, response)
                        step.details["candidate"] = policy.digest(edits)
                        preserve_baseline(handoff, source, edits)
                        self.validate_units(handoff, units, edits, source)
                    except EditError as error:
                        return reject("invalid_edit", [error.rejection])
                    except UnitManifestError as error:
                        return reject("invalid_unit_manifest", [error.rejection])
                    return {"edits": edits, "units": units, "retry": False,
                            "receipt": {"route": route, "skills": versions, "unit_tests": units}}

            def verify(state):
                self.check(db)
                sandbox = {**handoff, "read_paths": sorted(set(source) | {self.test}),
                           "task_checks_only": True, "unit_tests": state["units"]}
                receipt = developer.verify_candidate(self.grants, sandbox, {**source, self.test: files[self.test]},
                                                     state["edits"], trace=trace)
                if receipt["passed"]:
                    result = {"edits": state["edits"], "receipt": {**state["receipt"], **receipt}, "retry": False}
                    self.checkpoint(db, handoff, source, result)
                    return result
                if receipt.get("status") == "stopped":
                    raise ValueError("Candidate stopped: " + receipt["reason"])
                evidence = developer.retry_diagnostic(trace, task, receipt["candidate"],
                                                      len(handoff["checks"]) + len(state["units"]))
                return {"retry": True, "previous": {"diagnostic": evidence,
                        "issue": "The assigned tests failed. Test indices are zero-based, in handoff checks "
                                 "order followed by developer unit tests. An assertion_index is zero-based "
                                 "within the named method. Use the recorded evidence only. Preserve the original "
                                 "expectations and add a distinct developer unit test."}}

            def review(state):
                self.check(db)
                verdict = reviewer.review(db, self.run_id, self.quality["reviewer"],
                                          *self.instructions["reviewer"], handoff, source,
                                          state["edits"], state["receipt"])
                if not verdict["passed"]:
                    # A tested candidate is provisional. A rejected one must never be restored.
                    db.execute("DELETE FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                               (self.run_id, task))
                    if state.get("attempt", attempts) >= handoff["max_attempts"]:
                        raise ValueError("Reviewer requested changes. Task exhausted its candidate attempts.")
                    locations = [Rejection(category="review", code="review_changes_required", field="edits",
                                           path_index=handoff["write_paths"].index(f["path"]), line=f["line"]
                                           ).model_dump(exclude_none=True) for f in verdict["findings"][:4]]
                    return {"retry": True, "attempt": state.get("attempt", attempts),
                            "previous": {"issue": "Reviewer rejected the candidate. Recheck the approved "
                                       "requirements and indicated locations. Preserve all existing behavior.",
                                       "candidate": verdict["candidate"], "validation": locations}}
                result = {"edits": state["edits"], "receipt": {**state["receipt"], "review": verdict}}
                self.checkpoint(db, handoff, source, result)
                return result

            graph = StateGraph(TaskState)
            graph.add_node("route", select)
            graph.add_node("propose", propose)
            graph.add_node("verify", verify)
            graph.add_node("review", review)
            graph.add_edge(START, "review" if saved else "route")
            graph.add_edge("route", "propose")
            graph.add_conditional_edges("propose", lambda s: "route" if s["retry"] else "verify",
                                        ["route", "verify"])
            graph.add_conditional_edges("verify", lambda s: "route" if s["retry"] else "review",
                                        ["route", "review"])
            graph.add_conditional_edges("review", lambda s: "route" if s["retry"] else END, ["route", END])
            result = graph.compile().invoke({**saved, "attempt": attempts, "retry": False} if saved else
                                            {"attempt": attempts, "previous": None},
                                            {"recursion_limit": 4 * handoff["max_attempts"] + 2})
            return result["edits"], result["receipt"]

    @staticmethod
    def validate_units(handoff, units, edits, source=None):
        acceptance = {(check["test_file"], check["test_case"]) for check in handoff["checks"]}
        assigned = {file for file, _ in acceptance}
        selected = set()
        if not units:
            raise UnitManifestError("empty")
        if len(units) > 30:
            raise UnitManifestError("too_many")
        for index, unit in enumerate(units):
            path, case = unit["test_file"], unit["test_case"]
            if (path, case) in selected:
                raise UnitManifestError("duplicate_unit", index)
            if (path, case) in acceptance:
                raise UnitManifestError("acceptance_overlap", index)
            if path not in assigned or path not in handoff["write_paths"]:
                raise UnitManifestError("unit_file_outside_assignment", index)
            if path not in edits:
                raise UnitManifestError("unit_file_not_edited", index)
            selected.add((path, case))
        if source is None:
            return
        for path in sorted({path for path, _ in selected}):
            try:
                old = ast.parse(source[path])
                new = ast.parse(edits[path])
            except (SyntaxError, ValueError, RecursionError):
                raise UnitManifestError("invalid_test_syntax") from None
            existing = {node.name for node in ast.walk(old) if isinstance(node, ast.FunctionDef)}
            methods = [node.name for node in ast.walk(new) if isinstance(node, ast.FunctionDef)]
            for index, unit in enumerate(units):
                if unit["test_file"] != path:
                    continue
                case = unit["test_case"]
                if case in existing:
                    raise UnitManifestError("existing_unit", index)
                if case not in methods:
                    raise UnitManifestError("unit_not_defined", index)
                if methods.count(case) != 1:
                    raise UnitManifestError("duplicate_definition", index)

    def run_wave(self, state):
        wave = self.waves[state["wave"]]
        with ThreadPoolExecutor(max_workers=len(wave["handoffs"])) as pool:
            results = list(pool.map(lambda task: self.implement(task, state["files"]), wave["handoffs"]))
        return {"edits": {path: text for edits, _ in results for path, text in edits.items()},
                "receipts": [receipt for _, receipt in results]}

    def integrate(self, state):
        number = state["wave"] + 1
        with self.trace.step("integrate", wave=number) as step:
            self.check(self.db)
            handoffs = [task for wave in self.waves[:number] for task in wave["handoffs"]]
            prior = self.db.execute("SELECT receipts FROM build_waves WHERE run_id=%s ORDER BY wave",
                                    (self.run_id,)).fetchall()
            units = [unit for row in prior for receipt in row["receipts"][:-1] for unit in receipt["unit_tests"]]
            units.extend(unit for receipt in state["receipts"] for unit in receipt["unit_tests"])
            if any(not receipt["review"]["passed"] or receipt["review"]["candidate"] != receipt["candidate"]
                   for receipt in state["receipts"]):
                raise ValueError("Wave requires reviewed candidates")
            files = {**state["files"], **state["edits"]}
            receipt = tester.verify(self.db, self.run_id, self.quality["tester"], *self.instructions["tester"],
                                    handoffs, files, units, self.metrics, number == len(self.waves))
            if not receipt["passed"]:
                raise ValueError("Combined wave blocked. Inspect the tester trace.")
            step.details.update(checks=receipt["checks"], candidate=policy.digest(files))
            self.snapshot()
            self.db.execute("""INSERT INTO build_waves(run_id,wave,edits,digest,receipts)
                               VALUES (%s,%s,%s,%s,%s)""",
                            (self.run_id, number, Jsonb(state["edits"]), policy.digest(state["edits"]),
                             Jsonb([*state["receipts"], receipt])))
        return {"wave": number, "files": {**state["files"], **state["edits"]}}

    def run(self):
        if not self.db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS locked",
                               (self.run_id,)).fetchone()["locked"]:
            raise ValueError("A planner or builder already owns this run")
        self.trace.recover()
        with self.trace.step("build", spec_hash=self.checksum) as step:
            base = self.snapshot()
            files = dict(base)
            saved = self.db.execute("SELECT * FROM build_waves WHERE run_id=%s ORDER BY wave",
                                    (self.run_id,)).fetchall()
            for number, row in enumerate(saved, 1):
                if row["wave"] != number or number > len(self.waves) or policy.digest(row["edits"]) != row["digest"]:
                    raise ValueError("Invalid saved wave")
                files.update(row["edits"])
            if len(saved) < len(self.waves):
                graph = StateGraph(State)
                graph.add_node("implement", self.run_wave)
                graph.add_node("integrate", self.integrate)
                graph.add_edge(START, "implement")
                graph.add_edge("implement", "integrate")
                graph.add_conditional_edges("integrate", lambda s: END if s["wave"] == len(self.waves)
                                            else "implement", [END, "implement"])
                result = graph.compile().invoke({"wave": len(saved), "files": files},
                                                {"recursion_limit": 2 * len(self.waves) + 1})
                files = result["files"]
            edits = {path: text for path, text in files.items() if text != base[path]}
            receipts = self.db.execute("SELECT receipts FROM build_waves WHERE run_id=%s ORDER BY wave",
                                       (self.run_id,)).fetchall()
            verified = [row["receipts"][-1] for row in receipts]
            reviews = [item["review"] for row in receipts for item in row["receipts"][:-1]]
            step.details.update(waves=len(self.waves), candidate=policy.digest(edits))
            return {"status": "verified", "run_id": self.run_id, "spec_hash": self.checksum,
                    "base": self.spec["commit"], "waves": len(self.waves), "edits": edits,
                    "reviews": reviews, "verification": verified, "metrics": verified[-1].get("metrics", []),
                    "candidate": policy.digest(edits)}
