"""Export-profile UI/test composition, repair and preflight orchestration."""
from collections import Counter
from difflib import SequenceMatcher
import ast
import json
import re
import tempfile
import textwrap
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictStr, WithJsonSchema

from . import developer, policy, reviewer, tester, versions


def _edit_engine():
    from . import build
    return build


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
        raise _edit_engine().EditError("missing_acceptance", handoff["write_paths"].index("tests/test_portable.py"))
    methods = []
    for index, (key, name) in enumerate(names.items()):
        body = bodies[key].strip("\n")
        method = f"    def {name}(self):\n" + textwrap.indent(textwrap.dedent(body), "        ")
        try:
            tree = ast.parse("class Export(unittest.TestCase):\n" + method)
            compile(tree, "<export test>", "exec")
        except SyntaxError as error:
            failure = _edit_engine().syntax_error(error, handoff["write_paths"].index("tests/test_portable.py"))
            failure.rejection.check_index = index
            raise failure from None
        if (len(tree.body) != 1 or not isinstance(tree.body[0], ast.ClassDef) or len(tree.body[0].body) != 1 or
                not isinstance(tree.body[0].body[0], ast.FunctionDef) or
                not reviewer.has_assertion(tree.body[0].body[0])):
            raise _edit_engine().EditError("invalid_test_definition", handoff["write_paths"].index("tests/test_portable.py"),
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
    _edit_engine().preserve_baseline(handoff, source, edits)
    units = _edit_engine().discover_units(handoff, source, edits)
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
    if _edit_engine().apply_edits(handoff, source, proposal) != edits:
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
    return {**saved, **_edit_engine().apply_edits(handoff, saved, Candidate(edits={path: changes}))}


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
    updated = _edit_engine().apply_edits(handoff, saved, Candidate(edits={ui: changes}))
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
    edits = _edit_engine().apply_edits(handoff, source, proposal)
    units = _edit_engine().discover_units(handoff, source, edits)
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
                updated = _edit_engine().apply_edits(handoff, source, Candidate(edits={ui: changes}))
                _edit_engine().preserve_baseline(handoff, source, updated)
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
            except _edit_engine().EditError as error:
                failure = error.rejection.model_dump(exclude_none=True)
            step.details["failure"] = failure
            step.finish("failed", "ui_preflight")
            limit_issues(trace, handoff, step, ["ui:" + failure.get("stage", failure.get("code", "edit"))])
            ui_data.update(previous_ui=product.model_dump(), observation=failure)
            context["prior_sections"] = {"ui": product.model_dump(), "observation": failure}
    else:
        raise _edit_engine().EditError("ui_preflight", handoff["write_paths"].index(ui))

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
                edits = _edit_engine().apply_edits(handoff, source, proposal)
                _edit_engine().preserve_baseline(handoff, source, edits)
                units = _edit_engine().discover_units(handoff, source, edits)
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
            except _edit_engine().EditError as error:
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
    raise _edit_engine().EditError("method_preflight", handoff["write_paths"].index(test), check_index=index)
