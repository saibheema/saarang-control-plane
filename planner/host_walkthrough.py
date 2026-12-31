"""Finite local host observations. No receipt import or user-supplied executor."""
import hashlib
import json
import re
import subprocess
from pathlib import Path
from psycopg.types.json import Jsonb

from . import dashboard_walkthrough, developer, graphify_observer, graphify_startup, graphify_view, images, policy, trace

VERSION = 1
GRAPHIFY_ID = "installed-graphify-reader-v1"
GRAPHIFY_PROCEDURE = (
    "Independently exercise the installed Graphify reader and current Timeline in the isolated local browser, "
    "including revision and authorization denial, inspector, spatial camera, and protected Store."
)
STEP = "test_host_walkthrough"
DASHBOARD_ID = "dashboard-walkthrough-v1"
DASHBOARD_CONTRACT = "d05aabd779e41e5b37d4ea1da7dfd1ddb3a598dccbef51c54c2de53b6d36de25"


def graphify_original(check, covers):
    return {"id": check, "covers": covers, "test_file": "tests/test_graphify.py",
            "test_case": "test_dependency_graph_read_only_boundary",
            "given": "An approved Graphify plan with its exact installed read-only profile and staged application.",
            "when": "Run the installed Graphify startup verifier against the staged application and disposable browser.",
            "expect": GRAPHIFY_PROCEDURE}


def contract(requirement):
    """Pin only known obligation descriptions; a declared contract need not have a runner."""
    walk = requirement.get("reviewed_walkthrough")
    if (walk and policy.digest(walk) == DASHBOARD_CONTRACT and requirement["id"] == walk["id"]
            and requirement["procedure"] == walk["procedure"] and requirement["covers"] == walk["covers"]):
        return {"version": VERSION, "driver": DASHBOARD_ID, "requirement": policy.digest(requirement),
                "contract": DASHBOARD_CONTRACT, "harness": policy.digest(dashboard_support()),
                "interface": dashboard_walkthrough.INTERFACE}
    checks = requirement.get("from_checks", [])
    if (set(requirement) != {"id", "procedure", "covers", "from_checks", "original_checks"}
            or requirement["id"] != GRAPHIFY_ID or requirement["procedure"] != [GRAPHIFY_PROCEDURE]
            or len(checks) != 1 or not requirement["covers"]
            or requirement["original_checks"] != [graphify_original(checks[0], requirement["covers"])]):
        return None
    files = (Path(__file__), Path(graphify_startup.__file__),
             Path(graphify_startup.startup_evidence.__file__))
    harness = policy.digest([*[hashlib.sha256(p.read_bytes()).hexdigest() for p in files],
                             graphify_observer.pin(),
                             graphify_startup.support_files()])
    return {"version": VERSION, "driver": GRAPHIFY_ID, "requirement": policy.digest(requirement),
            "contract": policy.digest(graphify_startup.CONTROL), "harness": harness}


def pins(requirements):
    return {item["id"]: selected for item in requirements if (selected := contract(item))}


def dashboard_support():
    """Fixed host files. A candidate never chooses what Python executes with the fixture writer."""
    root = Path(__file__).resolve().parents[1]
    files = graphify_startup.support_files()
    for path in (
        "planner/dashboard_walkthrough.py", "planner/draft_repair.py", "planner/host_walkthrough.py",
        "planner/local_operator.py", "planner/github_fixture.py", "planner/workflow_fixture.py",
        "planner/test_local_operator.py", "planner/fixtures/host_walkthrough/dashboard_fixture.py",
        "planner/fixtures/host_walkthrough/dashboard-contract.json",
        "planner/fixtures/host_walkthrough/operator-browser.cjs",
    ):
        files[path] = (root/path).read_text(encoding="utf-8")
    return files


def available(grants, spec, selected, requirement):
    if not selected or selected != contract(requirement) or spec.get("source") != "local":
        return False
    try:
        policy.require(grants, "qa_read", "tool")
        if selected["driver"] == DASHBOARD_ID:
            settings = policy.require(grants, "qa_test", "tool")
            assets = graphify_view.ASSETS | {"saarang/store.py"}
            image = grants["images"]["developer"]
            return (settings == {"test_file": "tests/test_store.py"} and assets <= set(grants["paths"])
                    and bool(image) and image["scope"] == "repo" and image["image"] == graphify_view.PINNED_IMAGE)
        binding = graphify_view.profile_binding("local", "repo", spec["request"]["repository"], grants)
    except PermissionError:
        return False
    return spec["execution"].get("graphify_reader") == binding


