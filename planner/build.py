"""Run an approved plan in isolated developer workspaces, one verified wave at a time."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
import ast
import json
import os
import re
import subprocess
import time
import textwrap
import tempfile
from pathlib import Path

from langgraph.graph import END, START, StateGraph
from psycopg import connect
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, WithJsonSchema
from typing import Annotated, Literal, TypedDict

from saarang import project

from . import native_evidence
from . import checklist, developer, images, impact, policy, reviewer, router, spec, tester, tools, versions
from .memory import Memory
from .trace import Trace, check_pause, finished_evidence


class TextEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    before: StrictStr = Field(min_length=1, max_length=128000)
    after: StrictStr = Field(max_length=256000)


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    edits: dict[str, list[TextEdit]] = Field(min_length=1, max_length=20)


class ExportUI(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    navigation: StrictStr
    functions: list[StrictStr] = Field(min_length=1, max_length=400)
    timeline: list[StrictStr] = Field(min_length=1, max_length=30)
    action: list[StrictStr] = Field(min_length=1, max_length=40)
    card_selection: StrictStr | None = None
    detail_selection: StrictStr | None = None


class ExportTests(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    bodies: dict[str, StrictStr] = Field(min_length=1, max_length=10)


class ExportRepair(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    verification: StrictStr = Field(min_length=1, max_length=6000)
    planner: StrictStr = Field(min_length=1, max_length=6000)


class ExportReferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    evidence: StrictStr = Field(min_length=1, max_length=5500)
    tests: dict[str, StrictStr] = Field(min_length=2, max_length=2)


def export_test_schema(requested):
    """Require each requested method on the wire. Keep partial replies available for coverage repair."""
    schema = ExportTests.model_json_schema()
    schema["properties"]["bodies"] = {
        "type": "object",
        "properties": {key: {"type": "string", "minLength": 1} for key in requested},
        "required": requested,
        "additionalProperties": False,
    }
    return Annotated[ExportTests, WithJsonSchema(schema)]


def export_test_instructions(skill, requested):
    prompt = skill + """
This is the Python stage. The host writes the class and exact method headers. The bodies
schema supersedes the general edit format. Each value is only a Python method body, a single
string with escaped newlines, starting at column zero. Use normal Python indentation within
blocks. No def, class or shared state. Each body must contain meaningful unittest assertions.
Keep every named variant and use independent expected values. Use the supplied helpers directly.
A01, A02 and A08 call _export_downloads() which caches the actual completed, held and missing
first planner ID downloads, checking patch, identity, privacy, controls, storage and requests.
Use the exact synthetic records in browser_fixture for expected event tuples. For A01 and A02
the recorded hashes are in downloads. The missing-first case uses the same job as A01.
For A01 the browser fixture has plan.commit but no evidence.base. Check the recorded candidate
and positional results. Do not infer a current evidence digest from a planned commit.
Use completed_fields to distinguish fields present in the synthetic input from fields observed
in the actual downloaded JSON. These observations describe the candidate, not the expected result.
Use current_ui for the current proposal. previous_ui, when present, is the earlier proposal.
Exercise valid evidence.base references in the repository-map and privacy inputs that supply them.
A05 and A06 call _export_rejections(snapshots) once each, with a list of full independent
snapshots. Use valid defaults from browser_fixture, including mode, runner, desktop, generation,
sample, repository, pending_creations, linear_retries, jobs, events and a visible task.
The helper returns one dictionary per snapshot in input order. Its alerts field is a list of
strings and its downloads field is an integer count. Use named subtests for each case.
Assert len(result["alerts"]) == 1 and result["downloads"] == 0 directly. Never take the
length of the download count. Check this interface in both methods, including on correction.
A05 includes an omitted job.id, not just null. Keep job.task nonempty and job.state="held".
For A05 and A06 start every event, including foreign jobs and older revisions, with complete
display fields: kind, stage, status, created and detail. Mutate only the field under test.
Job navigation renders all revisions for the selected job and calls event.kind.startsWith.
For control_navigation/type_error inspect the valid control's event kinds before changing the UI.
A06 use kind="verification check", detail={revision,attempt,build,passed,phase,case}.
Make missing_build omit the key. For later_build, include the real building event with a higher id.
For a foreign build, mutate the building event only. Use independent deep copies for each input.
Use _export_control(snapshot) for unrelated-event and valid controls, including a valid earlier build.
It returns the parsed export document directly. Read its job_id, events and verification_history
fields as appropriate. It has no raw field and needs no second JSON parse.
For A03, A04, A07, A09 and unit call _export_serialize(snapshot, job).
Always include the selected job in snapshot["jobs"]. The helper passes its ID to the serializer.
For A03 use Store(Path(directory)/"jobs.sqlite") in tempfile.TemporaryDirectory(), then
job_id = store.file(fixture.TASK, ticket="ABC-1"), generation = store.power("on"),
fixture.advance(store, generation), store.act(job_id, "approve", store.snapshot()["jobs"][0]["approval"]),
fixture.advance(store, generation), snapshot = store.snapshot(). Select snapshot["jobs"][0].
Each method runs on a fresh unittest.TestCase with no setUp or self.store. If the extra unit
uses a Store, create its own temporary directory and local store as in A03.
Read actual schema and independently check expected results. The actual Store can have non-job
events. Keep fixture map and array expectations separate. Follow the approved steps for the
extra unit named in unit_name, including its exact boundary and expected results. No source assertions,
no extra JS, no dependencies, no skip. The host gates the generated Export class only when Node is absent; browser methods
individually require Playwright and Chromium. Keep serializer methods browser-independent.
The sandbox requires every case to run without skips.
Keep all checks and expectations.
When the implementation is wrong, identify the discrepancy in the test and keep the failing
assertion. Never change expected behavior to match an implementation error.
"""
    checklist = ", ".join(requested)
    return prompt + (
        f"Return all {len(requested)} required bodies in this single response, in order: {checklist}. "
        "Before returning, compare the keys with requested_methods. Each must appear once with a "
        "complete method body. Do not omit a key, include a retained method or add another key.")


def export_sections(handoff, source):
    """Use stable anchors from the pinned checkout for the export profile."""
    ui, test = "saarang/ui/app.js", "tests/test_portable.py"
    if (set(handoff["write_paths"]) != {ui, test} or len(handoff["checks"]) != 9 or
            any(c["test_file"] != test for c in handoff["checks"]) or
            not any(c["test_case"] == "test_export_privacy_allowlist_unit" for c in handoff["checks"])):
        return None
    text = source[ui]
    # The composer inserts a new serializer. An existing exporter must take the
    # ordinary anchored edit path, not bootstrap a duplicate implementation.
    if "// BEGIN JOB EXPORT" in text:
        return None
    opening = "  if (planner?.length) {"
    loop = "    for (const entry of [...planner].reverse()) {"
    anchors = {
        "navigation": "function navigate(destination, id = null) {",
        "detail": "function detail() {",
        "actions": '  const actions = group("row space");',
        "card_selection": '  const node = button("", () => openJob(job.id), "card");',
        "detail_selection": "  const job = data.jobs.find(item => item.id === selected);",
    }
    if not source[test].splitlines() or any(text.count(anchor) != 1 for anchor in (*anchors.values(), opening, loop)):
        return None
    start, end = text.index(opening), text.index(loop)
    if end <= start:
        return None
    return {**anchors, "timeline": text[start:end].rstrip("\n"),
            "test_end": source[test].splitlines(keepends=True)[-1]}


def export_sources(source):
    """Read the producers of the exported data from the approved task snapshot."""
    excerpts = {}
    for path, names in (("saarang/store.py", {"snapshot", "record_check"}),
                        ("planner/trace.py", {"history"}),
                        ("saarang/project.py", {"build", "verify"})):
        if path not in source:
            continue
        text = source[path]
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.FunctionDef) and node.name in names:
                excerpts[node.name] = ast.get_source_segment(text, node)
    return excerpts


def export_unit(handoff):
    """Honor the planned extra unit name without changing the nine assigned cases."""
    assigned = {c["test_case"] for c in handoff["checks"]}
    names = set(re.findall(r"\btest_[a-zA-Z0-9_]+_unit\b", " ".join(handoff["steps"]))) - assigned
    if len(names) > 1:
        raise ValueError("Ambiguous additional developer unit")
    return next(iter(names), "test_export_safe_integer_boundary_unit")


def export_methods(handoff, bodies):
    """Bind the approved names on the host and compile each method before assembly."""
    names = {c["id"]: c["test_case"] for c in handoff["checks"]}
    names["unit"] = export_unit(handoff)
    if bodies.keys() != names.keys():
        raise EditError("missing_acceptance", handoff["write_paths"].index("tests/test_portable.py"))
    methods = []
    for index, (key, name) in enumerate(names.items()):
        body = bodies[key].strip("\n")
        method = f"    def {name}(self):\n" + textwrap.indent(textwrap.dedent(body), "        ")
        try:
            tree = ast.parse("class Export(unittest.TestCase):\n" + method)
            compile(tree, "<export test>", "exec")
        except SyntaxError as error:
            failure = syntax_error(error, handoff["write_paths"].index("tests/test_portable.py"))
            failure.rejection.check_index = index
            raise failure from None
        if (len(tree.body) != 1 or not isinstance(tree.body[0], ast.ClassDef) or len(tree.body[0].body) != 1 or
                not isinstance(tree.body[0].body[0], ast.FunctionDef) or
                not reviewer.has_assertion(tree.body[0].body[0])):
            raise EditError("invalid_test_definition", handoff["write_paths"].index("tests/test_portable.py"),
                            check_index=index)
        body_names = {node.id for node in ast.walk(tree.body[0].body[0]) if isinstance(node, ast.Name)}
        browser_helpers = {"_export_downloads", "_export_rejections", "_export_control", "_EXPORT_BROWSER"}
        if browser_helpers & body_names or key in ("A01", "A02", "A05", "A06", "A08"):
            method = '    @unittest.skipUnless(_export_ready(), "Requires Playwright and Chromium")\n' + method
        methods.append(method)
    return ('@unittest.skipUnless(shutil.which("node"), "Requires Node")\n'
            "class Export(unittest.TestCase):\n" + "\n\n".join(methods) + "\n")


def save_diagnostic(trace, task, attempt, edits, failure):
    """Keep a private candidate for diagnosis and verified, same-task corrections."""
    folder = versions.root() / "diagnostics"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {"run": trace.run_id, "task": task, "attempt": attempt, "edits": edits,
              "candidate": policy.digest(edits), "failure": failure}
    with tempfile.NamedTemporaryFile(mode="w", dir=folder, suffix=".json", delete=False) as output:
        json.dump(record, output)
    return Path(output.name).name


def limit_issues(trace, handoff, step, issues):
    """Count each failed method once per preflight, including across restarts."""
    limit = handoff.get("issue_retries")
    if not limit:
        return
    counts = {}
    for issue in issues:
        counts[issue] = trace.db.execute("""SELECT count(*) AS n FROM planner_steps
            WHERE run_id=%s AND task_id=%s AND status='failed'
              AND (details->>'issue_key'=%s OR details->'issue_keys' ? %s)""",
            (trace.run_id, handoff["task"], issue, issue)).fetchone()["n"]
    step.details.update(issue_keys=issues, failed_corrections=counts)
    for issue, count in counts.items():
        if count >= limit:
            step.finish("failed", "issue_limit")
            raise RuntimeError("Same issue remains after the approved corrections: " + issue)


def method_feedback(trace, handoff, step, failure, keys):
    failures = failure.get("failures", [])
    indices = {item.get("index") for item in failures}
    if not failures:
        indices.add(failure.get("check_index"))
    repair_keys = [key for index, key in enumerate(keys) if index in indices]
    limit_issues(trace, handoff, step, ["method:" + key for key in repair_keys] or ["method:assembly"])
    return repair_keys or keys


def check_review_budget(trace, handoff, step):
    """Count each actionable issue once per rejected candidate, including after a restart."""
    limit = handoff.get("issue_retries")
    if not limit:
        return
    reviews = trace.db.execute("""
        SELECT details->'findings' AS findings FROM planner_steps
        WHERE run_id=%s AND task_id=%s AND step='review' AND status='blocked'
          AND reason='changes_required' ORDER BY id
    """, (trace.run_id, handoff["task"]))
    counts = Counter()
    for row in reviews:
        findings = reviewer.feedback(handoff, row["findings"])
        counts.update({(f.get("check_id"), f["issue"], f["path"], f.get("condition")) for f in findings})
    for (check, issue, path, condition), count in counts.items():
        if count > limit:
            step.details.update(check_id=check, issue=issue, path=path, condition=condition,
                                failed_corrections=count - 1)
            step.finish("failed", "issue_limit")
            raise RuntimeError(f"Same review issue remains after the approved corrections: {check} {issue}")


def browser_failure(failure):
    # Python can time out before Node writes its browser stage.
    return any(item.get("browser_stage") or item.get("kind") == "timeout"
               for item in failure.get("failures", []))


def load_export_candidate(handoff, source, directory, digest):
    """Treat verified files as provisional inputs. Rebuild the patch against the approved base."""
    if not export_sections(handoff, source) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise PermissionError("Require a pinned export candidate")
    root = Path(directory).resolve(strict=True)
    edits = {}
    for path in handoff["write_paths"]:
        file = root / path
        if not file.is_file() or file.resolve() != file or file.stat().st_size > 256000:
            raise PermissionError("Invalid saved candidate file")
        edits[path] = file.read_bytes().decode("utf-8")
    if policy.digest(edits) != digest:
        raise PermissionError("Saved candidate digest mismatch")
    test = "tests/test_portable.py"
    if not edits[test].startswith(source[test]) or "// BEGIN JOB EXPORT\n" not in edits["saarang/ui/app.js"]:
        raise PermissionError("Saved candidate does not match this baseline")
    preserve_baseline(handoff, source, edits)
    units = discover_units(handoff, source, edits)
    if ([unit["test_case"] for unit in units] != [export_unit(handoff)] or
            reviewer.inspect_tests(source, edits, handoff) or tester.source_only_checks(handoff["checks"], edits)):
        raise PermissionError("Saved candidate does not match the approved tests")
    return edits


def extend_export_tests(handoff, source, saved, additions, *, repair=False):
    """Append regression subtests to the existing methods, preserving all previous code."""
    test = "tests/test_portable.py"
    names = {c["id"]: c["test_case"] for c in handoff["checks"]}
    if set(additions) != {"A04", "A07", "A09"}:
        raise PermissionError("Require all three export regression cases")
    original = saved[test]
    tree = ast.parse(original)
    methods = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    lines = original.splitlines(keepends=True)
    insertions = {}
    for key, body in additions.items():
        method = methods[names[key]]
        suffix = textwrap.indent(textwrap.dedent(body).strip("\n"), "        ") + "\n"
        if repair and key == "A04":
            # The rejected subtest asserted the wrong positions. Replace only that terminal subtest.
            old = method.body[-1]
            if not isinstance(old, ast.With) or "phase_order" not in ast.get_source_segment(original, old):
                raise PermissionError("Missing rejected phase-order subtest")
            method.body.pop()
            insertions[old.lineno - 1] = (old.end_lineno, suffix)
            continue
        insertions[method.end_lineno] = (method.end_lineno, suffix)
    for line, (end, suffix) in sorted(insertions.items(), reverse=True):
        lines[line:end] = [suffix]
    updated = "".join(lines)
    updated_tree = ast.parse(updated)
    after = {node.name: node for node in ast.walk(updated_tree) if isinstance(node, ast.FunctionDef)}
    for key in additions:
        previous = methods[names[key]]
        current = after[names[key]]
        extra = current.body[len(previous.body):]
        if repair and key == "A04" and "phase_order" not in additions[key]:
            raise PermissionError("Missing corrected phase-order subtest")
        if not reviewer.has_assertion(ast.Module(body=extra, type_ignores=[])) or not any(
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "subTest"
                for node in ast.walk(ast.Module(body=extra, type_ignores=[]))):
            raise PermissionError("Require an assertion and named regression subtest in each extended method")
        current.body = current.body[:len(previous.body)]
    if ast.dump(tree) != ast.dump(updated_tree):
        raise PermissionError("Saved test methods changed")
    edits = {**saved, test: updated}
    return export_patch(handoff, source, edits)


def export_patch(handoff, source, edits):
    changes = {}
    for path, text in edits.items():
        before = source[path].splitlines(keepends=True)
        result = text.splitlines(keepends=True)
        changes[path] = []
        for group in SequenceMatcher(None, before, result, autojunk=False).get_grouped_opcodes(3):
            changes[path].append(TextEdit(before="".join(before[group[0][1]:group[-1][2]]),
                                          after="".join(result[group[0][3]:group[-1][4]])))
    proposal = Candidate(edits=changes)
    if apply_edits(handoff, source, proposal) != edits:
        raise PermissionError("Reconstructed patch differs from the candidate")
    return proposal


def repair_export_ui(model, skill, context, effort, trace, task, attempt, saved):
    """Give the developer the rejected code and change only the two failing serializer sections."""
    handoff, source = context["handoff"], context["source"]
    path = "saarang/ui/app.js"
    ui = saved[path]
    start = ui.index("      if (!buildStates.has(detail.build))")
    end = ui.index("\n    }\n    if ((event.kind", start)
    planner = ui.index("    const plannerStages = ", end)
    boundary = ui.index("\n    if (entries.length", planner)
    sections = {"verification": ui[start:end], "planner": ui[planner:boundary]}
    stages = tester.planner_stages(source)
    data = {"sections": sections, "current_ui": ui.split("// BEGIN JOB EXPORT\n")[1].split("// END JOB EXPORT")[0],
            "independent_tests": context.get("independent_tests"),
            "checks": handoff["checks"], "requirements": handoff["requirements"], "steps": handoff["steps"],
            "evidence": context["evidence"], "producers": export_sources(source), "planner_stages": stages,
            "feedback": context["failed_candidate"], "task_feed": trace.memory.task_feed(handoff)}
    instructions = skill + """
