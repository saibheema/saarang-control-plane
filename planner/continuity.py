"""One explicitly authorized local retry. History alone cannot authenticate an operator."""
import copy
import json
import re
import subprocess
from pathlib import Path

from psycopg.types.json import Jsonb

from . import policy


ROLES = ("planner", "developer", "reviewer", "tester", "delivery")
REPAIR_FILES = {
    "planner/build.py", "planner/export_build.py", "planner/developer.py", "planner/tester.py",
    "planner/export_tester.py", "planner/tools.py", "planner/reviewer.py",
    "planner/trace.py", "planner/workflow_fixture.py", "planner/assertions.py",
    "planner/skills/dev_implementation.yaml", "planner/skills/dev_unit_tests.yaml",
    "planner/__main__.py", "planner/schema.sql", "planner/continuity.py", "planner/README.md",
    "TESTING.md", "planner/test_developer.py", "planner/test_reviewer.py", "planner/test_e2e.py",
    "planner/test_tester.py", "planner/test_continuity.py", "planner/test_execution.py",
}


def require(condition, message):
    if not condition:
        raise PermissionError(message)


def contract(spec):
    """Compare the approved behavior and execution boundaries, not generated prose or node IDs."""
    execution = spec["execution"]
    require(spec["source"] == "local" and spec["kind"] == "feature", "Require a local feature")
    require(not spec["github_issue"] and not spec["hawkeye_script"] and not spec["hawkeye_public_key"],
            "External actions require separate approval")
    require(not spec["questions"] and not spec["research"] and not spec["layer"], "Unresolved or changed scope")
    require(not spec["developer_context"]["security"] and not spec["skipped_extensions"],
            "Security or extension changes require separate approval")
    require(len(spec["tasks"]) == len(execution["waves"]) == len(execution["waves"][0]["handoffs"]) == 1,
            "Require one intact task")
    task, wave = spec["tasks"][0], execution["waves"][0]
    handoff = wave["handoffs"][0]
    require(handoff["checks"] == spec["acceptance"] and handoff["requirements"] == spec["requirements"]
            and set(task["checks"]) == {c["id"] for c in spec["acceptance"]}
            and set(task["covers"]) == {r["id"] for r in spec["requirements"]}
            and set(task["files"]) == set(handoff["write_paths"])
            and set(task["files"] + task["read_files"]) == set(handoff["read_paths"])
            and not task["depends_on"] and not handoff["depends_on"]
            and handoff["max_attempts"] in (1,2,3) and handoff["base_commit"] == spec["commit"],
            "Inconsistent handoff")
    return {"request": spec["request"], "requirements": spec["requirements"], "checks": spec["acceptance"],
            "exclusions": sorted(spec["exclusions"]), "kind": spec["kind"], "metrics": spec["metrics"],
            "context": spec["developer_context"], "model": spec["model"], "source": spec["source"],
            "read": sorted(handoff["read_paths"]), "write": sorted(handoff["write_paths"]),
            "attempts": handoff["max_attempts"], "pattern": handoff["pattern"], "stop": handoff["stop"],
            "pass": handoff["pass"], "image": execution["developer_image"], "git": spec["git_image"],
            "integration": execution["integration"], "wave": wave["pattern"],
            "developers": execution["developer_count"], "skills": spec["native_skills"],
            "routing": spec["skills"], "skipped": spec["skipped_skills"],
            "extensions": spec["skipped_extensions"]}


def fingerprints(db, scope, spec):
    execution = spec["execution"]
    expected = {"planner": spec["policy_hash"], "developer": execution["developer_policy_hash"],
                "delivery": execution["delivery_policy_hash"], **execution["quality_policy_hashes"]}
    grants = {role: policy.resolve(db, scope, spec["request"]["repository"], agent=role) for role in ROLES}
    require({role: policy.digest(value) for role, value in grants.items()} == expected, "Stale role policy")
    require("github_publish" not in grants["delivery"]["grants"], "Publication permission present")
    require(grants["planner"]["grants"]["repo_read"]["settings"] == {"local": True, "commit": spec["commit"]},
            "Local source policy changed")
    return grants