def observe_dashboard(grants, files, plan, binding):
    """Run staged presentation bytes over the existing host-owned disposable native fixture."""
    chosen = set(files) & set(grants["paths"])
    assets = graphify_view.ASSETS | {"saarang/store.py"}
    if not assets <= chosen:
        raise dashboard_walkthrough.Unavailable("Required staged application assets are unavailable")
    # Do not execute unreviewed staged Python with the existing native operator's fixture writer.
    python = sorted(path for path in chosen if path.endswith(".py") and not path.startswith("tests/"))
    commit, base = images.local_snapshot(plan["request"]["repository"], python, plan["commit"],
                                         512000, lambda: True)
    if commit != plan["commit"] or any(files[path] != text for path, text in base.items()):
        raise dashboard_walkthrough.Unavailable("Staged server changes need a separately isolated fixture binding")
    protected_runtime = [f"saarang/{name}.py" for name in (*graphify_startup.APP_MODULES, "server", "store")]
    _, app = images.local_snapshot(plan["request"]["repository"], protected_runtime, plan["commit"],
                                   300000, lambda: True)
    site = {path.rsplit("/", 1)[-1]: files[path]
            for path in sorted(assets) if path.startswith("saarang/ui/")}
    from psycopg.conninfo import make_conninfo

    with graphify_startup.database() as (fixture, secret):
        dsn = make_conninfo(host="127.0.0.1", dbname="postgres", user="postgres", password=secret, connect_timeout=2)
        result = developer.sandbox(grants["images"]["developer"]["image"], {
            "files": {**app, **dashboard_support()}, "assets": site, "database": dsn,
        }, developer.WORKSPACE + """
import os, runpy, time
import psycopg
os.environ["SAARANG_PLANNER_DB"] = data["database"]
for attempt in range(30):
    try:
        with psycopg.connect(data["database"], connect_timeout=1):
            break
    except psycopg.OperationalError:
        time.sleep(.15)
else:
    raise RuntimeError("Disposable native database did not become ready")
runpy.run_path("planner/fixtures/host_walkthrough/dashboard_fixture.py")["main"](data)
""", isolated_fixture=fixture)
    if result.returncode or len(result.stdout) > 12000:
        raise dashboard_walkthrough.Unavailable("Staged native browser fixture did not finish")
    output = json.loads(result.stdout)
    if output.get("status") == "NOT TESTED":
        raise dashboard_walkthrough.Unavailable(output.get("reason", "Required native observation is unavailable"))
    document = hashlib.sha256(site["index.html"].encode()).hexdigest()
    if output.get("status") == "PASS" and output.get("fixture", {}).get("document") != document:
        raise PermissionError("Dashboard document does not match the exact staged source bytes")
    return {"kind":"dashboard_walkthrough","identity":binding,"requirement":binding["verifier"]["contract"],
            "observed":output}


def quality_anchor(db, run, plan, candidate, snapshot):
    waves = db.execute("SELECT wave,edits,digest,receipts FROM build_waves WHERE run_id=%s ORDER BY wave",
                       (run,)).fetchall()
    edits = {}
    if not waves or len(waves) != len(plan["execution"]["waves"]):
        raise PermissionError("Host walkthrough needs completed native QA")
    for i, row in enumerate(waves, 1):
        if row["wave"] != i or policy.digest(row["edits"]) != row["digest"]:
            raise PermissionError("Changed host walkthrough build inputs")
        edits.update(row["edits"])
    final = waves[-1]["receipts"][-1]
    anchor = db.execute("""SELECT id FROM planner_steps WHERE run_id=%s AND step='integrate'
                           AND status='passed' AND details->>'wave'=%s AND details->>'receipts_digest'=%s
                           ORDER BY id DESC LIMIT 1""",
                        (run, str(len(waves)), policy.digest(waves[-1]["receipts"]))).fetchone()
    if (policy.digest(edits) != candidate or final.get("candidate") != snapshot or not anchor
            or final.get("passed") is not True or final.get("security", {}).get("passed") is not True):
        raise PermissionError("Host observation is not bound to verified staged QA")
    return {"step": anchor["id"], "waves": policy.digest(waves)}


