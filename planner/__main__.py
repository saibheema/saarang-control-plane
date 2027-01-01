"""Run the planner against an existing Saarang intake record."""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row

from . import images, policy, skills, spec, tools, trace, versions
from .flow import Planner


def intake(path, job_id):
    from saarang.store import Store, find

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        row = find(db, job_id)
        # Reuse the same revision and ticket identity checks as the normal runner.
        source = Store.repository_input(db, row)
        if not source or not source["ticket"].description:
            raise ValueError("Select a story or imported ticket with requirements")
        ticket = source["ticket"]
        return {"id": row["ticket"], "revision": row["revision"], "repository": source["repository"],
                "title": ticket.title, "description": ticket.description}


def bootstrap(db, args):
    if not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", args.repository):
        raise ValueError("Use a lowercase owner/repository")
    if any(not re.fullmatch(r"[a-zA-Z0-9_./-]+", path) or set(path.split("/")) & {"", ".", ".."}
           for path in args.paths):
        raise ValueError("Use regular repository-relative paths")
    policy.setup(db)
    PostgresSaver(db).setup()
    with db.transaction():
        parent = None
        for level, name in zip(("org", "division", "project", "repo"), args.scopes):
            db.execute("INSERT INTO scopes VALUES (%s,%s,%s,%s)",
                       (name, level, parent, args.repository if level == "repo" else None))
            parent = name
        for path in args.paths:
            db.execute("INSERT INTO planner_paths VALUES (%s,%s)", (parent, path))
        names = ["intake_guard", "intake_review", "handoff_review", "specs",
                 "product_planning", "architecture_choice", "model", "memory_read",
                 "repo_read", "graphify", "graphify_index", "spec", "policy", "flow", "tools", "skills", "versions",
                 "dispatch", "images", "trace", "memory", "memory_write"]
        if args.research:
            names.extend(["market_analysis", "security_practices", "public_search", "public_evidence"])
        for name in names:
            db.execute("INSERT INTO agent_grants VALUES (%s,'planner',%s,true)", (parent, name))
        skills.install(db, parent)


def install_skills(db, scope):
    with db.transaction():
        policy.setup(db)
        skills.install(db, scope)
        for name in ("skills", "versions", "intake_guard", "intake_review", "handoff_review",
                     "dispatch", "images", "trace", "memory", "memory_write"):
            db.execute("""INSERT INTO agent_grants VALUES (%s,'planner',%s,true)
                          ON CONFLICT DO NOTHING""", (scope, name))
        for name, path in policy.script_files().items():
            if name not in ("graphify_index", "intake_guard"):
                versions.publish(db, name, "script", source=path.read_bytes())


def enable_agents(db, scope):
    """Install role grants at a chosen scope. Test profiles remain repository-specific."""
    roles = {
        "developer": ("dev_", ("build", "developer", "router", "dev_read", "dev_write", "dev_router")),
        "reviewer": ("review_", ("reviewer", "review_read")),
        "tester": ("test_", ("tester", "developer", "qa_read", "safe_anything")),
        "delivery": ("delivery_", ("delivery", "github_watch")),
    }
    with db.transaction():
        if not db.execute("SELECT 1 FROM scopes WHERE id=%s", (scope,)).fetchone():
            raise ValueError("Choose an existing scope")
        for agent, (prefix, tools_for_role) in roles.items():
            names = ["memory", "memory_read", "memory_write", "trace", "model", *tools_for_role]
            if agent == "delivery":
                names = list(tools_for_role)
            names.extend(name for name in skills.CORE if name.startswith(prefix))
            for name in names:
                db.execute("""INSERT INTO agent_grants VALUES (%s,%s,%s,true)
                              ON CONFLICT DO NOTHING""", (scope, agent, name))