Repair the two indicated sections of the rejected export. Return only verification and planner
as replacement JavaScript strings for the exact sections supplied. Preserve all surrounding code.
The reviewer rejected A04 phase_order. The old mapping shares case positions across phases, so
baseline A then B and candidate B then A produced candidate positions [1,0]. With candidate
verdicts [true,false], lookup by those positions incorrectly returns [false,true]. Assign positions
by the recorded order within the same revision, build, attempt and phase. Each phase starts at
zero. Match starts with their verdicts by case and occurrence, including repeated labels, while
preserving null starts and standalone verdicts. Keep the existing verificationHistory fields.
A07 lost a complete matching planner timeline because the stage allowlist is incomplete. Include
every exact name in planner_stages plus the existing valid names. Preserve the explicit stage and
status allowlists and all identity checks. Keep both declarations in the planner section.
"""
    with trace.step("compose_ui", task_id=task, attempt_number=attempt, correction=0,
                    reused_candidate=policy.digest(saved), handoff_digest=policy.digest(handoff),
                    input_digest=policy.digest(data), instructions_digest=policy.digest(instructions),
                    checks=[c["id"] for c in handoff["checks"]], steps=len(data["steps"]),
                    graph_nodes=len(data["evidence"]), producers=sorted(data["producers"]),
                    model=model.name, effort=effort,
                    episode_ids=[item["id"] for item in data["task_feed"]["episodes"]]) as step:
        response = model.structured(ExportRepair, instructions, data, effort=effort)
        step.details["response_digest"] = policy.digest(response.model_dump())
    changes = [TextEdit(before=original, after=getattr(response, name)) for name, original in sections.items()]
    return {**saved, **apply_edits(handoff, saved, Candidate(edits={path: changes}))}


def repair_test_boundary(handoff, source, saved, body):
    """Keep the corrected exporter and every original assertion outside the rejected A09 suffix."""
    test = "tests/test_portable.py"
    original = saved[test]
    lines = original.splitlines(keepends=True)
    tree = ast.parse(original)
    exported_classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Export"]
    if len(exported_classes) != 1:
        raise PermissionError("Require one saved Export test class")
    exported = exported_classes[0]
    methods = {node.name: node for node in exported.body if isinstance(node, ast.FunctionDef)}
    names = {c["id"]: c["test_case"] for c in handoff["checks"]}
    keys = ("A01", "A02", "A05", "A06", "A08", "A09")
    if any(names.get(key) not in methods for key in keys):
        raise PermissionError("Missing approved saved export method")
    privacy = methods[names["A09"]]
    suffix = [node.lineno for node in privacy.body if isinstance(node, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == "held_job" for t in node.targets)]
    if len(suffix) != 1:
        raise PermissionError("Missing or ambiguous rejected browser suffix")
    start = suffix[0]
    if "_export_rejections(" not in "".join(lines[start-1:privacy.end_lineno]):
        raise PermissionError("Missing rejected browser suffix")
    extra = ast.parse(textwrap.dedent(body))
    calls = [n.func.id for n in ast.walk(extra) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
    if ("_export_serialize" not in calls or any(name in calls for name in
            ("_export_rejections", "_export_downloads", "_export_control", "_export_node")) or
            not all(name in body for name in ("unsafe_stage", "unsafe_status")) or
            not reviewer.has_assertion(extra)):
        raise PermissionError("Require two independent serializer rejection cases")
    lines[start-1:privacy.end_lineno] = [textwrap.indent(textwrap.dedent(body).strip("\n"), "        ") + "\n"]
    old_guard = '@unittest.skipUnless(_export_ready(), "Requires Node, Playwright and Chromium")'
    browser_guard = '@unittest.skipUnless(_export_ready(), "Requires Playwright and Chromium")'
    node_guard = '@unittest.skipUnless(shutil.which("node"), "Requires Node")'
    class_guard = lines[exported.lineno - 2].strip()
    if len(exported.decorator_list) != 1 or class_guard not in {old_guard, node_guard}:
        raise PermissionError("Unexpected export discovery guard")
    lines[exported.lineno - 2] = node_guard + "\n"
    if len(privacy.decorator_list) == 1 and lines[privacy.lineno - 2].strip() in {old_guard, browser_guard}:
        del lines[privacy.lineno - 2]
    browser_methods = [methods[names[key]] for key in ("A01", "A02", "A05", "A06", "A08")]
    for method in sorted(browser_methods, key=lambda item: item.lineno, reverse=True):
        if not method.decorator_list:
            lines.insert(method.lineno - 1, "    " + browser_guard + "\n")
    ready = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_export_ready")
    if not ready.decorator_list:
        lines.insert(ready.lineno - 1, "@functools.lru_cache(maxsize=1)\n")
    updated = "".join(lines)
    compile(updated, test, "exec")
    return export_patch(handoff, source, {**saved, test: updated})


def correct_export_boundary(model, skill, context, effort, trace, task, attempt, grants, quality, check, saved):
    """Repair only the remaining test defect on a previously corrected exporter."""
    handoff, source = context["handoff"], context["source"]
    ui, test = "saarang/ui/app.js", "tests/test_portable.py"
    candidate = policy.digest(saved)
    checks = handoff["checks"]
    with trace.step("check_ui", task_id=task, attempt_number=attempt, reused_candidate=candidate) as step:
        files = {**source, **saved}
        code = saved[ui].split("// BEGIN JOB EXPORT\n")[1].split("// END JOB EXPORT")[0]
        if tester.export_preflight(grants, files, code) or tester.export_rejection_probe(quality, files):
            raise ValueError("Corrected UI failed preflight")
        browser = tester.browser_evidence(quality, files, checks, inspect_fields=True)
        step.details.update(downloads=browser["downloads"], completed_fields=browser["fields"])
        result = tester.export_regression_probe(grants, source, code)
        step.details["regression"] = result
        if not result["passed"]:
            raise ValueError("Corrected UI failed independent regression checks")
    methods = {m.name: ast.get_source_segment(saved[test], m)
               for m in ast.walk(ast.parse(saved[test])) if isinstance(m, ast.FunctionDef)}
    data = {"requirements": handoff["requirements"], "checks": checks, "steps": handoff["steps"],
            "independent_tests": context.get("independent_tests"),
            "evidence": context["evidence"], "feedback": context["failed_candidate"],
            "requested_methods": ["A09"], "current_ui": code, "downloads": browser["downloads"],
            "existing_methods": {c["id"]: methods[c["test_case"]] for c in checks if c["id"] in ("A05","A09")},
            "task_feed": trace.memory.task_feed(handoff), "producers": export_sources(source)}
    instructions = skill + """
The reviewer rejected the browser-dependent suffix of A09. Return only replacement Python statements
for that suffix under bodies.A09. The host retains the existing recursive privacy assertions, removes
the browser suffix beginning at held_job, and applies separate runtime guards. Use the existing snapshot,
job, event and copy variables. For each of unsafe_stage and unsafe_status, deep-copy the original
snapshot, mutate just the respective event field to an unapproved value and assert that the real
_export_serialize(invalid, invalid['jobs'][0]) raises subprocess.CalledProcessError. Use individually
named self.subTest blocks. A05 already verifies the actual browser alerts and zero downloads. A09 must
run with Node alone, independently of Playwright. Return only the statements, starting at column zero.
"""
    check()
    with trace.step("compose_tests", task_id=task, attempt_number=attempt, correction=0,
                    reused_candidate=candidate, handoff_digest=policy.digest(handoff),
                    input_digest=policy.digest(data), instructions_digest=policy.digest(instructions),
                    checks=[c["id"] for c in checks], steps=len(data["steps"]), graph_nodes=len(data["evidence"]),
                    producers=sorted(data["producers"]), model=model.name, effort=effort, repair_keys=["A09"],
                    episode_ids=[item["id"] for item in data["task_feed"]["episodes"]]) as step:
        response = model.structured(export_test_schema(["A09"]), instructions, data, effort=effort)
        step.details["response_digest"] = policy.digest(response.model_dump())
    if set(response.bodies) != {"A09"}:
        raise PermissionError("Only the A09 suffix may be repaired")
    check()
    with trace.step("check_methods", task_id=task, attempt_number=attempt, reused_candidate=candidate,
                    requested_methods=["A09"], received_methods=["A09"]) as step:
        proposal = repair_test_boundary(handoff, source, saved, response.bodies["A09"])
        return check_export_methods(handoff, source, proposal, grants, context, trace, task, attempt, step)


def correct_export_references(model, skill, context, effort, trace, task, attempt, grants, quality, check, saved):
    """Resolve the remaining review findings without regenerating the verified timeline or phase mapping."""
    handoff, source = context["handoff"], context["source"]
    ui, test = "saarang/ui/app.js", "tests/test_portable.py"
    candidate = policy.digest(saved)
    checks = handoff["checks"]
    current = saved[ui]
    start = current.index("  const planChecks = ", current.index("// BEGIN JOB EXPORT"))
    end = current.index("  const planner = snapshot.planner_timelines", start)
    evidence = current[start:end]
    tree = ast.parse(saved[test])
    methods = {m.name: m for m in ast.walk(tree) if isinstance(m, ast.FunctionDef)}
    selected = {c["id"]: methods[c["test_case"]] for c in checks if c["id"] in ("A01", "A09")}
    data = {"requirements": handoff["requirements"], "checks": checks, "steps": handoff["steps"],
            "independent_tests": context.get("independent_tests"),
            "evidence": context["evidence"], "feedback": context["failed_candidate"],
            "current_section": evidence, "existing_methods": {key: ast.get_source_segment(saved[test], node)
                                                                for key, node in selected.items()},
            "task_feed": trace.memory.task_feed(handoff), "producers": export_sources(source),
            "browser_fixture": tester.EXPORT_BROWSER.split("const results = [];")[0]}
    instructions = skill + """