def identity(db, run, plan, requirement, candidate, snapshot):
    row = db.execute("SELECT * FROM planner_runs WHERE id=%s", (run,)).fetchone()
    job = plan["request"]
    if (not row or not row["approved_by"] or row["paused"] or row["spec"] != plan
            or row["spec_hash"] != policy.digest(plan) or row["request_id"] != job["id"]
            or row["revision"] != job["revision"] or row["scope"] != "repo"):
        raise PermissionError("Require exact approved local host acceptance")
    grants = policy.resolve(db, row["scope"], job["repository"], agent="tester")
    if (policy.digest(grants) != plan["execution"]["quality_policy_hashes"]["tester"]
            or db.execute("""SELECT 1 FROM planner_runs
                         WHERE scope=%s AND request_id=%s AND revision>%s LIMIT 1""",
                          (row["scope"], job["id"], job["revision"])).fetchone()):
        raise PermissionError("Host acceptance binding is stale")
    selected = plan["execution"].get("host_walkthroughs", {}).get(requirement["id"])
    capable = available(grants, plan, selected, requirement)
    binding = {"version": VERSION, "phase": "post_qa", "run": run, "scope": row["scope"], "repository": job["repository"],
               "ticket": job["id"], "revision": job["revision"], "plan": row["spec_hash"],
               "source": plan["commit"], "candidate": candidate, "snapshot": snapshot,
               "check": requirement["id"], "requirement": policy.digest(requirement),
               # Existing disposable Dashboard operator starts at fixture episode zero; Graphify has none.
               "episode": 0 if selected and selected["driver"] == DASHBOARD_ID else None, "verifier": selected}
    if capable:
        binding["qa"] = quality_anchor(db, run, plan, candidate, snapshot)
    return binding, capable, grants


def verdict(witness, binding):
    if (binding.get("verifier") or {}).get("driver") == DASHBOARD_ID:
        OBSERVATIONS = dashboard_walkthrough.OBSERVATIONS

        if (not isinstance(witness, dict) or witness.get("kind") != "dashboard_walkthrough"
                or witness.get("identity") != binding or witness.get("requirement") != DASHBOARD_CONTRACT):
            raise PermissionError("Mismatched Dashboard browser observation")
        observed = witness.get("observed", {})
        values = observed.get("observed", {})
        if (not isinstance(values, dict) or not set(values) <= set(OBSERVATIONS)
                or any(type(value) is not bool for value in values.values())):
            raise PermissionError("Malformed Dashboard browser observation")
        if observed.get("status") == "FAIL" and False in values.values():
            return "FAIL"
        fixture = observed.get("fixture", {})
        if (observed.get("status") == "PASS" and set(values) == set(OBSERVATIONS) and all(values.values())
                and fixture.keys() == {"run", "revision", "plan", "episode", "checkpoint", "document",
                                       "episode_ledger", "role_events", "preserved_steps"}
                and fixture["episode"] == binding["episode"] and fixture["revision"] == 2
                and all(re.fullmatch("[0-9a-f]{64}", str(fixture[k]))
                        for k in ("run", "plan", "checkpoint", "document",
                                  "episode_ledger", "role_events", "preserved_steps"))):
            return "PASS"
        raise PermissionError("Incomplete Dashboard browser observation")
    expected = graphify_startup.CONTROL
    if (not isinstance(witness, dict) or witness.keys() != {"kind", "identity", "requirement", "observed"}
            or witness["kind"] != "application_startup" or witness["identity"] != binding
            or witness["requirement"] != expected or not isinstance(witness["observed"], dict)
            or witness["observed"].keys() != expected["expected"].keys()
            or any(type(value) is not bool for value in witness["observed"].values())):
        raise PermissionError("Invalid finite host observation")
    return "PASS" if witness["observed"] == expected["expected"] else "FAIL"