def watch(db, args):
    from .delivery import Delivery

    if not 10 <= args.interval <= 3600:
        raise ValueError("Choose a poll interval of 10–3600 seconds")
    while True:
        rows = db.execute("""SELECT d.run_id,p.scope FROM delivery_runs d JOIN planner_runs p ON p.id=d.run_id
                             WHERE d.pr_number IS NOT NULL AND d.closed_at IS NULL
                             AND (%s::text IS NULL OR d.run_id=%s) ORDER BY d.created_at""",
                          (args.run, args.run)).fetchall()
        for row in rows:
            run_id = row["run_id"]
            if not db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS locked",
                              (run_id,)).fetchone()["locked"]:
                continue
            try:
                agent = Delivery(db, run_id)
                result = agent.watch()
                print(json.dumps(result), flush=True)
            except Exception as error:
                print(json.dumps({"run_id": run_id, "error": type(error).__name__}), flush=True)
                if args.once:
                    raise
            finally:
                db.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (run_id,))
        if args.once or (args.run and not rows):
            break
        time.sleep(args.interval)


def run(db, args, *, request=None, expected_run=None, on_ready=None):
    request = request if request is not None else policy.Request.model_validate_json(args.request.read_text())
    job = intake(args.db, args.job)
    if args.command == "route":
        grants = policy.resolve(db, args.scope, job["repository"])
        policy.require(grants, "policy", "script")
        policy.require(grants, "skills", "script")
        policy.require(grants, "versions", "script")
        policy.require(grants, "images", "script")
        return {**policy.route(request, grants), "images": grants["images"]}
    evidence = spec.Sources.model_validate_json(args.evidence.read_text()) if args.evidence else None
    repair = None
    if getattr(args, "draft_repair", None):
        if evidence or any(getattr(args, key, None) for key in ("recall_plan", "continuation", "repair_proof")):
            raise ValueError("Draft repair cannot reuse prior approval, continuity or research evidence")
        from . import draft_repair

        policy.require(policy.resolve(db, args.scope, job["repository"]), "memory_read", "tool")
        repair = draft_repair.load(db, args.draft_repair, args.scope, job, request)
    planner = Planner(db, job, args.scope, request, None, evidence, recall_plan=getattr(args, "recall_plan", None), repair=repair,
                      requirements_ref=({"version": 1, "id": args.requirements[0], "digest": args.requirements[1]}
                                        if getattr(args, "requirements", None) else None))
    if expected_run is not None and planner.id != expected_run:
        raise PermissionError("Planner launch inputs changed")
    if not db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS locked",
                      (planner.id,)).fetchone()["locked"]:
        raise ValueError("This planner is already running")
    planner.trace.recover()
    if db.execute("SELECT 1 FROM planner_runs WHERE id=%s", (planner.id,)).fetchone():
        trace.check_pause(db, planner.id)
    blocked = planner.start()
    if on_ready is not None:
        on_ready()
    if blocked:
        return blocked
    # LangGraph writes checkpoints concurrently with node queries.
    with PostgresSaver.from_conn_string(os.environ["SAARANG_PLANNER_DB"]) as saver:
        graph = planner.graph(saver)
        if args.command == "approve":
            with planner.trace.step("approve", revision=job["revision"]):
                return execute(planner, args, graph)
        return execute(planner, args, graph)


def execute(planner, args, graph):
    current = graph.get_state(planner.config)
    if args.command == "approve":
        planner.check()
        if not args.owner.strip() or not current.values.get("result", {}).get("spec") or current.next:
            raise ValueError("Require a named owner and validated spec")
        if planner.job != intake(args.db, args.job):
            raise ValueError("Require a current, validated spec")
        result = current.values["result"]
        if policy.digest(result["spec"]) != args.hash:
            raise ValueError("Spec hash mismatch")
        from . import requirements

        requirements.verify_plan(planner.db, planner.scope, planner.job, result["spec"], run_id=planner.id)
        decision = None
        with planner.db.transaction():
            if args.continuation or args.repair_proof:
                from . import continuity
                decision = continuity.record(planner, args, result["spec"])
            approved = planner.db.execute("""UPDATE planner_runs SET approved_by=%s
                WHERE id=%s AND spec_hash=%s AND approved_by IS NULL""",
                (args.owner, planner.id, args.hash))
            if not approved.rowcount:
                raise ValueError("Hash mismatch or already approved")
        answer = {"approved": args.hash, "owner": args.owner}
        if decision:
            answer["continuity"] = decision
        return answer
    if args.answer:
        if not current.interrupts:
            raise ValueError("No question is waiting for an answer")
        data = Command(resume=args.answer)
    elif current.interrupts:
        return current.interrupts[0].value
    elif current.values.get("result"):
        return current.values["result"]
    elif current.next:
        data = None
    else:
        data = {"inputs": {"title": planner.job["title"], "description": planner.job["description"]}}
    output = graph.invoke(data, planner.config)
    if "__interrupt__" in output:
        return output["__interrupt__"][0].value
    return output["result"]


