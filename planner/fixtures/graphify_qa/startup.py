"""Trusted probe; do not import or execute scoped candidate test methods."""
import ast
from copy import deepcopy
import ctypes
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from time import monotonic, sleep
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from planner import graphify_view, images, impact, policy, startup_evidence, trace, versions
from planner.__main__ import bootstrap, enable_agents, intake
from planner.graphify_startup import REVIEW_IDENTITY_FIELDS
from saarang.store import Store

REPO = "saibheema/saarang-control-plane"
SCOPE = "repo"
FILE = "saarang/server.py"


def approve_fixture(db, path, spec, job_id, graph, sources, *, alter=None, retain_digest=False):
    job = intake(path, job_id)
    run = uuid4().hex + uuid4().hex
    review = impact.pin_graph(graph, sources)
    original = graphify_view.seal_graphify_metadata(SCOPE, job, run, graph, sources, review)
    artifact = deepcopy(original)
    if alter:
        alter(artifact)
    expected_digest = policy.digest(original if retain_digest else artifact)
    sealed = {**spec, "request": job, "execution": {**spec["execution"], "review_graph": review,
              "graphify_metadata": {"version": 1, "digest": expected_digest}}}
    db.execute("""INSERT INTO planner_runs
      (id,scope,request_id,revision,policy_hash,route,spec,spec_hash,approved_by,graphify_metadata)
      VALUES (%s,%s,%s,%s,%s,'{}',%s,%s,'synthetic-reader-review',%s)""",
               (run, SCOPE, job["id"], job["revision"], sealed["policy_hash"],
                Jsonb(sealed), policy.digest(sealed), Jsonb(artifact)))
    return job_id, job["revision"], run


def focused_fixtures(db, store, path, spec, sources, commit):
    """Synthetic Store and artifact variants; no data from the real run database."""
    title = "Shared synthetic Job title"
    canary = "private-synthetic-reader-canary"

    def story(description):
        ticket = str(uuid4())
        job = store.file_story(ticket, REPO, title, description)
        return job, ticket

    def approved(job_id, graph, *, alter=None, retain_digest=False):
        return approve_fixture(db, path, spec, job_id, graph, sources, alter=alter, retain_digest=retain_digest)

    create_server, = [node for node in ast.parse(sources[FILE]).body
                      if isinstance(node, ast.FunctionDef) and node.name == "create_server"]
    anchored = {"id": "saarang_server_create_server", "source_file": FILE,
                "source_location": f"L{create_server.lineno}", "label": canary}
    opaque = {"id": "opaque-" + uuid4().hex, "source_file": "outside-approved-fixture.py",
              "source_location": "L2", "label": canary}
    unlocated = {"id": "unlocated-" + uuid4().hex, "source_file": FILE,
                 "source_location": "not-an-authorized-location", "label": canary}
    links = [{"source": anchored["id"], "target": opaque["id"]}]
    graph = {"commit": commit, "nodes": [anchored, opaque, unlocated], "edges": links}
    visible = {"id": anchored["id"], "file": FILE, "location": anchored["source_location"]}
    optional = [{"id": opaque["id"]}, {"id": unlocated["id"], "file": FILE}]
    allow = {"availability": "available", "nodes": [{**visible, "symbol": "create_server"}, *optional],
             "edges": links}
    without_symbol = {**allow, "nodes": [visible, *optional]}
    primary, primary_ticket = story("First Job with attested and unsupported graph references.")
    primary_run = approved(primary, graph)
    foreign, _ = story("Symbol attestation is for a different run.")
    foreign_run = approved(foreign, graph,
                           alter=lambda value: value["symbol_attestations"][0].update(binding="0" * 64))
    tampered, _ = story("Stored graph changed after the approved digest was recorded.")
    tampered_run = approved(tampered, graph, retain_digest=True,
                            alter=lambda value: value["nodes"].append({"id": "tamper-" + uuid4().hex}))
    # Seal the digest of each altered record so these failures demonstrate
    # identity verification, not a stale digest or a missing row.
    alternatives = {"ticket": "story:" + primary_ticket, "revision": 99, "run": "0" * 64,
                    "scope": "outside-fixture", "repository": "synthetic/foreign",
                    "commit": "0" * 40, "graph_digest": "0" * 64}
    wrong_runs = {}
    for field in REVIEW_IDENTITY_FIELDS:
        wrong, _ = story("Stored artifact has a different " + field + ".")
        wrong_runs[field] = approved(wrong, graph, alter=lambda value, key=field:
                                     value["identity"].update({key: alternatives[key]}))

    second_description = "Second Job with the same title but a distinct identity."
    second, second_ticket = story(second_description)
    second_node = "second-job-" + uuid4().hex
    second_graph = {"commit": commit, "nodes": [{"id": second_node, "source_file": FILE}], "edges": []}
    second_run = approved(second, second_graph)
    second_expected = {"availability": "available", "nodes": [{"id": second_node, "file": FILE}], "edges": []}
    expected_mapping = {"repository": REPO, "title": title}
    mapped = (type(primary) is int and type(second) is int and primary != second
              and intake(path, primary) == {**expected_mapping, "id": "story:" + primary_ticket, "revision": 1,
                                           "description": "First Job with attested and unsupported graph references."}
              and intake(path, second) == {**expected_mapping, "id": "story:" + second_ticket, "revision": 1,
                                          "description": second_description})
    return {"primary": primary_run, "expected": allow, "without_symbol": without_symbol,
            "foreign": foreign_run, "tampered": tampered_run, "wrong_identity": wrong_runs,
            "second": second_run, "second_expected": second_expected, "intake_matches_two_store_jobs": mapped,
            "second_ticket": second_ticket, "second_graph": second_graph}