Repair only the two missing safe references identified at review. Return evidence as a replacement
for current_section and tests as an object of Python method-body additions keyed A01 and A09.
The prior review cited A01 and A09. The repository verify producer returns case_digest on both
before and after. Preserve each present lowercase 64-hex case_digest in its own evidence phase.
The repository plan contains a commit even when evidence is absent. Preserve a valid lowercase
40-hex plan.commit independently as optional top-level planned_commit. Never invent evidence.base.
Omit invalid or missing references. Keep the existing fields, privacy allowlists, null evidence,
verdict arrays, ordering, and the approved separate planned and observed collections.
Append only statements to each named method. A01 already downloads the completed job with a
40-character plan.commit of 'a' repeated 40 times. Assert its planned_commit and preserve the
existing assertions. A09 uses the existing snapshot, job, event and copy variables. Add independent
named serializer subtests for a planned commit without evidence, valid distinct phase digests and
rejection of malformed reference values. Verify that missing evidence remains null, and that
the invalid references cannot appear in the serialized JSON. A09 must remain browser-independent.
Keep the existing test bodies intact. No extra imports outside methods, no browser calls in A09,
no additional methods, and no changes beyond the supplied section and test additions.
"""
    check()
    with trace.step("compose_tests", task_id=task, attempt_number=attempt, correction=0,
                    reused_candidate=candidate, handoff_digest=policy.digest(handoff),
                    input_digest=policy.digest(data), instructions_digest=policy.digest(instructions),
                    checks=[c["id"] for c in checks], steps=len(data["steps"]), graph_nodes=len(data["evidence"]),
                    producers=sorted(data["producers"]), model=model.name, effort=effort,
                    episode_ids=[item["id"] for item in data["task_feed"]["episodes"]]) as step:
        result = model.structured(ExportReferences, instructions, data, effort=effort)
        step.details["response_digest"] = policy.digest(result.model_dump())
    if set(result.tests) != set(selected):
        raise PermissionError("Require exactly the assigned reference tests")
    check()
    changes = [TextEdit(before=evidence, after=result.evidence.rstrip("\n") + "\n")]
    updated = apply_edits(handoff, saved, Candidate(edits={ui: changes}))
    lines = saved[test].splitlines(keepends=True)
    for key, node in sorted(selected.items(), key=lambda item: item[1].end_lineno, reverse=True):
        body = textwrap.dedent(result.tests[key]).strip("\n")
        extra = ast.parse(body)
        if not reviewer.has_assertion(extra) or (key == "A09" and "_export_serialize(" not in body):
            raise PermissionError("Missing reference assertions")
        lines.insert(node.end_lineno, textwrap.indent(body, "        ") + "\n")
    updated[test] = "".join(lines)
    proposal = export_patch(handoff, source, updated)
    with trace.step("check_ui", task_id=task, attempt_number=attempt, reused_candidate=candidate) as step:
        files = {**source, **updated}
        code = updated[ui].split("// BEGIN JOB EXPORT\n")[1].split("// END JOB EXPORT")[0]
        if tester.export_preflight(grants, files, code) or tester.export_rejection_probe(quality, files):
            raise ValueError("Reference repair failed current UI checks")
        browser = tester.browser_evidence(quality, files, checks, inspect_fields=True)
        step.details.update(downloads=browser["downloads"], completed_fields=browser["fields"])
        probe = tester.export_regression_probe(grants, source, code)
        step.details["regression"] = probe
        if not probe["passed"]:
            raise ValueError("Reference repair failed the A04 or A07 regression")
    with trace.step("check_methods", task_id=task, attempt_number=attempt, reused_candidate=candidate,
                    requested_methods=sorted(selected), received_methods=sorted(result.tests)) as step:
        return check_export_methods(handoff, source, proposal, grants, context, trace, task, attempt, step)


def reuse_export(model, skill, context, effort, trace, task, attempt, grants, quality, check, saved, *, repair=False):
    """Recheck the saved UI, then ask for test additions only. Normal build gates still apply."""
    handoff, source = context["handoff"], context["source"]
    ui, test = "saarang/ui/app.js", "tests/test_portable.py"
    candidate = policy.digest(saved)
    if repair:
        privacy = saved[test].split("def test_export_privacy_allowlist_unit", 1)[-1]
        if "_export_rejections(" in privacy:
            return correct_export_boundary(model, skill, context, effort, trace, task, attempt,
                                           grants, quality, check, saved)
        if "unsafe_stage" in privacy and "unsafe_status" in privacy:
            return correct_export_references(model, skill, context, effort, trace, task, attempt,
                                             grants, quality, check, saved)
    if repair:
        saved = repair_export_ui(model, skill, context, effort, trace, task, attempt, saved)
        check()
    with trace.step("check_ui", task_id=task, attempt_number=attempt, reused_candidate=candidate) as step:
        files = {**source, **saved}
        code = saved[ui].split("// BEGIN JOB EXPORT\n")[1].split("// END JOB EXPORT")[0]
        if tester.export_preflight(grants, files, code) or tester.export_rejection_probe(quality, files):
            raise ValueError("Saved export failed current UI checks")
        browser = tester.browser_evidence(quality, files, handoff["checks"], inspect_fields=True)
        step.details.update(downloads=browser["downloads"], completed_fields=browser["fields"])
        if repair:
            result = tester.export_regression_probe(grants, source, code)
            step.details["regression"] = result
            if not result["passed"]:
                raise ValueError("Export regression probe failed")
    keys = ["A04", "A07", "A09"]
    checks = handoff["checks"]
    methods = {m.name: ast.get_source_segment(saved[test], m)
               for m in ast.walk(ast.parse(saved[test])) if isinstance(m, ast.FunctionDef)}
    data = {"requirements": handoff["requirements"], "checks": checks, "steps": handoff["steps"],
            "independent_tests": context.get("independent_tests"),
            "evidence": context["evidence"], "feedback": context["failed_candidate"],
            "requested_methods": keys, "current_ui": code, "downloads": browser["downloads"],
            "existing_methods": {c["id"]: methods[c["test_case"]] for c in checks if c["id"] in keys},
            "browser_fixture": tester.EXPORT_BROWSER.split("const results = [];")[0],
            "task_feed": trace.memory.task_feed(handoff), "producers": export_sources(source)}
    instructions = skill + """
The saved UI and tests are fixed inputs. Return only Python statements to append inside each of
the three existing methods, as a bodies object keyed by A04, A07 and A09. Start at column zero.
Use named self.subTest blocks. Keep all original statements and assertions. No new definitions,
imports outside the methods, source assertions, mocks or skips. Use the existing local helpers.
A04: use the existing check and event helpers. Within one build, baseline A then B and candidate
B then A have opposite ordering. Give both phases distinct Boolean results. Check start/verdict
pairs and assert the candidate positions are [0,0,1,1] and index the correct after.checks verdicts.
Also cover two start/verdict pairs for a repeated label in the same phase, with distinct positions.
A07: use the existing job, event and first planner entry. Exercise a valid matching timeline with
preflight, recall, repo_read, graphify_index, context, validate, build, compose_ui, check_methods,
sandbox, browser_gate and review. Use PostgreSQL timestamps with a space and +00, reverse the input,
include a foreign entry, and assert every matching stage, status and timestamp in chronological order.
A09: retain the privacy test. Add separate unsafe_stage and unsafe_status subtests using independent
copies and a full browser snapshot with mode, runner, desktop, generation, sample, repository,
pending_creations, linear_retries, jobs and events. Use the visible held job and filed event from
browser_fixture with valid IDs and display fields, mutating only stage or status to an unapproved
synthetic label. Call _export_rejections once with both snapshots. Assert one generic alert
'Unable to export this job.' and zero downloads for each. The alerts field is a list, downloads an int.
Return all three additions in one response. No edits to the UI, existing methods or other files.
"""
    if repair:
        data["planner_stages"] = tester.planner_stages(source)
        instructions += """
For this repair, A04 replaces only the terminal with self.subTest(name='phase_order') block,
whose old expectations were incorrect. Return the entire corrected named block. Use the existing
check(identifier, attempt, build, phase, passed, case) helper and event helper. Use build 10 and
attempt 2 for the current evidence. Set the after.checks list to [True, False] and make candidate
two pass and one fail. Assert both the ordered positions and lookup of verdicts by position.
The original repeated_case_label block is preserved separately. A07 appends a new named block using
the existing entry and base, with the entire planner_stages list and a distinct timestamp per stage.
For A09 the approved plan supersedes the general browser guidance above. Append only direct
serializer rejection checks for unsafe_stage and unsafe_status, independent of Playwright.
The saved A05 already tests the browser alerts and zero downloads for both conditions.
Do not repeat the existing method or class headers.
"""
    check()
    with trace.step("compose_tests", task_id=task, attempt_number=attempt, correction=0,
                    reused_candidate=candidate, handoff_digest=policy.digest(handoff),
                    input_digest=policy.digest(data), instructions_digest=policy.digest(instructions),
                    checks=[c["id"] for c in checks], steps=len(data["steps"]), graph_nodes=len(data["evidence"]),
                    producers=sorted(data["producers"]), model=model.name, effort=effort, repair_keys=keys,
                    episode_ids=[item["id"] for item in data["task_feed"]["episodes"]]) as step:
        response = model.structured(export_test_schema(keys), instructions, data, effort=effort)
        step.details["response_digest"] = policy.digest(response.model_dump())
    check()
    with trace.step("check_methods", task_id=task, attempt_number=attempt, reused_candidate=candidate,
                    requested_methods=keys, received_methods=sorted(response.bodies)) as step:
        proposal = extend_export_tests(handoff, source, saved, response.bodies, repair=repair)
        return check_export_methods(handoff, source, proposal, grants, context, trace, task, attempt, step)


def check_export_methods(handoff, source, proposal, grants, context, trace, task, attempt, step):
    checks = handoff["checks"]
    edits = apply_edits(handoff, source, proposal)
    units = discover_units(handoff, source, edits)
    preview = {**handoff, "task_checks_only": True, "unit_tests": units}
    result = developer.run_suite(grants, preview, source, edits, context["protected_test"],
                                 ("dev_read", "dev_write", "dev_test"), incremental=True)
    step.details.update(candidate=result["candidate"], unit_tests=units, test_timings=result["test_timings"])
    if not result["passed"]:
        step.details["failure"] = result["diagnostic"]
        step.details["diagnostic_file"] = save_diagnostic(trace, task, attempt, edits, result["diagnostic"])
        raise ValueError("Reused candidate failed current checks")
    if result["acceptance_ids"] != [c["id"] for c in checks] or result["unit_count"] != 1:
        raise ValueError("Incomplete export verification")
    step.details["acceptance_ids"] = result["acceptance_ids"]
    return proposal


def export_candidate(model, skill, context, effort, trace, task, attempt, grants, quality, check):
    """One proposal with one bounded correction per phase. Only the combined candidate can pass."""
    source = context["source"]
    handoff = context["handoff"]
    sections = export_sections(handoff, source)
    ui, test = "saarang/ui/app.js", "tests/test_portable.py"
    common = {"requirements": handoff["requirements"], "checks": handoff["checks"],
              "independent_tests": context.get("independent_tests"),
              "export_contract": tester.export_contract(), "planner_stages": tester.planner_stages(source),
              "action": handoff["action"], "steps": handoff["steps"], "deliverable": handoff["deliverable"],
              "evidence": context["evidence"], "producers": export_sources(source),
              "feedback": context["failed_candidate"], "browser": tester.browser_guidance(),
              "browser_fixture": tester.EXPORT_BROWSER.split("const results = [];")[0],
              "fixture": source["saarang/fixture.py"], "audit": source["saarang/audit.py"],
              "write_paths": handoff["write_paths"], "read_paths": handoff["read_paths"],
              "protected_test": context["protected_test"], "base_commit": handoff["base_commit"],
              "max_attempts": handoff["max_attempts"], "stop": handoff["stop"], "pass": handoff["pass"]}
    prior = context.get("prior_sections") or {}
    if prior:
        common["previous_ui"] = prior["ui"]
        if "observation" in prior:
            common["observation"] = prior["observation"]

    def generate(stage, schema, instructions, data, correction):
        check()
        # Each isolated call gets the latest durable task events, including the preceding UI probe.
        data = {**data, "task_feed": trace.memory.task_feed(handoff)}
        with trace.step(stage, task_id=task, attempt_number=attempt, correction=correction,
                        handoff_digest=policy.digest(handoff), input_digest=policy.digest(data),
                        instructions_digest=policy.digest(instructions),
                        checks=[c["id"] for c in data["checks"]], steps=len(data["steps"]),
                        graph_nodes=len(data["evidence"]), producers=sorted(data["producers"]),
                        model=model.name, effort=effort, input_fields=sorted(data),
                        repair_keys=data.get("repair_keys", []),
                        episode_ids=[item["id"] for item in data["task_feed"]["episodes"]]) as step:
            result = model.structured(schema, instructions, data, effort=effort)
            step.details["response_digest"] = policy.digest(result.model_dump())
            return result

    ui_data = {**common, "sections": sections, "ui": source[ui]}
    ui_prompt = skill + """