def batch_build(args):
    """Run distinct, approved tickets with their own connections and isolated workspaces."""
    from .build import Build

    jobs = [(int(job), checksum) for job, checksum in args.job]
    if not 1 <= args.workers <= 4 or len(jobs) > 32 or len({job for job, _ in jobs}) != len(jobs):
        raise ValueError("Use distinct jobs, up to 32 per batch and 1–4 workers")
    if any(job <= 0 or not re.fullmatch("[a-f0-9]{64}", checksum) for job, checksum in jobs):
        raise ValueError("Require positive job IDs and approved spec hashes")

    def execute_job(pair):
        job, checksum = pair

        def current():
            return intake(args.db, job)

        try:
            with psycopg.connect(os.environ["SAARANG_PLANNER_DB"], autocommit=True, row_factory=dict_row) as db:
                agent = Build(db, args.scope, current(), checksum, current)
                return {"job": job, **agent.run()}
        except Exception as error:
            # A failed ticket must not cancel or leak repository data into other results.
            return {"job": job, "status": "failed", "error": type(error).__name__}

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        return list(pool.map(execute_job, jobs))


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("repository")
    init.add_argument("scopes", nargs=4, metavar="SCOPE")
    init.add_argument("paths", nargs="+")
    init.add_argument("--research", action="store_true")
    commands.add_parser("install-skills").add_argument("scope")
    commands.add_parser("enable-agents").add_argument("scope")
    batch = commands.add_parser("build-batch")
    batch.add_argument("scope")
    batch.add_argument("--db", type=Path, required=True)
    batch.add_argument("--job", nargs=2, action="append", required=True, metavar=("ID", "HASH"))
    batch.add_argument("--workers", type=int, default=2)
    builder = commands.add_parser("build")
    builder.add_argument("scope")
    builder.add_argument("job", type=int)
    builder.add_argument("hash")
    candidates = builder.add_mutually_exclusive_group()
    candidates.add_argument("--reuse-candidate", nargs=2, metavar=("DIR", "DIGEST"),
                            help="Extend a pinned local export candidate and repeat every verification gate")
    candidates.add_argument("--repair-candidate", nargs=2, metavar=("DIR", "DIGEST"),
                            help="Repair a rejected local export candidate under a fresh approved plan")
    builder.add_argument("--publish", action="store_true", help="Open a human-review PR after the verified build")
    builder.add_argument("--wait", action="store_true", help="Keep watching the published PR until it closes")
    builder.add_argument("--db", type=Path, default=Path.home()/".saarang"/"demo.sqlite")
    for action in ("pause", "resume"):
        commands.add_parser(action).add_argument("run")
    commands.add_parser("hawkeye-manifest").add_argument("run")
    evidence = commands.add_parser("hawkeye-verify")
    evidence.add_argument("run")
    evidence.add_argument("file", type=Path)
    history = commands.add_parser("trace")
    history.add_argument("scope")
    history.add_argument("job", type=int)
    history.add_argument("--db", type=Path, default=Path.home()/".saarang"/"demo.sqlite")
    history.add_argument("--run")
    history.add_argument("--task")
    monitor = commands.add_parser("watch")
    monitor.add_argument("--run")
    monitor.add_argument("--once", action="store_true")
    monitor.add_argument("--interval", type=int, default=60)
    journal = commands.add_parser("run-log")
    journal.add_argument("run")
    followup = commands.add_parser("followup")
    followup.add_argument("run")
    followup.add_argument("key")
    followup.add_argument("--db", type=Path, default=Path.home()/".saarang"/"demo.sqlite")
    image = commands.add_parser("register-image")
    image.add_argument("scope")
    image.add_argument("image")
    image.add_argument("--inactive", action="store_true")
    for action in ("activate-image", "deactivate-image"):
        toggle = commands.add_parser(action)
        toggle.add_argument("scope")
        toggle.add_argument("version", type=int)
    commands.add_parser("image-versions").add_argument("scope")
    for kind in ("skill", "tool", "script"):
        register = commands.add_parser(f"register-{kind}")
        register.add_argument("name")
        register.add_argument("--inactive", action="store_true")
        if kind == "tool":
            choice = register.add_mutually_exclusive_group(required=True)
            choice.add_argument("--settings")
            choice.add_argument("--file", type=Path)
        else:
            register.add_argument("--file", type=Path, required=kind == "script")
    for action in ("activate", "deactivate"):
        toggle = commands.add_parser(action)
        toggle.add_argument("name")
        toggle.add_argument("version", type=int)
    commands.add_parser("versions").add_argument("name")
    enroll = commands.add_parser("file-requirements", help="File a bounded typed requirements record from stdin")
    enroll.add_argument("scope")
    enroll.add_argument("job", type=int)
    enroll.add_argument("--db", type=Path, required=True)
    for name in ("route", "plan", "approve"):
        command = commands.add_parser(name)
        command.add_argument("scope")
        command.add_argument("job", type=int)
        command.add_argument("request", type=Path)
        command.add_argument("--evidence", type=Path)
        command.add_argument("--db", type=Path, default=Path.home()/".saarang"/"demo.sqlite")
        if name in ("plan", "approve"):
            command.add_argument("--requirements", nargs=2, metavar=("ID", "DIGEST"))
            command.add_argument("--draft-repair", type=Path, help="Host-reviewed ordinary draft correction packet")
        if name == "plan":
            command.add_argument("--answer")
            command.add_argument("--recall-plan", nargs=3, metavar=("SCHEMA", "RUN", "HASH"),
                                 help="Read prior approved decisions for this exact intake")
        else:
            command.set_defaults(answer=None)
        if name == "approve":
            command.add_argument("hash")
            command.add_argument("owner")
            command.add_argument("--continuation", nargs=3, metavar=("SCHEMA", "RUN", "HASH"))
            command.add_argument("--repair-proof", type=Path)
    args = parser.parse_args()
    with psycopg.connect(os.environ["SAARANG_PLANNER_DB"], autocommit=True, row_factory=dict_row) as db:
        if args.command == "init":
            bootstrap(db, args)
        elif args.command == "install-skills":
            install_skills(db, args.scope)
        elif args.command == "enable-agents":
            enable_agents(db, args.scope)
        elif args.command == "watch":
            watch(db, args)
        elif args.command == "followup":
            from .delivery import Delivery
            print(json.dumps({"job": Delivery(db, args.run).followup(args.key, args.db)}))
        elif args.command == "run-log":
            rows = db.execute("""SELECT event,details,created_at::text AS created_at
                                 FROM run_log WHERE run_id=%s ORDER BY id""", (args.run,)).fetchall()
            print(json.dumps(rows, indent=2))
        elif args.command == "build-batch":
            results = batch_build(args)
            print(json.dumps(results, indent=2))
            if any(item["status"] == "failed" for item in results):
                raise SystemExit(1)
        elif args.command == "build":
            from .build import Build

            def current_job():
                return intake(args.db, args.job)

            agent = Build(db, args.scope, current_job(), args.hash, current_job)
            if args.wait and not args.publish:
                parser.error("--wait requires --publish")
            if args.publish:
                from .delivery import Delivery
                delivery = Delivery(db, agent.run_id)
                delivery.authorize("github_publish")
            if (args.reuse_candidate or args.repair_candidate) and args.publish:
                parser.error("Candidate reuse and repair require a local build")
            result = agent.run(reuse=args.reuse_candidate or args.repair_candidate,
                               repair=bool(args.repair_candidate))
            if args.publish:
                result["delivery"] = delivery.publish(agent, result)
            print(json.dumps(result, indent=2), flush=True)
            if args.wait:
                db.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (agent.run_id,))
                args.run, args.once, args.interval = agent.run_id, False, 60
                watch(db, args)
        elif args.command in ("pause", "resume"):
            print(json.dumps(trace.control(db, args.run, args.command == "pause")))
        elif args.command in ("hawkeye-manifest", "hawkeye-verify"):
            from . import hawkeye
            from saarang.project import read_json

            if args.command == "hawkeye-manifest":
                result = hawkeye.manifest(db, args.run)
                result["manifest_digest"] = policy.digest(result)
            else:
                if args.file.stat().st_size > 1024 * 1024:
                    raise ValueError("Evidence exceeds 1 MiB")
                result = hawkeye.record(db, args.run, read_json(args.file.read_bytes()))
            print(json.dumps(result, indent=2))
        elif args.command == "file-requirements":
            from . import requirements

            ref = requirements.register(db, args.scope, intake(args.db, args.job),
                                        sys.stdin.buffer.read(requirements.MAX_BYTES + 1))
            print(ref.model_dump_json())
        elif args.command == "trace":
            job = intake(args.db, args.job)
            grants = policy.resolve(db, args.scope, job["repository"])
            policy.require(grants, "trace", "script")
            report = trace.history(db, args.scope, job, run_id=args.run, task_id=args.task)
            report["job"] = args.job
            for entry in report["timeline"]:
                entry["job"] = args.job
            print(json.dumps(report, indent=2))
        elif args.command == "register-image":
            version = images.register(db, args.scope, args.image, active=not args.inactive)
            print(json.dumps({"scope": args.scope, "version": version}))
        elif args.command in ("activate-image", "deactivate-image"):
            selected = images.set_active(db, args.scope, args.version, args.command == "activate-image")
            print(json.dumps({"scope": args.scope, "selected": selected}))
        elif args.command == "image-versions":
            rows = db.execute("""SELECT level,version,active,image FROM scope_images
                                 WHERE scope=%s ORDER BY version DESC""", (args.scope,)).fetchall()
            print(json.dumps(rows, indent=2))
        elif args.command.startswith("register-"):
            kind = args.command.removeprefix("register-")
            source = settings = None
            if kind == "skill":
                source = args.file.read_bytes() if args.file else skills.source(args.name, skills.path_for(args.name))
            elif args.file:
                if args.name in policy.script_files() and args.name not in ("intake_guard", "graphify_index"):
                    raise ValueError("Planner runtime modules are release-bound")
                if args.name in tools.BUILTIN_TOOLS:
                    raise ValueError("Use --settings for built-in tools")
                source = args.file.read_bytes()
            else:
                settings = tools.validate_settings(args.name, json.loads(args.settings))
            version = versions.publish(db, args.name, kind, source=source, settings=settings,
                                       active=not args.inactive)
            print(json.dumps({"capability": args.name, "version": version}))
        elif args.command in ("activate", "deactivate"):
            selected = versions.set_active(db, args.name, args.version, args.command == "activate")
            print(json.dumps({"capability": args.name, "selected": selected}))
        elif args.command == "versions":
            rows = db.execute("""SELECT version,active,digest,settings FROM capability_versions
                                 WHERE capability=%s ORDER BY version DESC""", (args.name,)).fetchall()
            print(json.dumps(rows, indent=2))
        else:
            print(json.dumps(run(db, args), indent=2))


if __name__ == "__main__":
    main()