def observe_focused(fetch, fixture):
    unavailable = (200, {"availability": "unavailable"})
    job, revision, run = fixture["primary"]
    second, second_revision, second_run = fixture["second"]
    primary_output = fetch(r=run, rev=revision, selected_job=job)
    actual = primary_output[1]
    both = [node["id"] for node in fixture["expected"]["nodes"][1:]]
    optional_nodes = [node for node in actual.get("nodes", []) if node.get("id") in both] if isinstance(actual, dict) else []
    observed = {
        "attested_projection": primary_output == (200, fixture["expected"]),
        "unsupported_optional_fields_omitted": optional_nodes == fixture["expected"]["nodes"][1:],
        "foreign_symbol_attestation_omitted": fetch_identity(fetch, fixture["foreign"]) == (200, fixture["without_symbol"]),
        "tampered_digest_rejected": fetch_identity(fetch, fixture["tampered"]) == unavailable,
        "wrong_artifact_identity_rejected": all(fetch_identity(fetch, identity) == unavailable
                                                for identity in fixture["wrong_identity"].values()),
        "intake_matches_two_store_jobs": fixture["intake_matches_two_store_jobs"],
        "same_title_jobs_isolated": (fetch_identity(fetch, fixture["second"]) == (200, fixture["second_expected"])
                                    and fetch(r=run, rev=second_revision, selected_job=second) == unavailable
                                    and fetch(r=second_run, rev=revision, selected_job=job) == unavailable),
    }
    current = fixture["revise_second"]()
    observed["current_revision_available"] = fetch_identity(fetch, current) == (200, fixture["second_expected"])
    observed["superseded_revision_unavailable"] = (fetch_identity(fetch, fixture["second"]) == unavailable
        and fetch(r=second_run, rev=current[1], selected_job=second) == unavailable)
    return observed


def fetch_identity(fetch, identity):
    job, revision, run = identity
    return fetch(r=run, rev=revision, selected_job=job)


