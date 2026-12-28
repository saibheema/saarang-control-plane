"""Optional, local Hawkeye API integration. Run with python -m planner.hawkeye_smoke PATH.

The API is injected in-process against a disposable DB. No HTTP listener or live account.
"""
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from . import policy
from .test_hawkeye import SignedWorkflow, signed
from .workflow_fixture import SOURCE

# Minimum disposable schema for Hawkeye's actual script and run routes.
SCHEMA = """
CREATE TABLE users (id text PRIMARY KEY, email text, password_hash text, created_at bigint, updated_at bigint);
CREATE TABLE scripts (id text PRIMARY KEY, user_id text, org_id text, domain text, name text, description text,
  code text, prompt text, model text, status text, enabled boolean, auto_run boolean, tags jsonb,
  created_at bigint, updated_at bigint);
CREATE TABLE script_versions (id text PRIMARY KEY, script_id text, version integer, code text,
  changed_by text, created_at bigint);
CREATE TABLE run_history (id text PRIMARY KEY, script_id text, user_id text, status text, triggered_by text,
  payload jsonb, idempotency_key text, claimed_at bigint, lease_expires_at bigint, claim_token text,
  worker_id text, attempt_count integer DEFAULT 0, started_at bigint, completed_at bigint, error text,
  screenshot_path text, evidence jsonb, logs jsonb, UNIQUE(user_id,script_id,idempotency_key));
CREATE TABLE audit_log (id text PRIMARY KEY, user_id text, org_id text, action text, domain text,
  resource_id text, payload jsonb, ip_address text, timestamp bigint);
INSERT INTO users VALUES ('synthetic-user','local@example.invalid','disabled',0,0);
"""

API = r"""
import { buildApp } from './apps/api/src/app.ts';
import { readFileSync } from 'node:fs';
import { strict as assert } from 'node:assert';

const input = JSON.parse(readFileSync(0, "utf8"));
const app = await buildApp({logger:false});
const actor = {userId: "synthetic-user", email: "local@example.invalid"};
const headers = {authorization: "Bearer " + app.jwt.sign(actor)};
async function call(method, url, payload, status) {
  const response = await app.inject({method, url, payload, headers});
  assert.equal(response.statusCode, status, method + " " + url + " returned " + response.statusCode);
  return response.json();
}
try {
  if (input.action === 'approve') {
    const script = await call("POST", "/scripts", {domain:"example.invalid", name:"Cart contract",
        code:"verify default cart quantity", prompt:"Verify the initial quantity", model:"synthetic"}, 201);
    await call("POST", "/runs/" + script.id + "/trigger", {}, 409);
    await call("PUT", "/scripts/" + script.id, {status:"approved"}, 200);
    console.log(JSON.stringify({id:script.id}));
  } else {
    const endpoint = "/runs/" + input.script + "/trigger";
    const args = {payload:{manifest_digest:input.evidence.manifest_digest}, idempotencyKey:input.evidence.manifest_digest};
    const queued = await call("POST", endpoint, args, 201);
    assert.equal((await call("POST", endpoint, args, 200)).id, queued.id);
    const run = "/runs/" + queued.id;
    const claim = await call("POST", run + "/claim", {workerId:"fixture-worker"}, 200);
    await call("POST", run + "/claim", {workerId:"other-worker"}, 409);
    await call("POST", run + "/complete", {status:"success",claimToken:"wrong-claim-for-this-run"}, 409);
    await call("POST", run + "/complete", {status:"success",claimToken:claim.claimToken,evidence:input.evidence}, 200);
    const completed = await call("GET", "/runs/id/" + queued.id, undefined, 200);
    assert.equal("claimToken" in completed, false);
    assert.deepEqual(completed.evidence, input.evidence);
    assert.equal(completed.status, "success");
    console.log(JSON.stringify(completed));
  }
} finally {
  await app.close();
}
"""


def check(root, env, payload):
    result = subprocess.run(["node", "--import", "tsx", "--input-type=module", "-e", API],
                            cwd=root, env=env, input=json.dumps(payload), text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError("Hawkeye local API fixture failed. Inspect its local dependencies and schema.")
    return json.loads(result.stdout)


def run(root):
    source = os.environ["SAARANG_PLANNER_DB"]
    params = conninfo_to_dict(source)
    if params.get("host") not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("Require a local disposable PostgreSQL instance")
    name = "hawkeye_smoke_" + uuid4().hex
    admin = psycopg.connect(source, autocommit=True)
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        with psycopg.connect(make_conninfo(source, dbname=name)) as db:
            db.execute(SCHEMA)
        user = quote(params.get("user", "postgres"), safe="")
        password = quote(params.get("password", ""), safe="")
        url = f"postgresql://{user}:{password}@127.0.0.1:{params.get('port', 5432)}/{name}"
        env = {"PATH": os.environ["PATH"], "DATABASE_URL": url, "JWT_SECRET": secrets.token_hex(32)}
        script = check(root, env, {"action": "approve"})["id"]
        fixture = SignedWorkflow()
        try:
            fixture.script_id = script
            fixture.setUp()
            # The observer runs separately on the exact synthetic candidate.
            files = {**SOURCE, **fixture.build_result["edits"]}
            assert fixture.manifest["snapshot"] == policy.digest(files)
            with tempfile.TemporaryDirectory() as tmp:
                for path, content in files.items():
                    (Path(tmp) / path).write_text(content)
                result = subprocess.run([sys.executable, "-I", "-B", "-c",
                                         "import sys; sys.path.insert(0,'.'); from app import value; print(value())"],
                                        cwd=tmp, text=True, capture_output=True, timeout=10, check=True)
            assert result.stdout.strip() == "1"
            observed = {"value": int(result.stdout.strip())}
            evidence = {"manifest_digest": fixture.manifest["manifest_digest"],
                        "checks": {"A1": {"passed": observed["value"] == 1,
                                          "observation_digest": policy.digest(observed)}}}
            report = check(root, env, {"action": "execute", "script": script, "evidence": evidence})
            fixture.import_report(signed(report, fixture.signer))
            assert fixture.build(fixture.checksum)["delivery"]["status"] == "awaiting_review"
            assert len(fixture.repo.writes) == 4
            print("Hawkeye approved workflow, claim, independent check, signed import and synthetic delivery passed.")
        finally:
            fixture.doCleanups()
    finally:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
        admin.close()


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve())
