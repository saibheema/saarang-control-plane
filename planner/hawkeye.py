"""Operator-imported evidence from an independently run, approved Hawkeye workflow."""
import json
import re
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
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
    if not spec.get("hawkeye_public_key"):
        raise PermissionError("Replan with a pinned Hawkeye verifier key")
    waves = db.execute("SELECT * FROM build_waves WHERE run_id=%s ORDER BY wave", (run_id,)).fetchall()
    if not waves or len(waves) != len(spec["execution"]["waves"]):
        raise ValueError("Require a complete verified build")
    edits = {}
    for index, wave in enumerate(waves, start=1):
        if wave["wave"] != index or policy.digest(wave["edits"]) != wave["digest"]:
            raise PermissionError("Changed wave")
        edits.update(wave["edits"])
    final = waves[-1]["receipts"][-1]
    if (not final["passed"] or not final["security"]["passed"]
            or set(final.get("acceptance_ids", [])) != {c["id"] for c in spec["acceptance"]}
            or set(final.get("independent_cases", {})) != set(spec["task_order"])):
        raise PermissionError("Require a verified candidate with all acceptance evidence")
    return {"run_id": run_id, "request_id": row["request_id"], "revision": row["revision"],
            "spec_hash": row["spec_hash"], "script_id": script, "commit": spec["commit"],
            "candidate": policy.digest(edits), "snapshot": final["candidate"],
            "acceptance": spec["acceptance"], "public_key": spec["hawkeye_public_key"]}


def signed_bytes(report):
    """Sign the exact acceptance result, including its identity, time and manifest."""
    fields = ("id", "scriptId", "status", "completedAt", "evidence")
    return json.dumps({field: report[field] for field in fields}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True).encode()


def authenticate(expected, report):
    signature = report.get("signature")
    if not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{128}", signature):
        raise PermissionError("Require a signed Hawkeye export")
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(expected["public_key"]))
        key.verify(bytes.fromhex(signature), signed_bytes(report))
    except (InvalidSignature, ValueError) as error:
        raise PermissionError("Hawkeye signature does not match the approved verifier") from error


def validate(expected, report, earliest):
    """Verify the approved workflow and all independently observed acceptance checks."""
    if not isinstance(report, dict) or report.get("status") != "success":
        raise ValueError("Hawkeye did not report success")
    if (report.get("scriptId") != expected["script_id"] or not isinstance(report.get("id"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", report["id"])):
        raise ValueError("Wrong workflow or missing Hawkeye run ID")
    completed = report.get("completedAt")
    if type(completed) is not int or not earliest <= completed <= int(datetime.now(timezone.utc).timestamp()*1000):
        raise ValueError("Require fresh, completed evidence")
    evidence = report.get("evidence")
    if (not isinstance(evidence, dict) or evidence.keys() != {"manifest_digest", "checks"}
            or evidence.get("manifest_digest") != policy.digest(expected)):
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
    authenticate(expected, report)
    return {"hawkeye_run": report["id"], "completed_at": completed,
            "manifest_digest": policy.digest(expected), "checks": results, "signature": report["signature"]}


def record(db, run_id, report):
    with Trace(db, run_id).step("hawkeye") as step:
        expected = manifest(db, run_id)
        created = db.execute("SELECT max(created_at) AS created FROM build_waves WHERE run_id=%s",
                             (run_id,)).fetchone()["created"]
        receipt = validate(expected, report, int(created.timestamp()*1000))
        with db.transaction():
            inserted = db.execute("""INSERT INTO hawkeye_verdicts(run_id,external_run,receipt,digest)
                          VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                                  (run_id, receipt["hawkeye_run"], Jsonb(receipt), policy.digest(receipt)))
            if not inserted.rowcount and not db.execute(
                    "SELECT 1 FROM hawkeye_verdicts WHERE run_id=%s", (run_id,)).fetchone():
                raise PermissionError("Hawkeye run already belongs to another build")
            if require(db, run_id) != receipt:
                raise PermissionError("Different evidence already recorded")
        step.details.update(hawkeye_run=receipt["hawkeye_run"], checks=len(receipt["checks"]))
        return receipt


def require(db, run_id):
    row = db.execute("SELECT receipt,digest FROM hawkeye_verdicts WHERE run_id=%s", (run_id,)).fetchone()
    if not row or policy.digest(row["receipt"]) != row["digest"]:
        raise PermissionError("Require independent Hawkeye evidence before publication")
    expected = manifest(db, run_id)
    receipt = row["receipt"]
    if receipt["manifest_digest"] != policy.digest(expected):
        raise PermissionError("Hawkeye evidence is stale")
    # Recheck the signed content at publication, even if the database digest was replaced.
    report = {"id": receipt["hawkeye_run"], "scriptId": expected["script_id"], "status": "success",
              "completedAt": receipt["completed_at"], "signature": receipt.get("signature"),
              "evidence": {"manifest_digest": receipt["manifest_digest"], "checks": receipt["checks"]}}
    authenticate(expected, report)
    return receipt