def comparable(grants, changed):
    """Only verified runtime digests and stricter browser evidence may differ."""
    result = copy.deepcopy(grants)
    for role, profile in result.items():
        for name, grant in profile["grants"].items():
            if name == "repo_read":
                grant["settings"].pop("commit")
            if name == "qa_test" and role == "tester":
                grant["settings"].pop("browser", None)
            if (grant["kind"] == "script" and f"planner/{name}.py" in changed) or (
                    name in {"dev_implementation", "dev_unit_tests"} and f"planner/skills/{name}.yaml" in changed):
                for key in ("digest", "artifact_path", "version"):
                    grant.pop(key)
    return result


def proof_for(old, new, proof):
    root = Path(__file__).resolve().parents[1]
    def git(*args):
        return subprocess.check_output(["git", "--no-lazy-fetch", "--no-replace-objects", *args],
                                       cwd=root, text=True, timeout=15).strip()
    require(git("rev-parse", "HEAD") == new and git("rev-parse", "HEAD^") == old
            and not git("status", "--porcelain"), "Require the exact clean repair commit")
    changed = set(git("diff", "--name-only", old, new).splitlines())
    require(bool(changed) and changed <= REPAIR_FILES, "Changes outside the infrastructure repair")
    require(proof["base"] == old and proof["commit"] == new and proof["tree"] == git("rev-parse", "HEAD^{tree}")
            and proof["verified"] is True and proof["browser_controls"] is True
            and proof["application"] == 333 and proof["intake"] == 7 and proof["agents"] >= 125,
            "Missing or mismatched repair verification")
    return changed


def exhausted_checks(steps, handoff):
    """Recognize a terminal test failure, never an earlier failure followed by a different stop."""
    cap = handoff["max_attempts"]
    proposals = [s for s in steps if s["step"] == "implement"]
    if (len(proposals) != cap or any(s["step"] in ("review", "review_static", "integrate")
                                     or s["status"] == "blocked" for s in steps)):
        return False
    if any(s["task_id"] != handoff["task"] or s["attempt"] != i
           for i, s in enumerate(proposals, 1)):
        return False
    final = proposals[-1]
    tail = [s for s in steps[steps.index(final)+1:] if s["step"] != "browser_probe"]
    if len(tail) != 2:
        return False
    failed, stop = tail
    return (final["status"] == "passed" and failed["step"] == "sandbox" and failed["status"] == "failed"
            and failed["reason"] == "test_failed" and failed["task_id"] == handoff["task"]
            and failed["details"].get("base") == handoff["base_commit"]
            and failed["details"].get("candidate") == final["details"].get("candidate")
            and bool(final["details"].get("candidate"))
            and stop["step"] == "route_model" and stop["status"] == "failed"
            and stop["task_id"] == handoff["task"] and stop["reason"] == "ValueError"
            and stop["details"].get("attempt_number") == cap + 1)


def exhausted_review(steps, handoff, checkpoint):
    """A failed review transport or location cannot turn a provisional candidate into a pass."""
    proposals = [s for s in steps if s["step"] == "implement"]
    if (not checkpoint or len(proposals) != handoff["max_attempts"] or
            any(s["task_id"] != handoff["task"] or s["attempt"] != i
                for i, s in enumerate(proposals, 1)) or
            any(s["step"] in ("integrate", "test_wave", "test_browser") for s in steps)):
        return False
    final = proposals[-1]
    tail = steps[steps.index(final):]
    if [s["step"] for s in tail] != ["implement", "sandbox", "review_static", "review"]:
        return False
    candidate = final["details"].get("candidate")
    if (not candidate or any(s["task_id"] != handoff["task"] or s["details"].get("candidate") != candidate
                             for s in tail) or [s["status"] for s in tail] != ["passed"]*3 + ["failed"] or
            tail[-1]["reason"] != "ValueError" or tail[-1]["details"].get("findings") or
            any(s["step"] == "review" and s["status"] == "passed" for s in steps)):
        return False
    payload = checkpoint["payload"]
    receipt = payload["receipt"]
    return (policy.digest(payload) == checkpoint["digest"] and policy.digest(payload["edits"]) == candidate
            and receipt["candidate"] == candidate and receipt["passed"] and "review" not in receipt
            and receipt["task"] == handoff["task"] and receipt["base"] == handoff["base_commit"]
            and receipt["acceptance_ids"] == [c["id"] for c in handoff["checks"]])


