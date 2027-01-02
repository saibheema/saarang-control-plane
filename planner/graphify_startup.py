"""Startup witness from the real installed reader on the authorized disposable fixture."""

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
from uuid import uuid4

from . import developer, graphify_view, images, policy, startup_evidence

ROOT = Path(__file__).resolve().parents[1]
PROBE = "planner/fixtures/graphify_qa/startup.py"
POSTGRES = "sha256:e013e867e712fec275706a6c51c966f0bb0c93cfa8f51000f85a15f9865a28cb"
REVIEW_IDENTITY_FIELDS = ("ticket", "revision", "run", "scope", "repository", "commit", "graph_digest")
CONTROL = {"profile":graphify_view.PROFILE, "driver":"local_application_startup",
           "expected":dict.fromkeys(("available","missing","wrong_revision","unapproved","denied","session_usable",
            "genuine_planner_timeline_visible","current_identity_scoped","browser_used_timeline_identity",
            "installed_reader_exact_projection","inspector_visible","wrong_revision_exact_unavailable",
            "foreign_job_run_unavailable","unapproved_run_unavailable","wrong_token_rejected",
            "no_external_or_write_browser_requests","graph_reader_still_cannot_select_planner_steps",
            "owner_substitution_denied","protected_store_regression","superseded_same_revision_run_unavailable",
            "noncurrent_otherwise_authorized_run_unavailable","installed_reader_spatial_camera",
            "installed_reader_spatial_inspector_and_edges","installed_reader_spatial_list_fallback"), True)}
FOCUSED = {"profile":graphify_view.PROFILE, "driver":"local_graphify_reader_review",
           "expected":dict.fromkeys(("attested_projection","unsupported_optional_fields_omitted",
               "foreign_symbol_attestation_omitted","tampered_digest_rejected","wrong_artifact_identity_rejected",
               "intake_matches_two_store_jobs","same_title_jobs_isolated","current_revision_available",
               "superseded_revision_unavailable"), True)}

# Host-installed runtime only. These files are not projected into role grants.
APP_MODULES = ("__init__", "__main__", "adlc_policy", "audit", "auth", "cloud", "configurables", "dashboard", "fixture", "governance", "inbox",
               "intake_review", "kube", "linear", "project", "providers", "publish", "runtime", "store_cloud",
               "store_common", "store_linear", "store_publish", "story_release", "telemetry", "workspace", "workspaces")
EXTRA_HOST = ("checklist", "evidence", "export_build", "export_tester", "fixture_continuation", "graphify_catalog",
              "graphify_fixture_artifacts", "graphify_observer", "graphify_startup", "graphify_view", "impact",
              "metrics", "migrations", "native_evidence", "startup_evidence", "timeline", "continuity", "assertions",
              "requirements")


def support_files():
    from . import graphify_observer, skills
    paths = {p for p in policy.script_files().values() if p.parent.name == "planner"}
    paths.update(ROOT/"planner"/f"{name}.py" for name in EXTRA_HOST)
    paths.update(ROOT/"planner"/skills.path_for(name) for name in skills.CORE | skills.CATALOG)
    paths.update(ROOT/"planner"/name for name in ("__init__.py","__main__.py","schema.sql"))
    paths.update(graphify_observer.ROOT/name for name in graphify_observer.RUNNERS)
    paths.update({ROOT/PROBE, graphify_observer.graphify_fixture_artifacts.DECLARATIONS,
                  graphify_observer.ROOT/"combined-browser.cjs", graphify_observer.ASSERTIONS})
    return {path.relative_to(ROOT).as_posix():path.read_text(encoding="utf-8") for path in paths}


@contextmanager
def database():
    """Reuse the pinned loopback-only synthetic startup fixture."""
    name="saarang-startup-"+uuid4().hex
    secret=uuid4().hex
    try:
        subprocess.run(["docker","run","-d","--rm","--pull=never","--network=none","--name",name,
                        "--pids-limit=48","--memory=192m",
                        "--tmpfs=/var/lib/postgresql/data:rw,nosuid,nodev,size=96m",
                        "-e","POSTGRES_PASSWORD="+secret,POSTGRES,"postgres","-h","127.0.0.1"],
                       check=True,capture_output=True,timeout=15)
        yield name,secret
    finally:
        subprocess.run(["docker","rm","-f",name],capture_output=True,timeout=10)


def observe(grants, files, spec, identity, *, focused=False):
    """Do not use a historical reader or substitute a less restricted principal."""
    policy.require(grants,"qa_read","tool")
    binding=graphify_view.profile_binding(spec["source"],"repo",spec["request"]["repository"],grants)
    app=graphify_view.ASSETS | {"saarang/store.py"}
    if binding!=spec["execution"].get("graphify_reader") or not app <= set(grants["paths"]) & files.keys():
        raise PermissionError("Missing installed Graphify runtime or exact authorized application assets")
    protected = "tests/test_store.py"
    required = [f"saarang/{name}.py" for name in (*APP_MODULES, "store")] + [protected]
    commit, runtime=images.local_snapshot(spec["request"]["repository"],required,spec["commit"],300000,lambda: True)
    if commit!=spec["commit"] or set(runtime)!=set(required):
        raise PermissionError("Missing trusted startup runtime files at the pinned base")
    control = FOCUSED if focused else CONTROL
    if not focused:
        # Keep the protected suite in its own host lane. It runs the
        # staged application against the exact committed assertion bytes.
        gate = {"task": "graphify-protected", "developer": "tester", "base_commit": commit}
        checked = developer.run_suite(grants, gate, {**runtime, **{path: files[path] for path in app}},
                                      {}, protected, ("qa_read", "qa_test"))
        if checked["passed"] is not True:
            raise ValueError("Protected Store regression failed before Graphify verification")
    pin={"commit":spec["commit"],"image":binding["image"]["image"]}
    with database() as (container,secret):
        result=developer.sandbox(pin["image"],{
            "files":{**runtime,**support_files()},
            "application":{path:files[path] for path in app},
            "pin":pin,"paths":grants["paths"],"password":secret,"focused_review":focused},
            developer.WORKSPACE+f"\nimport runpy\nrunpy.run_path({PROBE!r})['main'](data)\n",
            isolated_fixture=container)
    if result.returncode or len(result.stdout)>4096:
        raise ValueError("Graphify installed-reader startup did not complete")
    actual=json.loads(result.stdout)
    if not focused and isinstance(actual, dict):
        actual["protected_store_regression"] = True
    if not isinstance(actual,dict) or actual.keys()!=control["expected"].keys():
        raise ValueError("Unexpected startup control output")
    return startup_evidence.receipt(control,identity,actual)