def seed(path, pin, paths, password, server_source, *, focused_review=False):
    connect = "host=127.0.0.1 dbname=postgres user=postgres connect_timeout=2 password=" + password
    deadline = monotonic() + 12
    while True:
        try:
            db = psycopg.connect(connect, autocommit=True, row_factory=dict_row)
            break
        except psycopg.OperationalError:
            if monotonic() >= deadline:
                raise
            sleep(0.1)
    os.environ["SAARANG_REPOSITORY"] = REPO
    os.environ["SAARANG_ARTIFACT_DIR"] = str(Path("release-artifacts").resolve())
    with db:
        bootstrap(db, SimpleNamespace(repository=REPO, scopes=("org", "division", "project", SCOPE),
                                      paths=paths, research=False))
        enable_agents(db, "org")
        images.register(db, SCOPE, pin["image"])
        versions.publish(db, "repo_read", "tool", settings={"local": True, "commit": pin["commit"]})
        versions.publish(db, "qa_test", "tool", settings={"test_file": "tests/test_store.py"})
        versions.publish(db, "qa_test", "tool",
                         settings={"test_file": "tests/test_store.py", "browser": "graphify_metadata"})
        db.execute("INSERT INTO agent_grants VALUES ('repo','tester','qa_test',true)")
        planner = policy.resolve(db, SCOPE, REPO)
        qa = policy.resolve(db, SCOPE, REPO, agent="tester")
        bound = graphify_view.profile_binding("local", SCOPE, REPO, qa)
        job_id = Store(path).file_story(str(uuid4()), REPO, "Synthetic startup fixture",
                                        "Return the approved projection, not its private backing label.")
        job = intake(path, job_id)
        run = uuid4().hex + uuid4().hex
        graph = {"commit": pin["commit"], "nodes": [
                    {"id": name, "source_file": FILE, "label": "private-synthetic-canary"}
                    for name in ("alpha", "beta", "gamma", "delta", "epsilon")],
                 "edges": [{"source": left, "target": right}
                           for left, right in (("alpha","beta"),("beta","gamma"),("gamma","delta"),("alpha","epsilon"))]}
        expected = {"availability":"available",
                    "nodes":[{"id":item["id"],"file":FILE} for item in graph["nodes"]],
                    "edges":graph["edges"]}
        sources = {FILE: server_source}
        review = impact.pin_graph(graph, sources)
        artifact = graphify_view.seal_graphify_metadata(SCOPE, job, run, graph, sources, review)
        spec = {"source": "local", "request": job, "commit": pin["commit"], "policy_hash": policy.digest(planner),
                "execution": {"review_graph": review, "quality_policy_hashes": {"tester": policy.digest(qa)},
                              "graphify_reader": bound,
                              "graphify_metadata": {"version": 1, "digest": policy.digest(artifact)}}}
        db.execute("""INSERT INTO planner_runs
          (id,scope,request_id,revision,policy_hash,route,spec,spec_hash,approved_by,graphify_metadata)
          VALUES (%s,%s,%s,%s,%s,'{}',%s,%s,'synthetic-startup-fixture',%s)""",
                   (run, SCOPE, job["id"], job["revision"], spec["policy_hash"],
                    Jsonb(spec), policy.digest(spec), Jsonb(artifact)))
        older = approve_fixture(db, path, {**spec, "policy_hash": policy.digest("previous synthetic policy")},
                                job_id, graph, sources)
        pending_id = Store(path).file_story(str(uuid4()), REPO, "Unapproved startup control",
                                            "Do not return metadata before approval.")
        pending_job = intake(path, pending_id)
        pending_run = uuid4().hex + uuid4().hex
        pending_artifact = graphify_view.seal_graphify_metadata(SCOPE, pending_job, pending_run, graph, sources, review)
        pending_spec = {**spec, "request": pending_job,
                        "execution": {**spec["execution"],
                                      "graphify_metadata": {"version": 1, "digest": policy.digest(pending_artifact)}}}
        db.execute("""INSERT INTO planner_runs
          (id,scope,request_id,revision,policy_hash,route,spec,spec_hash,graphify_metadata)
          VALUES (%s,%s,%s,%s,%s,'{}',%s,%s,%s)""",
                   (pending_run, SCOPE, pending_job["id"], pending_job["revision"], spec["policy_hash"],
                    Jsonb(pending_spec), policy.digest(pending_spec), Jsonb(pending_artifact)))
        focused = focused_fixtures(db, Store(path), path, spec, sources, pin["commit"]) if focused_review else None
        reader_password = uuid4().hex
        db.execute(sql.SQL("CREATE ROLE startup_reader LOGIN PASSWORD {}").format(sql.Literal(reader_password)))
        db.execute("ALTER ROLE startup_reader SET default_transaction_read_only=on")
        db.execute("""GRANT SELECT ON scopes, capabilities, active_capabilities, capability_versions,
                      agent_grants, agent_releases, planner_paths, planner_skills, scope_images,
                      active_scope_images TO startup_reader""")
        db.execute("""GRANT SELECT (id,scope,request_id,revision,mode,approved_by,paused,spec,spec_hash,
                      graphify_metadata,policy_hash) ON planner_runs TO startup_reader""")
    dsn = "host=127.0.0.1 dbname=postgres user=startup_reader password=" + reader_password
    if focused:
        store = Store(path)
        def revise_second():
            title = "Shared synthetic Job title"
            description = "Second Job at its independently approved newer revision."
            revised = store.file(store.story_task(title, description), ticket=focused["second_ticket"],
                                 revision=2, delivery=str(uuid4()), source="story")
            if revised != focused["second"][0] or intake(path, revised)["revision"] != 2:
                raise ValueError("The Store did not advance the expected synthetic Job")
            with psycopg.connect(connect, autocommit=True, row_factory=dict_row) as setup:
                # Write only synthetic artifacts using the previous sealer closure's row format.
                return approve_fixture(setup, path, spec, revised, focused["second_graph"], sources)
        focused["revise_second"] = revise_second
    return (job_id, job["revision"], run), (pending_id, pending_job["revision"], pending_run), expected, dsn, focused, older