def exhausted_response(steps, handoff):
    """A failed response after a test failure and a timeout is an exhausted implementation."""
    proposals = [s for s in steps if s["step"] == "implement"]
    cap = handoff["max_attempts"]
    if (cap != 3 or len(proposals) != cap or any(s["step"] in ("review", "review_static", "integrate")
                                                   or s["status"] == "blocked" for s in steps)):
        return False
    if any(s["task_id"] != handoff["task"] or s["attempt"] != i
           for i, s in enumerate(proposals, 1)):
        return False
    final = proposals[-1]
    tail = steps[steps.index(final)+1:]
    if (final["status"] != "failed" or final["reason"] != "invalid_model_response" or
            not any(v.get("code") == "invalid_json" for v in final["details"].get("validation", [])) or
            len(tail) != 1 or tail[0]["step"] != "route_model" or tail[0]["task_id"] != handoff["task"]
            or tail[0]["status"] != "failed" or tail[0]["reason"] != "ValueError"
            or tail[0]["details"].get("attempt_number") != cap+1):
        return False
    tests = [s for s in steps if s["step"] == "sandbox"]
    if len(tests) != 2 or [s["reason"] for s in tests] != ["test_failed", "TimeoutExpired"]:
        return False
    return all(s["status"] == "failed" and s["task_id"] == handoff["task"] and p["status"] == "passed"
               and s["details"].get("base") == handoff["base_commit"]
               and s["details"].get("candidate") == p["details"].get("candidate")
               and bool(p["details"].get("candidate")) for p, s in zip(proposals[:2], tests))


def verify_history(db, row, owner, approved):
    require(row and row["mode"] == "plan" and row["approved_by"] == (owner if approved else None)
            and not row["paused"] and row["spec"] and row["spec_hash"] == policy.digest(row["spec"])
            and row["policy_hash"] == row["spec"]["policy_hash"], "Invalid or revoked authorization")
    steps = db.execute("""SELECT step,status,details,reason,task_id,attempt FROM planner_steps WHERE run_id=%s ORDER BY id""",
                       (row["id"],)).fetchall()
    reviews = [s for s in steps if s["step"] == "model" and s["details"].get("capability") == "handoff_review"]
    require(reviews and reviews[-1]["status"] == "passed" and reviews[-1]["details"].get("decision") == "pass"
            and any(s["step"] == "validate" and s["status"] == "passed" for s in steps),
            "Missing independent plan review")
    require(not db.execute("SELECT 1 FROM run_log WHERE run_id=%s", (row["id"],)).fetchone()
            and not db.execute("SELECT 1 FROM build_waves WHERE run_id=%s", (row["id"],)).fetchone(),
            "Prior delivery, hold or completed wave")
    if approved:
        require(not any(s["status"] == "waiting" and s["step"] in ("approve","build","review","review_static")
                        for s in steps), "Original run requires an owner decision")
        integrity = any(s["step"] == "review_static" and s["reason"] == "test_integrity" for s in steps)
        handoff = row["spec"]["execution"]["waves"][0]["handoffs"][0]
        exhausted = exhausted_checks(steps, handoff) or exhausted_response(steps, handoff)
        if not exhausted and not integrity and steps[-1]["step"] == "review":
            checkpoint = db.execute("SELECT payload,digest FROM build_checkpoints WHERE run_id=%s AND task_id=%s",
                                    (row["id"], handoff["task"])).fetchone()
            exhausted = exhausted_review(steps, handoff, checkpoint)
        require(sum(s["step"] == "approve" and s["status"] == "passed" for s in steps) == 1
                and any(s["step"] == "build" and s["status"] == "failed" for s in steps)
                and (integrity or exhausted)
                and not any(s["step"] in ("publish","watch","recheck","hawkeye") for s in steps),
                "Missing original approval or qualifying failure")
    else:
        require(not any(s["step"] in ("build","implement","publish") or s["status"] in ("failed","blocked")
                        for s in steps), "Fresh run has a hold or a prior build")


