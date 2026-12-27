"""Operator-imported evidence from an independently run, approved Hawkeye workflow."""
import re
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from . import policy
from .trace import Trace


def manifest(db, run_id):
    row = db.execute("SELECT * FROM planner_runs WHERE id=%s", (run_id,)).fetchone()
    if not row or not row["approved_by"] or policy.digest(row["spec"]) != row["spec_hash"]:
        raise PermissionError("Require an approved plan")
    spec = row["spec"]
    script = spec.get("hawkeye_script")
    if not script:
        raise ValueError("No Hawkeye workflow selected in the approved plan")
    waves = db.execute("SELECT * FROM build_waves WHERE run_id=%s ORDER BY wave", (run_id,)).fetchall()
    if not waves or len(waves) != len(spec["execution"]["waves"]):
        raise ValueError("Require a complete verified build")
    edits = {}
    for index, wave in enumerate(waves, start=1):
        if wave["wave"] != index or policy.digest(wave["edits"]) != wave["digest"]:
            raise PermissionError("Changed wave")
        edits.update(wave["edits"])
    final = waves[-1]["receipts"][-1]
    if not final["passed"] or not final["security"]["passed"]:
        raise PermissionError("Require a verified candidate")
    return {"run_id": run_id, "request_id": row["request_id"], "revision": row["revision"],
            "spec_hash": row["spec_hash"], "script_id": script, "commit": spec["commit"],
            "candidate": policy.digest(edits), "snapshot": final["candidate"],
            "acceptance": spec["acceptance"]}


def validate(expected, report, earliest):
    """Accept a trusted export only. Never infer a verdict from the developer's output."""
    if not isinstance(report, dict) or report.get("status") != "success":
        raise ValueError("Hawkeye did not report success")
    if report.get("scriptId") != expected["script_id"] or not isinstance(report.get("id"), str) or not             re.fullmatch(r"[A-Za-z0-9_-]{1,128}", report["id"]):
        raise ValueError("Wrong workflow or missing Hawkeye run ID")
    completed = report.get("completedAt")
    if type(completed) is not int or not earliest <= completed <= int(datetime.now(timezone.utc).timestamp()*1000):
        raise ValueError("Require fresh, completed evidence")
    evidence = report.get("evidence")
    if not isinstance(evidence, dict) or evidence.get("manifest_digest") != policy.digest(expected):
        raise ValueError("Evidence does not match this candidate and acceptance contract")
    results = evidence.get("checks")
    required = {check["id"] for check in expected["acceptance"]}
    if not isinstance(results, dict) or not required or results.keys() != required:
        raise ValueError("Incomplete acceptance evidence")
    for check in results.values():
        if (not isinstance(check, dict) or check.keys() != {"passed", "observation_digest"}
                or check["passed"] is not True or not isinstance(check["observation_digest"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", check["observation_digest"])):
            raise ValueError("Failed or incomplete acceptance check")
    return {"hawkeye_run": report["id"], "completed_at": completed,
            "manifest_digest": policy.digest(expected), "checks": results}


def record(db, run_id, report):
    with Trace(db, run_id).step("hawkeye") as step:
        expected = manifest(db, run_id)
        created = db.execute("SELECT max(created_at) AS created FROM build_waves WHERE run_id=%s",
                             (run_id,)).fetchone()["created"]
        receipt = validate(expected, report, int(created.timestamp()*1000))
        with db.transaction():
            db.execute("""INSERT INTO hawkeye_verdicts(run_id,external_run,receipt,digest)
                          VALUES (%s,%s,%s,%s) ON CONFLICT (run_id) DO NOTHING""",
                       (run_id, receipt["hawkeye_run"], Jsonb(receipt), policy.digest(receipt)))
            if require(db, run_id) != receipt:
                raise PermissionError("Different evidence already recorded")
        step.details.update(hawkeye_run=receipt["hawkeye_run"], checks=len(receipt["checks"]))
        return receipt


def require(db, run_id):
    row = db.execute("SELECT receipt,digest FROM hawkeye_verdicts WHERE run_id=%s", (run_id,)).fetchone()
    if not row or policy.digest(row["receipt"]) != row["digest"]:
        raise PermissionError("Require independent Hawkeye evidence before publication")
    if row["receipt"]["manifest_digest"] != policy.digest(manifest(db, run_id)):
        raise PermissionError("Hawkeye evidence is stale")
    return row["receipt"]