def prepare_timeline(path, paths, password, runs):
    """Use the existing Timeline fixture identity only in its disposable schema."""
    provision = make_conninfo(host="127.0.0.1", dbname="postgres", user="postgres", password=password)
    with psycopg.connect(provision, autocommit=True) as db:
        db.execute("CREATE SCHEMA timeline_fixture")
    dsn = make_conninfo(provision, options="-c search_path=timeline_fixture")
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        bootstrap(db, SimpleNamespace(repository=REPO, scopes=("org", "division", "project", SCOPE),
                                      paths=paths, research=False))
    for identity in runs:
        add_timeline(dsn, path, identity)
    return dsn


def add_timeline(dsn, path, identity):
    job, revision, run = identity
    current = intake(path, job)
    assert current["revision"] == revision
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        source = db.execute("""SELECT policy_hash,approved_by FROM public.planner_runs
                               WHERE id=%s AND request_id=%s AND revision=%s""",
                            (run,current["id"],revision)).fetchone()
        db.execute("""INSERT INTO planner_runs(id,scope,request_id,revision,policy_hash,route,approved_by)
                      VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                   (run,SCOPE,current["id"],revision,source["policy_hash"],Jsonb({}),source["approved_by"]))
        with trace.Trace(db, run).step("context"):
            pass



def observe_combined(address, job, revision, run, expected, ticket, pending, older, graph_dsn):
    with psycopg.connect(graph_dsn) as reader:
        can_read_history = reader.execute(
            "SELECT has_table_privilege(current_user, 'planner_steps', 'SELECT')").fetchone()[0]
    browser = subprocess.run(
        ["node", "planner/fixtures/graphify_qa/combined-browser.cjs"],
        input=json.dumps({"port":address.port, "token":address.fragment,
                          "job":job, "revision":revision, "run":run, "node":"alpha", "file":FILE, "expected":expected,
                          "ticket":ticket, "pendingJob":pending[0], "pendingRun":pending[2], "olderRun":older[2]}),
        text=True, capture_output=True, timeout=30)
    if browser.returncode:
        raise ValueError("The real Timeline-to-graph browser journey did not complete")
    return {**json.loads(browser.stdout), "graph_reader_still_cannot_select_planner_steps": not can_read_history}



def main(data):
    path = Path("startup.sqlite").resolve()
    actual_files = data["application"]
    password = data["password"]
    (job, revision, run), pending, expected, dsn, focused, older = seed(
        path, data["pin"], data["paths"], data.pop("password"), actual_files[FILE],
        focused_review=data["focused_review"])
    runs = [older, (job, revision, run), pending]
    if focused:
        runs.extend(focused[name] for name in ("primary", "second", "foreign", "tampered"))
        runs.extend(focused["wrong_identity"].values())
    timeline = prepare_timeline(path, data["paths"], password, runs)
    ticket = intake(path, job)["id"]
    if not focused:
        # Negative test in the isolated fixture only: the schema owner
        # must not be usable as a substitute graph reader, even read-only.
        with psycopg.connect(host="127.0.0.1", dbname="postgres", user="postgres",
                             password=password, row_factory=dict_row) as owner:
            owner.execute("SET TRANSACTION READ ONLY")
            denied_owner = graphify_view.read(owner, SCOPE, intake(path, job), run)
    for name, source in actual_files.items():
        target = Path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
    # Do not expose the trusted controller's memory to the app process.
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:
        raise RuntimeError("Cannot isolate the startup observer")
    env = {"PATH": os.environ["PATH"], "HOME": "/tmp", "LC_ALL": "C.UTF-8",
           "SAARANG_REPOSITORY": REPO, "SAARANG_PLANNER_SCOPE": SCOPE, "SAARANG_PLANNER_DB": dsn,
           "SAARANG_ARTIFACT_DIR": os.environ["SAARANG_ARTIFACT_DIR"]}
    if timeline:
        env["SAARANG_PLANNER_TIMELINE_DB"] = timeline
    with startup_evidence.launch(["-B", "-m", "saarang", "serve", "--desktop", "--db", str(path)], env) as address:
        def fetch(r=run, rev=revision, key=address.fragment, selected_job=job):
            target = f"/planner/graph?job={selected_job}&revision={rev}&run={r}"
            return startup_evidence.get(address.port, target, key)

        if focused:
            revise_second = focused["revise_second"]

            def revise_with_timeline():
                current = revise_second()
                add_timeline(timeline, path, current)
                return current

            focused["revise_second"] = revise_with_timeline
            print(json.dumps(observe_focused(fetch, focused)))
            return

        unavailable = (200, {"availability": "unavailable"})
        observed = {"available": fetch() == (200, expected),
                    "missing": fetch(r="f" * 64) == unavailable,
                    "wrong_revision": fetch(rev=revision + 1) == unavailable,
                    "unapproved": fetch(pending[2], pending[1], selected_job=pending[0]) == unavailable,
                    "denied": fetch(key="wrong-token") == (403, {"error": "Access denied"}),
                    "session_usable": fetch() == (200, expected)}
        observed.update(observe_combined(address, job, revision, run, expected, ticket, pending, older, dsn))
        observed["owner_substitution_denied"] = denied_owner == {"availability": "unavailable"}
        # Both fixture runs have approvals. The database permits a second
        # run via a different policy pin. Make it the latest Timeline run,
        # but leave the first graph's authority and stored artifact intact.
        with psycopg.connect(timeline, autocommit=True, row_factory=dict_row) as writer:
            with trace.Trace(writer, older[2]).step("context"):
                pass
        with psycopg.connect(dsn, row_factory=dict_row) as reader:
            otherwise_available = graphify_view.read(reader,SCOPE,intake(path,job),run)
        observed["noncurrent_otherwise_authorized_run_unavailable"] = (
            otherwise_available == expected and fetch() == unavailable)
        print(json.dumps(observed))