def read(db, binding):
    key = "host_walkthrough:" + policy.digest(binding)
    entry = db.execute("SELECT details FROM run_log WHERE run_id=%s AND event_key=%s AND event=%s",
                       (binding["run"], key, STEP)).fetchone()
    if entry is None:
        return None
    step = entry["details"].get("step")
    if type(step) is not int or step <= binding["qa"]["step"]:
        raise PermissionError("Missing host receipt provenance")
    evidence = trace.finished_evidence(db, binding["run"], step, STEP, str(binding["check"]), "tester")
    proof = evidence["details"].get("host_receipt")
    if (not isinstance(proof, dict) or proof.get("binding") != binding
            or set(proof) != {"binding", "witness", "status"}
            or policy.digest(proof) != evidence["payload"].get("results_digest")
            or proof["status"] != verdict(proof["witness"], binding)
            or evidence["status"] != ("passed" if proof["status"] == "PASS" else "failed")):
        raise PermissionError("Changed or mismatched host acceptance receipt")
    stamp = db.execute("""SELECT created_at FROM agent_events
                          WHERE step_id=%s AND run_id=%s AND phase='finished'""",
                       (step, binding["run"])).fetchone()
    return {**binding, "status": proof["status"], "step": step,
            "observed_at": stamp["created_at"].isoformat(),
            "observation": policy.digest(proof["witness"]), "owner": "Human Review"}


def pending(binding, reason):
    return {**binding, "status": "NOT TESTED", "reason": reason, "owner": "Human Review"}


def note_pending(db, binding, reason):
    result = pending(binding, reason)
    db.execute("""INSERT INTO run_log(run_id,event_key,event,details) VALUES (%s,%s,%s,%s)
                  ON CONFLICT (run_id,event_key) DO NOTHING""",
               (binding["run"], "host_not_tested:" + policy.digest(result), "host_walkthrough_not_tested", Jsonb(result)))
    return result


def observe(db, run, plan, candidate, files):
    """Called only by the locked native Builder after verification of the actual wave."""
    results = []
    snapshot = policy.digest(files)
    for requirement in plan.get("required_host_acceptance", []):
        with db.transaction():
            # Serialize observers and make the terminal step, role event and index atomic.
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (run,))
            binding, capable, grants = identity(db, run, plan, requirement, candidate, snapshot)
            if not capable:
                results.append(note_pending(db, binding, "No approved installed verifier for this exact host requirement"))
                continue
            saved = read(db, binding)
            if saved is None:
                with trace.Trace(db, run).step(STEP, task_id=str(binding["check"])) as step:
                    try:
                        if binding["verifier"]["driver"] == DASHBOARD_ID:
                            witness = observe_dashboard(grants, files, plan, binding)
                        else:
                            witness = graphify_startup.observe(grants, files, plan, binding)
                    except (OSError, TimeoutError, subprocess.SubprocessError, ValueError, PermissionError,
                            dashboard_walkthrough.Unavailable) as error:
                        reason = (str(error) if isinstance(error, dashboard_walkthrough.Unavailable)
                                  else "Required browser or fixture observation did not complete")
                        step.finish("waiting", "host_observation_unavailable")
                        step.details["review_inputs_digest"] = policy.digest(binding)
                        results.append(note_pending(db, binding, reason))
                        continue
                    status = verdict(witness, binding)
                    current, still_capable, _ = identity(db, run, plan, requirement, candidate, snapshot)
                    if not still_capable or current != binding:
                        raise PermissionError("Host acceptance changed while observing")
                    proof = {"binding": binding, "witness": witness, "status": status}
                    step.details.update(host_receipt=proof, results_digest=policy.digest(proof))
                    if status == "FAIL":
                        step.finish("failed", "host_observation_incorrect")
                    db.execute("""INSERT INTO run_log(run_id,event_key,event,details) VALUES (%s,%s,%s,%s)""",
                               (run, "host_walkthrough:" + policy.digest(binding), STEP,
                                Jsonb({"step": step.step_id})))
                saved = read(db, binding)
            results.append(saved)
    return results


def require(db, run, plan, candidate, snapshot):
    """Reopen native evidence independently; never consume result-body claims."""
    for item in plan.get("required_host_acceptance", []):
        binding, capable, _ = identity(db, run, plan, item, candidate, snapshot)
        receipt = read(db, binding) if capable else None
        if not receipt or receipt["status"] != "PASS":
            raise PermissionError("Required independent host acceptance is not verified")
