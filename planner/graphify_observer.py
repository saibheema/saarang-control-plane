"""Bounded host Graphify observations against staged assets.

The model selects neither destinations nor executable code. Existing pipeline
gates still authenticate the independent acceptance receipts.
"""

import json
from pathlib import Path

from . import developer, graphify_catalog as catalog, graphify_fixture_artifacts, graphify_view, policy

ROOT = Path(__file__).with_name("fixtures") / "graphify_qa"
RUNNERS = ("candidate_runner.py", "candidate_server.py", "candidate_backing.py",
           "candidate_browser.cjs", "refresh-browser.cjs", "spatial-browser.cjs")
TASK_TEST = "tests/test_graphify.py"
ASSERTIONS = ROOT / "assertion_cases.json"

SESSION_SCENARIOS = {"unauthorized_metadata", "run_mismatch", "revision_mismatch", "story_mismatch",
                     "scope_mismatch", "repository_mismatch", "commit_mismatch", "digest_mismatch", "unsafe_metadata"}


def harness():
    return {name: (ROOT/name).read_text(encoding="utf-8") for name in RUNNERS}


def pin():
    files = harness()
    for path in (Path(__file__), Path(catalog.__file__), Path(graphify_fixture_artifacts.__file__),
                 graphify_fixture_artifacts.DECLARATIONS, Path(graphify_view.__file__), Path(__file__).with_name("graphify_startup.py"),
                 Path(__file__).with_name("startup_evidence.py"), Path(__file__).with_name("timeline.py"),
                 Path(__file__).with_name("trace.py"), ROOT/"startup.py", ROOT/"combined-browser.cjs", ASSERTIONS):
        files[path.name] = path.read_text(encoding="utf-8")
    return policy.digest(files)


def assertion_aliases():
    """The retained test bodies name fixed observers, not new plan labels."""
    by_id = json.loads(ASSERTIONS.read_text(encoding="utf-8"))
    if len(by_id) != len(catalog.STAGED_CHECKS) or set(by_id.values()) != set(catalog.STAGED_CHECKS):
        raise PermissionError("Invalid scoped Graphify assertion inventory")
    return {name: alias for alias, name in by_id.items()}



def expected(case):
    values = {**catalog.expected(case),"forbidden_io":0,"backing_matches":True}
    if (case.mode, case.scenario) == ("http", "read_only"):
        values["malformed_queries"] = {
            name: {"status":200,"unavailable_only":True,"backing_reads":0}
            for name in ("extra_credential","duplicate_identity","missing_identity")}
    if case.mode == "http" and case.scenario in SESSION_SCENARIOS:
        values["session_usable"] = True
    if (case.mode,case.scenario) == ("http","revision_mismatch"):
        values["requested_revision"] = dict.fromkeys((
            "current_available","stale_unavailable","stale_reader_not_called","changed_intake_unavailable",
            "fresh_intake_observed","repeatable_read_before_lookup","reader_error_unavailable",
            "session_usable","backing_matches"), True)
    return values


def contract(check):
    if check["test_file"] != TASK_TEST:
        raise PermissionError("Graphify's independent observers require their scoped test module")
    case = catalog.case_for_named_check(check["test_case"])
    return {"check_id":check["id"],"driver":"graphify_"+case.mode,"inputs":{"scenario":case.scenario},
            "expected":expected(case),"exact":True}


def validate(check, case, browser):
    want = contract(check)
    if (browser != graphify_view.PROFILE or any(getattr(case,key)!=value for key,value in want.items())
            or case.absent or case.absent_or_null or case.forbidden_text):
        raise ValueError("Require the exact authorized Graphify observation contract")
    return catalog.case_for_named_check(check["test_case"])


def observe(grants, handoff, files, check, case, binding):
    policy.require(grants,"qa_read","tool")
    selected=validate(check,case,graphify_view.PROFILE)
    if (pin()!=binding["observer"] or not graphify_view.ASSETS <=
            (set(handoff["read_paths"]) & set(grants["paths"]) & files.keys())):
        raise PermissionError("Observer or authorized Graphify assets differ from the plan")
    want=expected(selected)
    current = (graphify_fixture_artifacts.projections("read_only")[f"41/2/{'d'*64}"]
               if selected.scenario=="revision_mismatch" else None)
    result=developer.sandbox(binding["image"]["image"],{
        "files":{**{name:files[name] for name in graphify_view.ASSETS},**harness(),
                 "graphify_view.py":Path(graphify_view.__file__).read_text(encoding="utf-8"),
                 "timeline.py":Path(__file__).with_name("timeline.py").read_text(encoding="utf-8")},
        "case":selected.model_dump(),"check_session":"session_usable" in want,
        "current_revision_projection":current,
        "projections":graphify_fixture_artifacts.projections(selected.scenario)},
        developer.WORKSPACE+"""
import candidate_runner
candidate_runner.run(data["case"], data["projections"], check_session=data["check_session"],
                     current_revision_projection=data["current_revision_projection"])
""")
    if result.returncode or len(result.stdout)>4096:
        raise ValueError(f"Graphify observer did not complete: {selected.scenario}")
    actual=json.loads(result.stdout)
    if not isinstance(actual,dict) or actual.keys()!=want.keys():
        raise ValueError("Unexpected observer result shape")
    return actual
