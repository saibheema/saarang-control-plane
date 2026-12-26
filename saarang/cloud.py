"""GitHub-hosted fixture execution with a durable dispatch record."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from . import fixture

REPO = "saibheema/saarang-control-plane"
BASE = f"repos/{REPO}"
WORKFLOW = f"{BASE}/actions/workflows/fixture.yml"
RUNS = f"{BASE}/actions/runs"


class CloudError(RuntimeError):
    pass


def gh(*args, payload=None):
    binary = shutil.which("gh", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
    if not binary:
        raise CloudError("Install and sign in to GitHub CLI")
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_HOST="github.com")
    command = [binary, *args]
    if payload is not None:
        command.extend(["--input", "-"])
    result = subprocess.run(command, input=json.dumps(payload) if payload is not None else "",
                            text=True, capture_output=True, timeout=15, env=env)
    if result.returncode:
        raise CloudError("GitHub request failed. Check CLI sign-in and repository access.")
    return result.stdout


def api(path, payload=None):
    output = gh("api", path, payload=payload)
    return json.loads(output) if output.strip() else {}


def checked_run(record, run):
    if (run["event"] != "workflow_dispatch" or run["head_branch"] != "main"
            or run["path"].split("@")[0] != ".github/workflows/fixture.yml"
            or run["display_title"] != "Saarang " + record["request"]
            or run["head_sha"] != record["head"]):
        raise CloudError("GitHub run identity mismatch")
    if type(run["id"]) is not int or run["id"] < 1:
        raise CloudError("Invalid run identifier")
    if record["run"] and run["id"] != record["run"]:
        raise CloudError("Unexpected run identifier")
    return run


def download(record):
    with tempfile.TemporaryDirectory() as root:
        gh("run", "download", str(record["run"]), "--repo", REPO,
           "--name", "fixture-evidence", "--dir", root)
        path = Path(root) / "evidence.json"
        if path.is_symlink() or path.stat().st_size > 65536:
            raise CloudError("Invalid evidence file")
        payload = json.loads(path.read_text())
    if any(payload.get(k) != record[k] for k in ("request", "run", "head")):
        raise CloudError("Evidence does not match the cloud run")
    evidence = payload["evidence"]
    if evidence.get("passed") is not True or not fixture.valid(evidence):
        raise CloudError("Cloud verification failed")
    return {**evidence, "cloud": {k: record[k] for k in ("request", "run", "head")}}


def find_run(record):
    if record["run"]:
        return checked_run(record, api(f"{RUNS}/{record['run']}"))
    runs = api(f"{WORKFLOW}/runs?event=workflow_dispatch&branch=main&per_page=100")
    matches = [run for run in runs["workflow_runs"]
               if run["display_title"] == "Saarang " + record["request"]]
    if len(matches) > 1:
        raise CloudError("Ambiguous dispatch, inspect GitHub Actions")
    return checked_run(record, matches[0]) if matches else None


def cancel(record):
    """An ambiguous or unfinished dispatch stays pending until confirmed terminal."""
    run = find_run(record)
    if not run:
        return False
    if run["status"] == "completed":
        return True
    api(f"{RUNS}/{run['id']}/cancel", {})
    return False


def dispatch(store, token, active):
    head = api(f"{BASE}/commits/main")["sha"]
    if not re.fullmatch("[0-9a-f]{40}", head):
        raise CloudError("Invalid source commit")
    request_id = uuid.uuid4().hex
    if not active():
        raise CloudError("Claim revoked before dispatch")
    record = store.reserve_cloud(token, request_id, head)
    result = api(f"{WORKFLOW}/dispatches", {"ref": "main", "inputs": {"request": request_id}})
    if result.get("workflow_run_id"):
        record["run"] = result["workflow_run_id"]
        store.link_cloud(request_id, record["run"])
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if not active():
            raise CloudError("Claim revoked")
        run = find_run(record)
        if run and not record["run"]:
            record["run"] = run["id"]
            store.link_cloud(request_id, record["run"])
        if run and run["status"] == "completed":
            store.finish_cloud(request_id, run["conclusion"])
            if run["conclusion"] != "success":
                raise CloudError("Cloud worker ended without success")
            return download(record)
        time.sleep(3)
    raise CloudError("Cloud worker timed out")