This is the UI stage. The scoped response schema supersedes the general edit format. The host
assembles the edits, runs the serializer and clicks the button before requesting any tests.
Return only JavaScript, one line per string. functions defines serializeJobExport(snapshot, jobId)
and its helpers as a standalone pure block above detail(). Throw for invalid journal identity.
Resolve exactly one matching job in snapshot.jobs. The action calls serializeJobExport(data, job.id).
navigation replaces just the navigate declaration. A click on a card without an id passes undefined.
The default id=null loses this distinction and returns to Jobs without a button. Preserve undefined
for destination "Job" and null for other destinations. Keep the existing body. The selected malformed
job must render, and pressing Export JSON must alert and download nothing. If cards lack IDs,
they must still be individually selectable. For this case, use card_selection to replace
the single Job card click handler and detail_selection to replace the single job lookup.
Retain the clicked malformed record for rendering only; it must never become a valid export identity.
Keep numeric ID selection unchanged for valid jobs. Return null for either unchanged fragment.
timeline replaces only the given fragment. Preserve the surrounding loop and balanced braces.
action is the button and download handler inserted immediately after the actions declaration.
Use window.alert with a fixed message for rejected input. Preserve patch and polling.
Use the supplied browser fixture and actual producers. The fixture hashes ticket + revision while
the Store hashes a JSON pair. Always use the recorded run_id. The browser fixture uses unordered
events, a non-job runner event can occur in a real Store, and verification kind is "verification check".
Keep the planned commit distinct from the observed evidence base. A repository result can carry
a 40-character lowercase hex base and the fixture Store uses a 64-character hex base.
Use the supplied project build and verify producers for repository evidence when available.
Check job.id and revision, numeric identities,
event.detail for verification and approval pairs, and snapshot.planner_timelines[job.id].
Return job_id, revision, run_id, outcome, requirements:{job_id,revision},
events:[{id,stage,status,created,attempt}], approvals:[{id,kind,action}], planned_checks:[numeric positions],
evidence:{candidate,base,suite,before:{exit,checks},after:{exit,checks}} with Boolean arrays and safe digests,
verification_history:[{position,attempt,build,phase,passed}], optional planner:{run_id,timeline}.
Use null or absence for missing evidence. Preserve all contract constraints.
If correcting, use the previous sections and the observed failure. Keep working behavior.
For review feedback, previous_ui_function_line is one-based within previous_ui.functions.
Use the condition and reproduction to check the previous code against the stated acceptance outcome.
Use export_contract and the full planner_stages list from the pinned history producer. Preserve
all matching entries, including test_plan, test_plan_review and test_acceptance when present.
Guard date conversion against non-primitive timestamps. Check the same verification cases across phases
in different order, preserving repeated occurrences and distinct builds.
"""
    for correction in range(2):
        product = generate("compose_ui", ExportUI, ui_prompt, ui_data, correction)
        code = "\n".join(product.functions)
        changes = [
            TextEdit(before=sections["detail"], after="// BEGIN JOB EXPORT\n" + code +
                     "\n// END JOB EXPORT\n\n" + sections["detail"]),
            TextEdit(before=sections["timeline"], after="\n".join(product.timeline)),
            TextEdit(before=sections["actions"], after=sections["actions"] + "\n" + "\n".join(product.action))]
        if product.navigation != sections["navigation"]:
            changes.append(TextEdit(before=sections["navigation"], after=product.navigation))
        for field in ("card_selection", "detail_selection"):
            fragment = getattr(product, field)
            if fragment is not None and fragment != sections[field]:
                changes.append(TextEdit(before=sections[field], after=fragment))
        check()
        with trace.step("check_ui", task_id=task, attempt_number=attempt, correction=correction) as step:
            try:
                updated = apply_edits(handoff, source, Candidate(edits={ui: changes}))
                preserve_baseline(handoff, source, updated)
                step.details["ui_digest"] = policy.digest(updated)
                stage = tester.export_preflight(grants, {**source, **updated}, code)
                if not stage:
                    browser = tester.browser_evidence(quality, {**source, **updated}, handoff["checks"],
                                                      inspect_fields=True)
                    step.details.update(downloads=browser["downloads"], completed_fields=browser["fields"])
                    failure = tester.export_rejection_probe(quality, {**source, **updated})
                    if not failure:
                        step.details["rejections"] = ["absent_job_id", "wrong_build", "foreign_job"]
                        break
                else:
                    failure = {"stage": stage}
            except tester.BrowserFailure as error:
                failure = {"stage": error.code}
            except EditError as error:
                failure = error.rejection.model_dump(exclude_none=True)
            step.details["failure"] = failure
            step.finish("failed", "ui_preflight")
            limit_issues(trace, handoff, step, ["ui:" + failure.get("stage", failure.get("code", "edit"))])
            ui_data.update(previous_ui=product.model_dump(), observation=failure)
            context["prior_sections"] = {"ui": product.model_dump(), "observation": failure}
    else:
        raise EditError("ui_preflight", handoff["write_paths"].index(ui))

    end = sections["test_end"]
    support = tester.export_support()
    test_data = {**common, "current_ui": product.model_dump(),
                 "completed_fields": browser["fields"], "test_file": source[test],
                 "helpers": support.split("_EXPORT_BROWSER = ", 1)[0],
                 "unit_name": export_unit(handoff),
                 "downloads": browser["downloads"], "previous_tests": prior.get("tests")}
    bodies = dict(prior.get("tests", {}))
    if prior.get("repair_keys"):
        test_data["repair_keys"] = prior["repair_keys"]
    keys = [c["id"] for c in handoff["checks"]] + ["unit"]
    for correction in range(2):
        requested = test_data.get("repair_keys", keys)
        test_data["requested_methods"] = requested
        instructions = export_test_instructions(skill, requested)
        output = generate("compose_tests", export_test_schema(requested), instructions, test_data, correction)
        check()
        with trace.step("check_methods", task_id=task, attempt_number=attempt, correction=correction) as step:
            unexpected = output.bodies.keys() - set(requested)
            missing = [key for key in requested if key not in output.bodies]
            step.details.update(requested_methods=requested, missing_methods=missing,
                                received_methods=[key for key in requested if key in output.bodies])
            if unexpected or missing:
                # An incomplete answer is provisional. Never execute it or overwrite a retained body.
                if not unexpected:
                    bodies.update(output.bodies)
                repair_keys = requested if unexpected else missing
                failure = {"code": "unexpected_method_keys" if unexpected else "missing_acceptance",
                           "missing_methods": missing, "unexpected_count": len(unexpected)}
                step.details["failure"] = failure
                step.finish("failed", "method_coverage")
                limit_issues(trace, handoff, step, ["method:" + key for key in repair_keys])
                test_data.update(previous_tests=bodies, observation=failure, repair_keys=repair_keys)
                context["prior_sections"] = {"ui": product.model_dump(), "tests": bodies,
                                             "observation": failure, "repair_keys": repair_keys}
                index = keys.index(repair_keys[0])
                continue
            bodies.update(output.bodies)
            try:
                addition = support + "\n" + export_methods(handoff, bodies)
                proposal = Candidate(edits={ui: changes, test: [TextEdit(before=end, after=end + addition)]})
                edits = apply_edits(handoff, source, proposal)
                preserve_baseline(handoff, source, edits)
                units = discover_units(handoff, source, edits)
                preview = {**handoff, "task_checks_only": True, "unit_tests": units}
                for replay in range(1 if handoff.get("issue_retries") else 2):
                    result = developer.run_suite(grants, preview, source, edits, context["protected_test"],
                                                 ("dev_read", "dev_write", "dev_test"), incremental=True)
                    if handoff.get("issue_retries") or result["passed"]:
                        break
                    observation = result["diagnostic"]["failures"][0]
                    if observation.get("kind") != "timeout" and observation.get("browser_error") not in (
                            "timeout", "renderer_startup", "navigation_startup"):
                        break
                    if replay:
                        step.details.update(failure=result["diagnostic"], candidate=result["candidate"],
                                            diagnostic_file=save_diagnostic(
                                                trace, task, attempt, edits, result["diagnostic"]))
                        step.finish("failed", "browser_execution")
                        raise RuntimeError("Repeated browser timeout on the same candidate")
                    step.details["execution_retry"] = result["diagnostic"]
                    check()
                step.details.update(test_timings=result["test_timings"], candidate=result["candidate"],
                                    unit_tests=units)
                if "browser_replay" in result:
                    step.details["browser_replay"] = result["browser_replay"]
                if result["passed"]:
                    step.details["acceptance_ids"] = result["acceptance_ids"]
                    return proposal, {"ui": product.model_dump(), "tests": bodies}
                failure = result["diagnostic"]
                index = failure["failures"][0].get("index")
                test_data["first_method_line"] = len((source[test] + support + "\n").splitlines()) + 1
                methods = ast.parse(export_methods(handoff, bodies)).body[0].body
                test_data["method_lines"] = {m.name: test_data["first_method_line"] + m.lineno - 1
                                             for m in methods}
            except EditError as error:
                failure = error.rejection.model_dump(exclude_none=True)
                index = error.rejection.check_index
            step.details["failure"] = failure
            if failure.get("failures"):
                step.details["diagnostic_file"] = save_diagnostic(trace, task, attempt, edits, failure)
            step.finish("failed", "method_preflight")
            repair_keys = method_feedback(trace, handoff, step, failure, keys)
            test_data.update(previous_tests=bodies, observation=failure, repair_keys=repair_keys)
            context["prior_sections"] = {"ui": product.model_dump(), "tests": bodies,
                                         "observation": failure, "repair_keys": test_data["repair_keys"]}
    raise EditError("method_preflight", handoff["write_paths"].index(test), check_index=index)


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
                  "review_changes_required", "missing_acceptance", "duplicate_acceptance",
                  "missing_unit", "invalid_test_definition", "ui_preflight", "method_preflight"]
    field: Literal["response", "edits", "unit_tests", "test_file", "test_case", "source_digest"] = "response"
    index: int | None = Field(default=None, ge=0, lt=30)
    line: int | None = Field(default=None, ge=1, le=1048576)
    column: int | None = Field(default=None, ge=1, le=1048576)
    path_index: int | None = Field(default=None, ge=0, lt=20)
    anchor_index: int | None = Field(default=None, ge=0, lt=30)
    check_index: int | None = Field(default=None, ge=0, lt=100)
    syntax_kind: Literal["indentation", "unclosed", "string", "delimiter", "syntax"] | None = None


def review_feedback(handoff, verdict, edits=None):
    """Use the same approved references for a live correction and a resumed build."""
    findings = verdict["findings"]
    locations = [Rejection(category="review", code="review_changes_required", field="edits",
                           path_index=handoff["write_paths"].index(f["path"]), line=f["line"]
                           ).model_dump(exclude_none=True) for f in findings[:4]]
    return {"issue": "Reviewer rejected the candidate. Recheck the approved requirements and indicated "
                     "locations. Preserve all existing behavior.",
            "candidate": verdict["candidate"], "validation": locations,
            "findings": reviewer.feedback(handoff, findings, edits)}


def resume_acceptance(trace, handoff, attempt, suite):
    """Use the same persisted evidence for an immediate correction and after a restart."""
    row = trace.db.execute("""
        SELECT r.id, p.attempt, p.details->>'candidate' AS candidate,
               f.details->>'diagnostic_file' AS diagnostic, f.reason
        FROM planner_steps p JOIN planner_steps r ON r.run_id=p.run_id AND r.task_id=p.task_id
        LEFT JOIN planner_steps f ON f.run_id=r.run_id AND f.task_id=r.task_id
          AND f.step='method_feedback' AND f.details->>'acceptance_step'=r.id::text
        WHERE p.run_id=%s AND p.task_id=%s AND p.step='implement' AND p.attempt<=%s
          AND r.id>p.id AND r.step='test_acceptance' AND r.status='failed'
          AND r.details->>'gate'='developer' AND r.reason='independent_acceptance_failed'
          AND r.details->>'candidate'=p.details->>'candidate'
          AND NOT EXISTS (SELECT 1 FROM planner_steps later WHERE later.run_id=p.run_id AND later.task_id=p.task_id
                          AND later.step='implement' AND later.id>p.id AND later.status='passed')
        ORDER BY r.id DESC LIMIT 1
    """, (trace.run_id, handoff["task"], attempt)).fetchone()
    if not row:
        return None
    if row["reason"] == "issue_limit":
        raise RuntimeError("Independent acceptance correction limit reached")
    results = tester.acceptance_evidence(trace.db, trace.run_id, handoff, suite, row["candidate"],
                                         "developer", row["id"], "failed")
    failures = [result for result in results if not result["passed"]]
    if not failures or not re.fullmatch(r"[a-zA-Z0-9_-]+\.json", row["diagnostic"] or ""):
        raise PermissionError("Missing independent correction evidence")
    return {"issue": "Correct the failed frozen cases using anchored edits against the supplied candidate.",
            "candidate": row["candidate"], "failures": failures, "step_id": row["id"],
            "passed_cases": [result["case"] for result in results if result["passed"]],
            "correction_file": row["diagnostic"], "attempt": row["attempt"]}


def correction_source(trace, handoff, source, feedback):
    path = versions.root() / "diagnostics" / feedback["correction_file"]
    if path.is_symlink() or not path.is_file():
        raise PermissionError("Missing independent correction candidate")
    record = json.loads(path.read_text())
    edits = record["edits"]
    if (record["run"] != trace.run_id or record["task"] != handoff["task"]
            or record["attempt"] != feedback["attempt"] or policy.digest(edits) != feedback["candidate"]
            or not set(edits) <= set(handoff["write_paths"])):
        raise PermissionError("Independent correction candidate changed")
    return {**source, **edits}


def correct_candidate(handoff, source, prior, response, failures):
    """Retain all untouched files, passing tests, unit tests and shared test helpers."""
    changed = apply_edits(handoff, prior, response)
    failed = {item["check_id"] for item in failures}
    for path in {check["test_file"] for check in handoff["checks"]} & changed.keys():
        allowed = {check["test_case"] for check in handoff["checks"]
                   if check["test_file"] == path and check["id"] in failed}
        def retained(text):
            tree = ast.parse(text)
            for cls in tree.body:
                if isinstance(cls, ast.ClassDef):
                    for method in cls.body:
                        if isinstance(method, ast.FunctionDef) and method.name in allowed:
                            method.body = []
            return ast.dump(tree)
        try:
            if retained(prior[path]) != retained(changed[path]):
                raise EditError("baseline_test_changed", handoff["write_paths"].index(path))
        except SyntaxError as error:
            raise syntax_error(error, handoff["write_paths"].index(path)) from None
    updated = {**prior, **changed}
    return export_patch(handoff, source, {path: updated[path] for path in handoff["write_paths"]
                                          if updated[path] != source[path]})


def resume_review(trace, handoff, attempt, source):
    """Reopen native review evidence and the exact rejected candidate as data only."""
    row = trace.db.execute("""
        SELECT r.id, r.reason, r.details, p.attempt, p.details->>'candidate' AS candidate
        FROM planner_steps p JOIN planner_steps r ON r.run_id=p.run_id AND r.task_id=p.task_id
        WHERE p.run_id=%s AND p.task_id=%s AND p.step='implement' AND p.attempt<=%s
          AND p.status='passed' AND r.id>p.id AND r.step='review' AND r.status='blocked'
          AND r.details->>'candidate'=p.details->>'candidate'
          AND NOT EXISTS (SELECT 1 FROM planner_steps later WHERE later.run_id=p.run_id AND later.task_id=p.task_id
                          AND later.step='implement' AND later.id>p.id AND later.status='passed')
        ORDER BY r.id DESC LIMIT 1
    """, (trace.run_id, handoff["task"], attempt)).fetchone()
    if not row:
        return None
    if row["reason"] == "repeated_review_finding":
        raise PermissionError("Repeated independent review finding; no further redraft")
    native = finished_evidence(trace.db, trace.run_id, row["id"], "review", handoff["task"], "reviewer")
    details = row["details"]
    findings = native["payload"].get("turn", {}).get("reply", {}).get("findings")
    filename = details.get("review_repair_file")
    binding = [trace.run_id, handoff, policy.digest(source), row["attempt"], row["candidate"], findings, filename]
    if (row["reason"] != "changes_required" or not isinstance(filename, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]+\.json", filename)
            or details.get("review_inputs_digest") != policy.digest(binding)
            or native["payload"].get("review_inputs_digest") != policy.digest(binding)
            or findings != details.get("findings")):
        raise PermissionError("Missing exact rejected review correction evidence")
    scoped = review_feedback(handoff, {"candidate": row["candidate"], "findings": findings})
    return {**scoped, "review_locations": [(item["path"], item["line"]) for item in findings],
            "review_step": row["id"], "correction_file": filename, "attempt": row["attempt"]}


def review_delta(handoff, source, prior, response, feedback):
    changes = apply_edits(handoff, prior, response)
    allowed = {}
    for path, line in feedback["review_locations"]:
        allowed.setdefault(path, set()).add(line - 1)
    if not changes or not changes.keys() <= allowed.keys():
        raise PermissionError("Review correction edits outside the flagged source")
    for path, updated in changes.items():
        opcodes = SequenceMatcher(None, prior[path].splitlines(keepends=True),
                                  updated.splitlines(keepends=True), autojunk=False).get_opcodes()
        touched = set()
        for action, start, end, *_ in opcodes:
            if action == "equal":
                continue
            permitted = allowed[path]
            if ((start == end and not {start, start - 1} & permitted)
                    or (start != end and not set(range(start,end)) <= permitted)):
                raise PermissionError("Review correction changed an unflagged source line")
            touched.update(permitted & ({start, start - 1} if start == end else set(range(start,end))))
        if touched != allowed[path]:
            raise PermissionError("Review correction did not address every cited source line")
    if changes.keys() != allowed.keys():
        raise PermissionError("Review correction omitted an affected path")
    failures = [f for f in feedback["findings"] if "check_id" in f]
    return correct_candidate(handoff, source, prior, response, failures)


def preserve_review_rejection(trace, step, handoff, source, state, findings):
    candidate = policy.digest(state["edits"])
    attempt = state["attempt"]
    if len(handoff["checks"]) != 1 and any(not item.get("check_id") for item in findings):
        step.details["checklist_review"].update(disposition="unmapped", reason="exact_review_item_required")
        step.finish("blocked", "unscoped_review_finding")
        return
    previous = trace.db.execute("""SELECT details FROM planner_steps WHERE run_id=%s AND task_id=%s
                                    AND step='review' AND status='blocked' AND reason='changes_required'
                                    ORDER BY id DESC LIMIT 1""", (trace.run_id, handoff["task"])).fetchone()

    def signature(items):
        return {(f["path"], f.get("check_id"), f.get("issue"), f["defect"].casefold().strip()) for f in items}

    if previous and signature(findings) & signature(previous["details"].get("findings", [])):
        step.finish("blocked", "repeated_review_finding")
        return
    filename = save_diagnostic(trace, handoff["task"], attempt, state["edits"], findings)
    step.details.update(review_repair_file=filename, review_inputs_digest=policy.digest(
        [trace.run_id, handoff, policy.digest(source), attempt, candidate, findings, filename]))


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
    def __init__(self, code, path_index, line=None, anchor_index=None, check_index=None, column=None, syntax_kind=None):
        super().__init__("Candidate edit rejected")
        self.rejection = Rejection(category="edit", field="edits", code=code, path_index=path_index,
                                   line=line, anchor_index=anchor_index, check_index=check_index,
                                   column=column, syntax_kind=syntax_kind)


def syntax_error(error, index):
    """Keep numeric coordinates and a safe category. Python messages can embed source text."""
    message = error.msg.lower()
    if isinstance(error, IndentationError):
        kind = "indentation"
    elif "string" in message:
        kind = "string"
    elif "never closed" in message:
        kind = "unclosed"
    elif "parenthesis" in message or "bracket" in message:
        kind = "delimiter"
    else:
        kind = "syntax"
    line = error.lineno if error.lineno and 0 < error.lineno <= 1048576 else None
    column = error.offset if error.offset and 0 < error.offset <= 1048576 else None
    return EditError("invalid_syntax", index, line=line, column=column, syntax_kind=kind)


def apply_edits(handoff, source, response):
    """Resolve disjoint, unique anchors against the original source before changing any text."""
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
        for anchor_index, change in enumerate(changes):
            if "\0" in change.after:
                raise PermissionError("Invalid replacement text")
            start = original.find(change.before)
            if start < 0:
                raise EditError("missing_anchor", index, anchor_index=anchor_index)
            if original.find(change.before, start + 1) >= 0:
                raise EditError("ambiguous_anchor", index, anchor_index=anchor_index)
            if change.before == change.after:
                raise EditError("unchanged_edit", index, anchor_index=anchor_index)
            spans.append((start, start + len(change.before), change.after, anchor_index))
        spans.sort()
        for left, right in zip(spans, spans[1:]):
            if left[1] > right[0]:
                raise EditError("overlapping_anchors", index, anchor_index=right[3])
        updated = original
        for start, end, replacement, _ in reversed(spans):
            updated = updated[:start] + replacement + updated[end:]
        if updated == original:
            raise EditError("unchanged_edit", index)
        edits[path] = updated
    return edits


def edit_record(handoff, source, response, edits):
    """Retain a bounded, replay-checkable structural fingerprint, never raw rejected text."""
    entries = []
    for path in sorted(response.edits):
        original = source[path]
        for index, change in enumerate(response.edits[path]):
            start = original.index(change.before)
            entries.append({"path_index": handoff["write_paths"].index(path), "anchor_index": index,
                            "offset": start, "length": len(change.before), "replacement_length": len(change.after),
                            "before_digest": policy.digest(change.before), "after_digest": policy.digest(change.after)})
    return {"source_digest": policy.digest(source), "candidate": policy.digest(edits),
            "patch_digest": policy.digest(response.model_dump()), "count": len(entries),
            "anchors": entries[:30], "truncated": len(entries) > 30}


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
            except SyntaxError as error:
                raise syntax_error(error, index) from None
            except (ValueError, RecursionError):
                raise EditError("invalid_syntax", index) from None
            def inventory(tree):
                for owner in [tree, *(n for n in tree.body if isinstance(n, ast.ClassDef))]:
                    for method in owner.body:
                        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith("test_"):
                            yield getattr(owner, "name", None), method

            methods = list(inventory(new))
            for owner, node in inventory(old):
                matches = [(cls, method) for cls, method in methods if method.name == node.name]
                if (len(matches) != 1 or matches[0][0] != owner or
                        ast.dump(matches[0][1]) != ast.dump(node)):
                    raise EditError("baseline_test_changed", index, node.lineno)


def discover_units(handoff, source, edits):
    """Derive every new unittest method, with no model-supplied manifest or inferred pass."""
    checks = handoff["checks"]
    assigned = {(c["test_file"], c["test_case"]): i for i, c in enumerate(checks)}
    paths = sorted({path for path, _ in assigned})
    units = []
    for path in paths:
        index = handoff["write_paths"].index(path)
        if path not in edits:
            raise EditError("missing_acceptance", index, check_index=next(
                i for (file, _), i in assigned.items() if file == path))
        try:
            old = ast.parse(source[path])
            new = ast.parse(edits[path])
        except (ValueError, SyntaxError, RecursionError):
            raise EditError("invalid_test_syntax", index) from None
        baseline = {n.name for n in ast.walk(old) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name.startswith("test_")}
        methods = [n for n in ast.walk(new) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and n.name.startswith("test_")]
        class_methods = {m for cls in new.body if isinstance(cls, ast.ClassDef)
                         for m in cls.body if isinstance(m, ast.FunctionDef)}
        for (file, name), position in assigned.items():
            if file != path:
                continue
            matches = [n for n in methods if n.name == name]
            if not matches:
                raise EditError("missing_acceptance", index, check_index=position)
            if len(matches) != 1:
                raise EditError("duplicate_acceptance", index, matches[-1].lineno, check_index=position)
        for node in sorted(methods, key=lambda n: n.lineno):
            key = (path, node.name)
            if node.name in baseline:
                continue
            if node not in class_methods or not re.fullmatch(r"test_[A-Za-z0-9_]+", node.name):
                raise EditError("invalid_test_definition", index, node.lineno)
            if key in assigned:
                continue
            if any(item["test_file"] == path and item["test_case"] == node.name for item in units):
                raise EditError("duplicate_definition", index, node.lineno)
            units.append({"test_file": path, "test_case": node.name})
    if not units:
        raise EditError("missing_unit", handoff["write_paths"].index(paths[0]))
    if len(units) > 30:
        raise EditError("too_many", handoff["write_paths"].index(paths[0]))
    Build.validate_units(handoff, units, edits)
    return units


def candidate_contract(handoff):
    """Only anchored edits are model output. The host owns identity and test bookkeeping."""
    checks = handoff["checks"]
    return {
        "edits": "Map each changed write path to 1–30 non-overlapping edits. Each edit has before "
                 "and after strings. before must be an exact, unique fragment of the original file, "
                 "including whitespace. Replace only that fragment with after. To append, use a "
                 "unique final fragment and repeat it in after followed by the new content. "
                 "Everything outside the anchors is retained. Never return a full-file rewrite.",
        "allowed_paths": handoff["write_paths"],
        "required_test_files": sorted({check["test_file"] for check in checks}),
        "acceptance_methods": [{"test_file": c["test_file"], "test_case": c["test_case"]} for c in checks],
        "unit_requirement": "Add a distinct new test_ unittest method in the assigned test file in "
                            "addition to every listed acceptance case. The host discovers all new "
                            "methods automatically. Preserve every existing test.",
        "response": "Return exactly one JSON object with only the edits field. Use escaped JSON "
                    "strings. Do not include a digest, unit manifest, prose or fences.",
        "preflight": "Ensure the JSON parses, anchors match the original source uniquely, and all "
                     "assigned acceptance methods and an additional unit method are present.",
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
        from . import requirements

        requirements.verify_plan(db, scope, job, self.spec, run_id=self.run_id)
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
        self.browser_profile = qa.get("browser")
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
                issue_limit = handoff.get("issue_retries", 0)
                expected = getattr(self, "routing", {}).get("issue_retries", 0) if self.spec.get("source") == "local" else 0
                if issue_limit != expected or (issue_limit and handoff["max_attempts"] !=
                                               (len(handoff["checks"]) + 1) * (issue_limit + 1)):
                    raise PermissionError("Unapproved correction policy")
                if (task in finished | batch or not set(handoff["depends_on"]) <= finished or
                        not write or not write <= read <= self.paths or self.protected & write or
                        write & reads or read & writes or handoff["base_commit"] != self.spec["commit"] or
                        handoff["developer_image"] != self.execution["developer_image"] or
                        (not issue_limit and handoff["max_attempts"] not in (1, 2, 3)) or not handoff["checks"]):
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
        impact.verify_snapshot(self.execution.get("review_graph"), commit, files)
        return files

    def review_packet(self, files, edits):
        grants = self.quality["reviewer"]
        policy.require(grants, "review_read", "tool")
        protected = policy.require(self.quality["tester"], "qa_test", "tool")["test_file"]
        return impact.packet(self.spec, files, edits, grants["paths"], protected)

    def verify_review_impact(self, db, handoff, files, edits, review):
        reviewer.verify_impact_receipt(db, self.run_id, handoff["task"], policy.digest(edits),
                                       review.get("impact"), self.review_packet(files, edits), edits)

    def checkpoint(self, db, handoff, source, state):
        payload = {"input": policy.digest([self.checksum, handoff, source]),
                   "edits": state["edits"], "receipt": state["receipt"]}
        if self.spec.get("execution", {}).get("checklist"):
            from .trace import runtime_pin
            payload["runtime_pin"] = runtime_pin(self.spec)
        db.execute("""INSERT INTO build_checkpoints(run_id,task_id,payload,digest)
                      VALUES (%s,%s,%s,%s) ON CONFLICT (run_id,task_id) DO UPDATE
                      SET payload=excluded.payload,digest=excluded.digest""",
                   (self.run_id, handoff["task"], Jsonb(payload), policy.digest(payload)))

    def check_independent_receipt(self, db, handoff, candidate, receipt, gate):
        suite = tester.acceptance_snapshot(db, self.run_id, handoff, self.browser_profile)
        if (not suite or not isinstance(receipt, dict) or type(receipt.get("step_id")) is not int
                or receipt.get("passed") is not True or receipt.get("failures") != []
                or receipt.get("gate") != gate or receipt.get("candidate") != candidate
                or receipt.get("suite_digest") != suite["digest"]
                or receipt.get("case_ids") != [case["name"] for case in suite["cases"]]):
            raise PermissionError("Missing or mismatched independent acceptance evidence")
        results = tester.acceptance_evidence(db, self.run_id, handoff, suite, candidate, gate,
                                             receipt["step_id"], "passed")
        digest = policy.digest([receipt["step_id"], gate, candidate, suite["digest"], results])
        if receipt.get("results_digest") != digest or policy.digest(receipt.get("results")) != policy.digest(results):
            raise PermissionError("Changed independent acceptance receipt")

    def observe_developer(self, db, handoff, base, edits, receipt, record):
        if not self.spec["execution"].get("native_evidence"):
            return
        def resolve():
            binding = native_evidence.scope(db, self.run_id, base, {**base, **edits}, self.quality["tester"])
            suite = tester.acceptance_snapshot(db, self.run_id, handoff, self.browser_profile)
            return native_evidence.acceptance(db, "developer", binding, handoff, suite,
                                              receipt["candidate"], receipt["step_id"], "passed", "developer")
        native_evidence.diagnostic(record, "native_developer_handoff", resolve)

    def check_browser_receipt(self, db, handoff, files, edits, receipt):
        if self.browser_profile != "job_export":
            return
        candidate = policy.digest(edits)
        match = db.execute("""SELECT details FROM planner_steps
            WHERE run_id=%s AND task_id=%s AND step='browser_gate' AND status='passed'
            AND details->>'candidate'=%s ORDER BY id DESC LIMIT 1""",
            (self.run_id, handoff["task"], candidate)).fetchone()
        browser = receipt.get("browser")
        if (not match or not isinstance(browser, dict) or match["details"].get("browser") != browser
                or browser.get("candidate") != policy.digest({**files, **edits})
                or browser.get("checks") != list(tester.EXPORT_CASES)
                or browser.get("profile") != "job_export" or not isinstance(browser.get("downloads"), list)
                or len(browser["downloads"]) != 3):
            raise PermissionError("Missing or mismatched pre-review browser evidence")

    def checkpoint_payload(self, saved, handoff, source):
        payload = saved["payload"]
        if (policy.digest(payload) != saved["digest"] or
                payload["input"] != policy.digest([self.checksum, handoff, source])):
            raise PermissionError("Task checkpoint changed")
        return payload

    def restore(self, db, trace, handoff, source, files):
        task = handoff["task"]
        saved = db.execute("SELECT payload,digest FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                           (self.run_id, task)).fetchone()
        if not saved:
            return None
        with trace.step("restore", task_id=task) as step:
            payload = self.checkpoint_payload(saved, handoff, source)
            edits, receipt = payload["edits"], payload["receipt"]
            if db.execute("""SELECT 1 FROM planner_steps WHERE run_id=%s AND task_id=%s
                AND step IN ('review','review_static') AND status='blocked' AND details->>'candidate'=%s""",
                (self.run_id, task, receipt["candidate"])).fetchone():
                attempt = db.execute("""SELECT count(*) AS used FROM planner_steps
                                         WHERE run_id=%s AND task_id=%s AND step='implement'""",
                                     (self.run_id, task)).fetchone()["used"]
                if not resume_review(trace, handoff, attempt, source):
                    raise PermissionError("Reviewer rejected this checkpoint")
                step.finish("stopped", "checkpoint_rejected")
                return None
            if (not set(edits) <= set(handoff["write_paths"]) or receipt["passed"] is not True
                    or receipt.get("source_digest") != policy.digest(source)
                    or receipt["candidate"] != policy.digest(edits)
                    or receipt["base"] != handoff["base_commit"] or receipt["task"] != task
                    or receipt["developer_image"] != handoff["developer_image"]
                    or receipt["acceptance_ids"] != [check["id"] for check in handoff["checks"]]):
                raise PermissionError("Invalid task checkpoint")
            preserve_baseline(handoff, source, edits)
            if discover_units(handoff, source, edits) != receipt["unit_tests"]:
                raise PermissionError("Checkpoint unit inventory changed")
            self.check_browser_receipt(db, handoff, files, edits, receipt)
            self.check_independent_receipt(db, handoff, receipt["candidate"],
                                           receipt.get("independent_acceptance"), "developer")
            if "review" in receipt and (receipt["review"]["passed"] is not True or
                                        receipt["review"]["candidate"] != receipt["candidate"]):
                raise PermissionError("Invalid checkpoint review")
            if "review" in receipt:
                self.verify_review_impact(db, handoff, files, edits, receipt["review"])
            self.observe_developer(db, handoff, files, edits, receipt["independent_acceptance"], step.details)
            step.details.update(candidate=receipt["candidate"], reviewed="review" in receipt)
            return {"edits": edits, "receipt": receipt}

    def implement(self, handoff, files):
        task = handoff["task"]
        with connect(os.environ["SAARANG_PLANNER_DB"], autocommit=True, row_factory=dict_row) as db:
            trace = Trace(db, self.run_id)
            trace.memory = Memory(db, self.run_id, "developer", task_id=task)
            source = {path: files[path] for path in handoff["read_paths"]}
            self.check(db)
            nodes = next(item["nodes"] for item in self.spec["tasks"] if item["id"] == task)
            evidence = [node for node in self.spec["evidence"]
                        if node["id"] in nodes and node["source_file"] in source]
            if {node["id"] for node in evidence} != set(nodes):
                raise PermissionError("Incomplete task graph handoff")
            suite = tester.acceptance_snapshot(db, self.run_id, handoff, self.browser_profile)
            if not suite:
                raise PermissionError("Require independently reviewed tests before implementation")
            saved = self.restore(db, trace, handoff, source, files)
            if saved and "review" in saved["receipt"]:
                return saved["edits"], saved["receipt"]
            attempts = db.execute("""SELECT count(*) AS used FROM planner_steps
                WHERE run_id=%s AND task_id=%s AND step='implement'""", (self.run_id, task)).fetchone()["used"]
            prior_sections = None

            def select(state):
                self.check(db)
                attempt = state["attempt"] + 1
                with trace.step("route_model", task_id=task, attempt_number=attempt) as step:
                    check_review_budget(trace, handoff, step)
                    if attempt > handoff["max_attempts"]:
                        raise ValueError("Task exhausted its candidate attempts")
                    route = router.choose(self.routing, self.context, handoff, source, attempt)
                    if self.browser_profile == "job_export" and not export_sections(handoff, source):
                        route["effort"] = "high"
                    if self.model_settings.get("name", route["model"]) != route["model"]:
                        raise PermissionError("Selected model exceeds developer grant")
                    step.details.update(route, handoff_digest=policy.digest(handoff))
                    return {"attempt": attempt, "route": route}

            def propose(state):
                nonlocal prior_sections
                route = state["route"]
                model = tools.Model({"name": route["model"]})
                skill, versions = self.skill, self.skill_versions
                if state["attempt"] > 1:
                    skill, versions = router.instructions(self.grants, self.spec["kind"], self.context, retry=True)
                with trace.step("implement", task_id=task, developer=handoff["developer"],
                                route=route, skills=versions, attempt_number=state["attempt"]) as step:
                    context = {
                        "handoff": handoff, "source": source, "evidence": evidence,
                        "independent_tests": suite,
                        "failed_candidate": state["previous"], "protected_test": self.test,
                        "metrics": self.spec["metrics"],
                        "output_contract": candidate_contract(handoff),
                    }
                    step.details.update(handoff_digest=policy.digest(handoff), graph_nodes=len(nodes),
                                        source_paths=sorted(source), checks=[c["id"] for c in handoff["checks"]])
                    if self.browser_profile == "job_export":
                        context["browser_contract"] = tester.browser_guidance()
                        if prior_sections:
                            context["prior_sections"] = prior_sections
                        context["output_contract"]["preflight"] += (
                            " Check each given/when/expect against actual behavior. Include executable "
                            "tests for all checks. Source-string assertions cannot demonstrate behavior.")

                    def reject(reason, failures):
                        records = [item.model_dump(exclude_none=True) for item in failures]
                        step.details["validation"] = records
                        step.finish("failed", reason)
                        previous = state["previous"] or {}
                        if "correction_file" in previous:
                            return {"retry": True, "previous": {**previous, "validation": records}}
                        return {"retry": True, "previous": {
                            "issue": "Correct the rejected fields and return a complete new candidate. "
                                     "Keep every acceptance test and a distinct new developer unit test.",
                            "validation": records,
                            **({"diagnostic": previous["diagnostic"]} if "diagnostic" in previous else {}),
                        }}

                    try:
                        previous = state["previous"] or {}
                        if "correction_file" in previous:
                            prior = correction_source(trace, handoff, source, previous)
                            context["source"] = prior
                            context["failed_candidate"] = {key: value for key, value in previous.items()
                                                           if key != "correction_file"}
                            context["task_feed"] = trace.memory.task_feed(handoff)
                            context["output_contract"].update(
                                required_test_files=[], unit_requirement="Keep the existing unit tests intact.",
                                preflight="Use the supplied failed candidate as the edit base. Return only changed "
                                          "fragments. Keep all passing methods and helpers intact. Only correct a "
                                          "failed check's own test when its expectation contradicts the contract.")
                            step.details["correction_step"] = previous.get("review_step", previous.get("step_id"))
                            delta = model.structured(Candidate, skill + "\nThis is a targeted correction. "
                                                     "Follow output_contract for retained tests and edit only "
                                                     "the failing behavior in source.", context, effort=route["effort"])
                            if "review_step" in previous:
                                response = review_delta(handoff, source, prior, delta, previous)
                            else:
                                response = correct_candidate(handoff, source, prior, delta, previous["failures"])
                        elif self.browser_profile == "job_export" and export_sections(handoff, source):
                            if self.reuse:
                                response = reuse_export(model, skill, context, route["effort"], trace,
                                                        task, state["attempt"], self.grants, self.quality["tester"],
                                                        lambda: self.check(db), self.reuse, repair=self.repair)
                            else:
                                response, prior_sections = export_candidate(model, skill, context, route["effort"],
                                                                            trace, task, state["attempt"],
                                                                            self.grants, self.quality["tester"],
                                                                            lambda: self.check(db))
                        else:
                            context["task_feed"] = trace.memory.task_feed(handoff)
                            step.details["episode_ids"] = [item["id"] for item in context["task_feed"]["episodes"]]
                            response = model.structured(Candidate, skill, context, effort=route["effort"])
                    except (project.InvalidModelOutput, ValidationError) as error:
                        return reject("invalid_model_response", model_rejections(error))
                    except EditError as error:
                        if (state["previous"] and "review_step" in state["previous"]
                                and error.rejection.code == "unchanged_edit"):
                            step.finish("failed", "repeated_candidate")
                            raise ValueError("repeated_candidate: reviewer correction made no change") from error
                        if error.rejection.code in ("ui_preflight", "method_preflight"):
                            prior_sections = context["prior_sections"]
                            step.details["preflight_failure"] = prior_sections["observation"]
                        return reject("invalid_edit", [error.rejection])
                    except (project.PlanningError, OSError, subprocess.TimeoutExpired) as error:
                        code = "provider_failure"
                        if isinstance(error, subprocess.TimeoutExpired) or str(error) == "Repository operation timed out":
                            code = "provider_timeout"
                        elif isinstance(error, (project.NotLaunched, OSError)):
                            code = "provider_unavailable"
                        step.details["validation"] = [Rejection(category="transport", code=code).model_dump(
                            exclude_none=True)]
                        raise
                    try:
                        edits = apply_edits(handoff, source, response)
                        if previous and "review_step" in previous:
                            bound = checklist.load(db, self.run_id, handoff)
                            # There is no per-AC source dependency closure for shared executable code.
                            # Keep the previous artifact's untouched bytes, but reopen all dependent checks.
                            step.details["checklist_review"] = checklist.review_entry(
                                "code", handoff, bound, previous["candidate"], policy.digest(edits),
                                reopened=[c["id"] for c in handoff["checks"]])
                            step.details["checklist_review"]["source_review_step"] = previous["review_step"]
                        record = edit_record(handoff, source, response, edits)
                        step.details.update(candidate=record["candidate"], source_digest=record["source_digest"],
                                            input_digest=policy.digest([self.checksum, handoff, source]),
                                            edit_record=record)
                        step.details["edit_record_digest"] = policy.digest([self.run_id, task,
                                                                             state["attempt"], record])
                        preserve_baseline(handoff, source, edits)
                        units = discover_units(handoff, source, edits)
                        step.details["unit_count"] = len(units)
                        step.details["changed_paths"] = sorted(edits)
                        step.details["check_map"] = [
                            {"check_id": check["id"], "requirements": check["covers"],
                             "test_file": check["test_file"], "method": check["test_case"],
                             "fixtures": [case["name"] for case in suite["cases"] if case["check_id"] == check["id"]]}
                            for check in handoff["checks"]]
                    except EditError as error:
                        return reject("invalid_edit", [error.rejection])
                    return {"edits": edits, "units": units, "retry": False,
                            "receipt": {"route": route, "skills": versions, "unit_tests": units,
                                        "source_digest": policy.digest(source), "patch_digest": record["patch_digest"]}}

            def verify(state):
                self.check(db)
                scoped = bool((state.get("previous") or {}).get("review_step"))
                sandbox = {**handoff, "read_paths": sorted(set(source) | {self.test}),
                           "task_checks_only": self.browser_profile != "job_export", "unit_tests": state["units"]}
                independent = None
                options = {}
                if self.browser_profile == "graphify_metadata":
                    staged = {**files, **state["edits"]}
                    independent = tester.run_acceptance(db, self.run_id, self.quality["tester"], handoff,
                        staged, policy.digest(state["edits"]), "developer", evidence_base=files)
                    if not independent["passed"]:
                        raise ValueError("Independent Graphify observations did not pass")
                    options["observations"] = tester.graphify_bridge(
                        db, self.run_id, [handoff], [independent], staged, "developer")
                try:
                    receipt = developer.verify_candidate(self.grants, sandbox, {**source, self.test: files[self.test]},
                                                         state["edits"], trace=trace, **options)
                except subprocess.TimeoutExpired:
                    if self.browser_profile != "job_export" or scoped:
                        raise
                    feedback = developer.resume_feedback(trace, task, state["attempt"], handoff)
                    if not feedback:
                        raise
                    return {"retry": True, "previous": feedback}
                if receipt["passed"] is True:
                    if self.browser_profile == "job_export":
                        with trace.step("browser_gate", task_id=task, candidate=receipt["candidate"],
                                        attempt_number=state["attempt"]) as step:
                            try:
                                browser = tester.browser_evidence(self.quality["tester"],
                                                                  {**files, **state["edits"]}, handoff["checks"])
                            except tester.BrowserFailure as error:
                                step.details["failure"] = error.code
                                step.finish("failed", "browser_" + error.code)
                                if scoped:
                                    raise ValueError("Scoped review correction failed browser verification") from error
                                return {"retry": True, "previous": {
                                    "issue": "Independent Chromium verification failed before review. "
                                             "Correct the behavior and exercise the actual downloads.",
                                    "diagnostic": {"browser_gate": error.code, "candidate": receipt["candidate"]}}}
                            if not browser:
                                raise PermissionError("Missing pre-review browser evidence")
                            step.details["browser"] = browser
                            receipt["browser"] = browser
                        self.check_browser_receipt(db, handoff, files, state["edits"], receipt)
                        missing = tester.source_only_checks(handoff["checks"], state["edits"])
                        if missing:
                            with trace.step("test_behavior", task_id=task, candidate=receipt["candidate"],
                                            failed_check_ids=missing) as step:
                                step.finish("failed", "source_only_tests")
                            if scoped:
                                raise ValueError("Scoped review correction failed browser verification")
                            return {"retry": True, "previous": {
                                "issue": "The named tests assert on source text. Exercise the actual behavior.",
                                "diagnostic": {"source_only_checks": missing, "candidate": receipt["candidate"]}}}
                    self.check(db)
                    if independent is None:
                        independent = tester.run_acceptance(db, self.run_id, self.quality["tester"], handoff,
                            {**files, **state["edits"]}, receipt["candidate"], "developer", evidence_base=files)
                    if not independent["passed"]:
                        with trace.step("method_feedback", task_id=task, attempt_number=state["attempt"],
                                        acceptance_step=independent["step_id"]) as step:
                            step.details["diagnostic_file"] = save_diagnostic(
                                trace, task, state["attempt"], state["edits"], independent["failures"])
                            step.finish("failed", "independent_acceptance_failed")
                            limit_issues(trace, handoff, step, sorted({
                                "acceptance:" + item["check_id"] for item in independent["failures"]}))
                        if scoped:
                            raise ValueError("Scoped review correction failed independent acceptance")
                        return {"retry": True, "previous": resume_acceptance(trace, handoff, state["attempt"], suite)}
                    self.check_independent_receipt(db, handoff, receipt["candidate"], independent, "developer")
                    self.observe_developer(db, handoff, files, state["edits"], independent, receipt)
                    receipt["independent_acceptance"] = independent
                    result = {"edits": state["edits"], "receipt": {**state["receipt"], **receipt}, "retry": False}
                    self.checkpoint(db, handoff, source, result)
                    return result
                if receipt.get("status") == "stopped":
                    raise ValueError("Candidate stopped: " + receipt["reason"])
                if scoped:
                    raise ValueError("Scoped review correction failed the protected test suite")
                evidence = developer.retry_diagnostic(trace, task, receipt["candidate"],
                                                      len(handoff["checks"]) + len(state["units"]))
                if self.browser_profile == "job_export" and browser_failure(evidence["diagnostic"]):
                    with trace.step("browser_diagnostic", task_id=task, attempt_number=state["attempt"],
                                    candidate=receipt["candidate"]) as step:
                        step.details["diagnostic_file"] = save_diagnostic(
                            trace, task, state["attempt"], state["edits"], evidence["diagnostic"])
                if handoff.get("issue_retries") and prior_sections:
                    if any(f.get("index") is not None for f in evidence["diagnostic"]["failures"]):
                        keys = [c["id"] for c in handoff["checks"]] + ["unit"]
                        with trace.step("method_feedback", task_id=task, attempt_number=state["attempt"]) as step:
                            step.finish("failed", "sandbox_feedback")
                            repair_keys = method_feedback(trace, handoff, step, evidence["diagnostic"], keys)
                            prior_sections.update(observation=evidence["diagnostic"], repair_keys=repair_keys)
                failed = {f["index"] for f in evidence["diagnostic"]["failures"] if "index" in f}
                if any(i in failed and check["test_case"] in tester.EXPORT_CASES.values()
                       for i, check in enumerate(handoff["checks"])):
                    # A diagnostic is never acceptance evidence. QA runs again after review.
                    with trace.step("browser_probe", task_id=task, candidate=receipt["candidate"],
                                    attempt_number=state["attempt"]) as step:
                        try:
                            probe = tester.browser_evidence(self.quality["tester"], {**files, **state["edits"]},
                                                            handoff["checks"])
                            code = "passed" if probe else "unavailable"
                        except tester.BrowserFailure as error:
                            code = error.code
                        except ValueError:
                            code = "unavailable"
                        step.details["behavior"] = code
                        if code != "passed":
                            step.finish("failed", "browser_" + code)
                        evidence["browser_probe"] = code
                return {"retry": True, "previous": {"diagnostic": evidence,
                        "issue": "The assigned tests failed. Test indices are zero-based, in handoff checks "
                                 "order followed by developer unit tests. An assertion_index is zero-based "
                                 "within the named method. Use the recorded evidence only. Preserve the original "
                                 "expectations and add a distinct developer unit test."}}

            def review(state):
                self.check(db)
                if trace.memory.reference_only:
                    saved = db.execute("SELECT payload,digest FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                                       (self.run_id, task)).fetchone()
                    if not saved:
                        raise PermissionError("Missing tested candidate checkpoint")
                    payload = self.checkpoint_payload(saved, handoff, source)
                    material = {key: payload[key] for key in ("edits", "receipt")}
                    if policy.digest(material) != policy.digest({key: state[key] for key in material}):
                        raise PermissionError("Tested candidate handoff changed")
                    state = {**state, **material}
                self.check_browser_receipt(db, handoff, files, state["edits"], state["receipt"])
                self.check_independent_receipt(db, handoff, state["receipt"]["candidate"],
                                               state["receipt"].get("independent_acceptance"), "developer")
                verdict = reviewer.review(db, self.run_id, self.quality["reviewer"],
                                          *self.instructions["reviewer"], handoff, source,
                                          state["edits"], state["receipt"],
                                          impact_review=self.review_packet(files, state["edits"]),
                                          preserve_rejection=lambda step, findings: preserve_review_rejection(
                                              trace, step, handoff, source, state, findings))
                if not verdict["passed"]:
                    # A tested candidate is provisional. A rejected one must never be restored.
                    db.execute("DELETE FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                               (self.run_id, task))
                    if state.get("attempt", attempts) >= handoff["max_attempts"]:
                        raise ValueError("Reviewer requested changes. Task exhausted its candidate attempts.")
                    previous = resume_review(trace, handoff, state.get("attempt", attempts), source)
                    if not previous:
                        raise ValueError("No authenticated line-scoped review correction")
                    return {"retry": True, "attempt": state.get("attempt", attempts), "previous": previous}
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
            previous = None
            if attempts and not saved:
                previous = resume_review(trace, handoff, attempts, source)
                if previous is None:
                    latest = db.execute("""SELECT details FROM planner_steps WHERE run_id=%s AND task_id=%s
                                           AND step='implement' AND status='passed' ORDER BY id DESC LIMIT 1""",
                                        (self.run_id, task)).fetchone()
                    if latest and latest["details"].get("checklist_review", {}).get("source_review_step"):
                        raise ValueError("Scoped review correction has no verified restart checkpoint")
                    previous = (resume_acceptance(trace, handoff, attempts, suite)
                                or developer.resume_feedback(trace, task, attempts, handoff))
            result = graph.compile().invoke({**saved, "attempt": attempts, "retry": False} if saved else
                                            {"attempt": attempts, "previous": previous},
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
        for task in wave["handoffs"]:
            self.check(self.db)
            tester.design_acceptance(self.db, self.run_id, task, self.checksum, state["files"],
                                     self.quality, self.instructions, lambda: self.check(self.db))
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
            self.verify_tasks(number, state["files"], state["edits"], state["receipts"])
            files = {**state["files"], **state["edits"]}
            impact_regression = self.run_impact_regression(files)
            receipt = tester.verify(self.db, self.run_id, self.quality["tester"], *self.instructions["tester"],
                                    handoffs, files, units, self.metrics, number == len(self.waves),
                                    evidence_base=getattr(self, "base", None))
            if receipt["passed"] is not True:
                raise ValueError("Combined wave blocked. Inspect the tester trace.")
            receipt["impact_regression"] = impact_regression
            if self.spec["execution"].get("native_evidence"):
                binding = native_evidence.diagnostic(step.details, "native_impact", lambda:
                    native_evidence.scope(self.db, self.run_id, self.base, files, self.quality["tester"]))
                if binding:
                    native_evidence.stamp(step, "impact", binding, impact_regression)
                    receipt["native_impact_step"] = step.step_id

            receipts = [*state["receipts"], receipt]
            step.details.update(checks=receipt["checks"], candidate=policy.digest(files),
                                receipts_digest=policy.digest(receipts), impact_regression={
                                    "tests": len(impact_regression["checks"]),
                                    "contracts": len(impact_regression["candidate_contracts"]),
                                })
            self.snapshot()
            self.verify_wave(number, files, receipt)
            self.db.execute("""INSERT INTO build_waves(run_id,wave,edits,digest,receipts)
                               VALUES (%s,%s,%s,%s,%s)""",
                            (self.run_id, number, Jsonb(state["edits"]), policy.digest(state["edits"]),
                             Jsonb(receipts)))
        return {"wave": number, "files": {**state["files"], **state["edits"]}}

    def verify_tasks(self, number, files, edits, receipts):
        tasks = self.waves[number - 1]["handoffs"]
        if len(tasks) != len(receipts):
            raise PermissionError("Incomplete task evidence")
        for task, receipt in zip(tasks, receipts):
            scoped = {path: edits[path] for path in task["write_paths"] if path in edits}
            candidate = policy.digest(scoped)
            review = receipt.get("review", {})
            if (receipt.get("task") != task["task"] or receipt.get("base") != self.spec["commit"]
                    or receipt.get("passed") is not True or receipt.get("candidate") != candidate
                    or review.get("passed") is not True or review.get("candidate") != candidate
                    or review.get("findings") != [] or receipt.get("unit_count") != len(receipt["unit_tests"])
                    or receipt.get("acceptance_ids") != [check["id"] for check in task["checks"]]):
                raise PermissionError("Incomplete task verification or review")
            self.verify_review_impact(self.db, task, files, scoped, review)
            self.check_independent_receipt(self.db, task, candidate, receipt.get("independent_acceptance"), "developer")
            self.check_browser_receipt(self.db, task, files, scoped, receipt)
            stages = self.db.execute("""SELECT step FROM planner_steps WHERE run_id=%s AND task_id=%s
                AND details->>'candidate'=%s AND step IN ('sandbox','review_static','review')
                AND status='passed'""", (self.run_id, task["task"], candidate))
            if {item["step"] for item in stages} != {"sandbox", "review_static", "review"}:
                raise PermissionError("Missing task verification or review step")

    def run_impact_regression(self, files):
        grants = self.quality["tester"]
        policy.require(grants, "qa_read", "tool")
        profile = policy.require(grants, "qa_test", "tool")
        test = profile["test_file"]
        checks = impact.regression_checks(self.spec, self.base, test, candidate=files)
        paths = {entry["test_file"] for entry in checks}
        if not set(files) <= set(grants["paths"]):
            raise PermissionError("Impact regression exceeds the existing QA scope")
        proof = {"checks": checks, "output_digest": None, "candidate": policy.digest(files),
                 "baseline_contracts": impact.contract_probes(self.spec, self.base, grants, profile,
                                                              review_snapshot=files),
                 "candidate_contracts": impact.contract_probes(self.spec, self.base, grants, profile, candidate=files)}
        if self.spec["execution"].get("native_evidence"):
            native_evidence.diagnostic(proof, "native_baseline_handoff", lambda:
                                       native_evidence.regression_inventory(self.base, files, checks))
        if checks:
            # Use the original test bodies, not candidate-authored substitutes.
            regression = developer.run_suite(
                grants, {"task": "impact", "developer": "tester", "base_commit": self.spec["commit"],
                         "checks": checks, "task_checks_only": True},
                {**files, **{path: self.base[path] for path in paths}}, {}, test,
                ("qa_read", "qa_test"), incremental=True)
            if regression["passed"] is not True:
                raise ValueError("Impacted baseline regression failed on the integrated candidate")
            proof["output_digest"] = regression["output_digest"]
        return proof

    def verify_wave(self, number, files, receipt):
        checks = [c for wave in self.waves[:number] for task in wave["handoffs"] for c in task["checks"]]
        candidate = policy.digest(files)
        if receipt.get("candidate") != candidate:
            raise PermissionError("Verification receipt is stale for this snapshot")
        if (receipt.get("passed") is not True or receipt.get("security", {}).get("passed") is not True
                or receipt.get("base") != self.spec["commit"] or receipt.get("developer_image") != self.execution["developer_image"]
                or receipt.get("acceptance_ids") != [c["id"] for c in checks]):
            raise PermissionError("Missing or mismatched verification receipt")
        tasks = [task for wave in self.waves[:number] for task in wave["handoffs"]]
        independent = receipt.get("independent_acceptance")
        if not isinstance(independent, list) or len(independent) != len(tasks):
            raise PermissionError("Missing independent QA acceptance evidence")
        for task, evidence in zip(tasks, independent):
            self.check_independent_receipt(self.db, task, candidate, evidence, "qa")
        profile = policy.require(self.quality["tester"], "qa_test", "tool")
        if receipt.get("test") != profile["test_file"]:
            raise PermissionError("Missing protected regression evidence")
        expected = impact.regression_checks(self.spec, self.base, profile["test_file"], candidate=files)
        proof = receipt.get("impact_regression", {})
        paths, _ = impact.selection(self.spec, files)
        contracts = impact.contract_inventory({path: self.base[path] for path in paths})
        expected_cases = [(item["path"], case["fixture"]["name"], case["witness"])
                          for item in contracts for case in item["cases"]]
        def observed_cases(key):
            return [(item["path"], item["case"], item["witness"])
                    for item in proof.get(key, ())
                    if re.fullmatch(r"[a-f0-9]{64}", item.get("observation_digest", ""))]
        if (proof.get("candidate") != candidate or proof.get("checks") != expected
                or bool(proof.get("output_digest")) != bool(expected)
                or observed_cases("baseline_contracts") != expected_cases
                or observed_cases("candidate_contracts") != expected_cases):
            raise PermissionError("Missing or stale impacted regression evidence")
        if number == len(self.waves):
            scenarios = receipt.get("independent_cases", {})
            metrics = receipt.get("metrics", [])
            if (set(scenarios) != {task["task"] for task in tasks} or not all(scenarios.values())
                    or not receipt.get("scenario_digest") or len(metrics) != len(self.metrics)
                    or any(metric.get("passed") is not True for metric in metrics)):
                raise PermissionError("Missing final scenario or metric evidence")
        if number == len(self.waves) and (profile.get("browser") == "job_export" or
                any(c["test_case"] in tester.EXPORT_CASES.values() for c in checks)):
            match = self.db.execute("""SELECT details FROM planner_steps
                WHERE run_id=%s AND step='test_browser' AND status='passed'
                AND details->>'candidate'=%s ORDER BY id DESC LIMIT 1""",
                (self.run_id, candidate)).fetchone()
            browser = receipt.get("browser")
            expected = {k: v for k, v in match["details"].items() if k != "tasks"} if match else None
            if (not isinstance(browser, dict) or browser != expected or
                    set(browser) != {"profile", "checks", "candidate", "assets", "downloads", "harness"} or
                    browser["profile"] != "job_export" or browser["checks"] != list(tester.EXPORT_CASES) or
                    not isinstance(browser["downloads"], list) or len(browser["downloads"]) != 3):
                raise PermissionError("Missing or mismatched browser evidence")

    def observe_saved_wave(self, number, files, receipt):
        binding = native_evidence.scope(self.db, self.run_id, self.base, files, self.quality["tester"])
        native_evidence.aggregate(self.db, "impact", binding, receipt["native_impact_step"],
                                  receipt["impact_regression"], "wave_qa")
        tasks = [task for wave in self.waves[:number] for task in wave["handoffs"]]
        for task, executed in zip(tasks, receipt["independent_acceptance"], strict=True):
            suite = tester.acceptance_snapshot(self.db, self.run_id, task, self.browser_profile)
            native_evidence.acceptance(self.db, "wave_qa", binding, task, suite, receipt["candidate"],
                                       executed["step_id"], "passed", "wave_qa")
        if number == len(self.waves):
            step_id, output = receipt["native_scenario"]
            native_evidence.aggregate(self.db, "scenario_execution", binding, step_id,
                                      [receipt["scenario_digest"], receipt["independent_cases"], output],
                                      "scenario_execution")

    def run(self, *, reuse=None, repair=False):
        if not self.db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS locked",
                               (self.run_id,)).fetchone()["locked"]:
            raise ValueError("A planner or builder already owns this run")
        self.trace.recover()
        with self.trace.step("build", spec_hash=self.checksum) as step:
            base = self.snapshot()
            self.base = base
            self.reuse = None
            self.repair = repair
            if repair and not reuse:
                raise PermissionError("Require an exact rejected candidate for repair")
            if reuse:
                if (self.spec["source"] != "local" or self.browser_profile != "job_export" or
                        len(self.waves) != 1 or len(self.waves[0]["handoffs"]) != 1):
                    raise PermissionError("Reuse requires one approved local export task")
                handoff = self.waves[0]["handoffs"][0]
                self.reuse = load_export_candidate(handoff, base, *reuse)
                step.details["reused_candidate"] = policy.digest(self.reuse)
                step.details["repair"] = repair
            prior = self.db.execute("""
                SELECT details->>'reused_candidate' AS candidate, details->'repair' AS repair FROM planner_steps
                WHERE run_id=%s AND step='build' AND status<>'running' ORDER BY id
            """, (self.run_id,)).fetchall()
            if any(row["candidate"] != step.details.get("reused_candidate") or
                   bool(row["repair"]) != repair for row in prior):
                raise PermissionError("The candidate input changed. Start a fresh plan.")
            files = dict(base)
            saved = self.db.execute("SELECT * FROM build_waves WHERE run_id=%s ORDER BY wave",
                                    (self.run_id,)).fetchall()
            for number, row in enumerate(saved, 1):
                if row["wave"] != number or number > len(self.waves) or policy.digest(row["edits"]) != row["digest"]:
                    raise ValueError("Invalid saved wave")
                self.verify_tasks(number, files, row["edits"], row["receipts"][:-1])
                files.update(row["edits"])
                self.verify_wave(number, files, row["receipts"][-1])
                if self.spec["execution"].get("native_evidence"):
                    saved_qa = row["receipts"][-1]
                    native_evidence.diagnostic(step.details.setdefault("native_reload", {}), str(number),
                                               lambda: self.observe_saved_wave(number, files, saved_qa))

                if not self.db.execute("""SELECT 1 FROM planner_steps WHERE run_id=%s AND step='integrate'
                        AND status='passed' AND details->>'wave'=%s AND details->>'receipts_digest'=%s""",
                        (self.run_id, str(number), policy.digest(row["receipts"]))).fetchone():
                    raise PermissionError("Saved integration evidence changed")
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
            candidate = policy.digest(edits)
            result = {"status": "verified", "run_id": self.run_id, "spec_hash": self.checksum,
                      "base": self.spec["commit"], "waves": len(self.waves), "edits": edits,
                      "reviews": reviews, "verification": verified, "metrics": verified[-1].get("metrics", []),
                      "candidate": candidate}
            if self.spec.get("required_host_acceptance"):
                from . import host_walkthrough

                self.check(self.db)
                checks = host_walkthrough.observe(self.db, self.run_id, self.spec, candidate, files)
                self.check(self.db)
                result["host_acceptance"] = checks
                step.details["checklist_review"] = {"version": 1, "lane": "host_acceptance",
                    "plan": self.checksum, "items": [{"check": item["check"], "candidate": candidate,
                        "owner": "Human Review", "status": item["status"],
                        "reason": item.get("reason", "independent_host_observation"),
                        "evidence": item.get("step")} for item in checks]}
                if any(check["status"] != "PASS" for check in checks):
                    result["status"] = "human_review"
                    failed = any(check["status"] == "FAIL" for check in checks)
                    step.finish("failed" if failed else "waiting",
                                "independent_host_acceptance_failed" if failed else "independent_host_acceptance_required")
            return result