def record(planner, args, spec):
    """Validate a current explicit owner decision inside the normal approval transaction."""
    require(args.continuation and args.repair_proof, "Require the previous run and verified repair")
    schema, old_id, old_hash = args.continuation
    require(re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema) and all(
        re.fullmatch(r"[0-9a-f]{64}", v) for v in (old_id, old_hash)), "Invalid history references")
    db = planner.db
    target = db.execute("SELECT current_schema() AS name").fetchone()["name"]
    require(schema != target and old_id != planner.id and old_hash != args.hash, "Require a new run and hash")
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (old_id,))
    fresh = db.execute("SELECT * FROM planner_runs WHERE id=%s FOR UPDATE NOWAIT", (planner.id,)).fetchone()
    verify_history(db, fresh, args.owner, False)
    require(fresh["spec"] == spec and fresh["spec_hash"] == args.hash, "Fresh approval mismatch")
    new_policies = fingerprints(db, planner.scope, spec)
    db.execute("SELECT set_config('search_path',%s,true)", (schema,))
    old = db.execute("SELECT * FROM planner_runs WHERE id=%s FOR UPDATE NOWAIT", (old_id,)).fetchone()
    verify_history(db, old, args.owner, True)
    require(old["spec_hash"] == old_hash and old["scope"] == planner.scope
            and old["request_id"] == fresh["request_id"] and old["revision"] == fresh["revision"],
            "Original approval identity changed")
    require(not db.execute("SELECT 1 FROM run_log WHERE run_id=%s AND event_key='approval_continuity'",
                           (old_id,)).fetchone(), "Original retry already spent")
    old_policies = fingerprints(db, planner.scope, old["spec"])
    prior = db.execute("SELECT * FROM approval_continuity WHERE target_run=%s", (old_id,)).fetchone()
    if prior:
        previous = prior["decision"]
        require(prior["digest"] == policy.digest(previous) and previous["target_hash"] == old_hash
                and previous["target_run"] == old_id and previous["owner"] == args.owner == prior["owner"]
                and previous["source_run"] == prior["source_run"] and previous["mode"] == "explicit_owner_retry"
                and previous["target_base"] == old["spec"]["commit"]
                and previous["request_id"] == old["request_id"] and previous["revision"] == old["revision"]
                and previous["current_policies"] == {k: policy.digest(v) for k, v in old_policies.items()}
                and previous["contract"] == policy.digest(contract(old["spec"])),
                "Invalid previous continuity record")
    proof = json.loads(args.repair_proof.read_text())
    changed = proof_for(old["spec"]["commit"], spec["commit"], proof)
    require(contract(old["spec"]) == contract(spec), "Changed scope, requirements or checks")
    require(comparable(old_policies, changed) == comparable(new_policies, changed), "Changed permissions")
    require(new_policies["tester"]["grants"]["qa_test"]["settings"].get("browser") == "job_export",
            "Missing independent browser gate")
    require(new_policies["planner"]["paths"] == old_policies["planner"]["paths"],
            "Changed repository scope")
    decision = {"mode": "explicit_owner_retry", "source_run": old_id, "source_hash": old_hash,
                "source_base": old["spec"]["commit"], "target_run": planner.id, "target_hash": args.hash,
                "target_base": spec["commit"], "request_id": fresh["request_id"], "revision": fresh["revision"],
                "owner": args.owner, "contract": policy.digest(contract(spec)), "repair": policy.digest(proof),
                "prior_policies": {role: policy.digest(value) for role,value in old_policies.items()},
                "current_policies": {role: policy.digest(value) for role,value in new_policies.items()}}
    digest = policy.digest(decision)
    params = (old_id,planner.id,args.owner,Jsonb(decision),digest)
    statement = "INSERT INTO approval_continuity(source_run,target_run,owner,decision,digest) VALUES (%s,%s,%s,%s,%s)"
    db.execute("""INSERT INTO run_log(run_id,event_key,event,details)
                  VALUES (%s,'approval_continuity','approval_continuity',%s)""",
               (old_id, Jsonb({"target_run": planner.id, "target_hash": args.hash, "digest": digest})))
    db.execute("SELECT set_config('search_path',%s,true)", (target,))
    db.execute(statement, params)
    return digest
