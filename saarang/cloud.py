"""GitHub-hosted fixture execution with a durable dispatch record."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from contextvars import ContextVar
from pathlib import Path

from . import fixture

REPO = "saibheema/saarang-control-plane"
REF = "saarang-worker-v1"
WORKER_SHA = "e59ee886a0a0586557e5933a53f4715dac450b40"
BASE = f"repos/{REPO}"
WORKFLOW = f"{BASE}/actions/workflows/fixture.yml"
RUNS = f"{BASE}/actions/runs"
shutdown_deadline = ContextVar("shutdown_deadline", default=None)


class CloudError(RuntimeError):
    pass


class IdentityMismatch(CloudError):
    pass


class IncompletePages(CloudError):
    def __init__(self, output):
        super().__init__("Incomplete workflow pages")
        self.output = output


class PartialListing(CloudError):
    def __init__(self, matches, unresolved=None):
        super().__init__("Incomplete or inconsistent workflow enumeration")
        self.matches = matches
        self.unresolved = unresolved or []


def locked_request(command, payload, env, lock_fd, timeout):
    """The host bounds the entire process group. The supervisor covers host failure."""
    supervisor = Path(__file__).with_name("locked_cli.py")
    deadline = time.monotonic() + timeout
    command = [sys.executable, "-I", str(supervisor), str(deadline), str(lock_fd), *command]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, env=env, pass_fds=(lock_fd,), start_new_session=True) as process:
        try:
            output, error = process.communicate(payload, timeout=max(0, deadline-time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, output, error)


def gh(*args, payload=None, lock_fd=None):
    binary = shutil.which("gh", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
    if not binary:
        raise CloudError("Install and sign in to GitHub CLI")
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_HOST="github.com")
    command = [binary, *args]
    if payload is not None:
        command.extend(["--input", "-"])
    deadline = shutdown_deadline.get()
    timeout = min(15, deadline-time.monotonic()) if deadline is not None else 15
    if timeout <= 0:
        raise CloudError("Shutdown deadline reached")
    body = json.dumps(payload) if payload is not None else ""
    try:
        if lock_fd is None:
            result = subprocess.run(command, input=body, text=True, capture_output=True,
                                    timeout=timeout, env=env)
        else:
            result = locked_request(command, body, env, lock_fd, timeout)
    except subprocess.TimeoutExpired as error:
        if "--slurp" in args and error.stdout:
            raise IncompletePages(error.stdout) from error
        raise CloudError("GitHub CLI timed out") from error
    if result.returncode:
        if "--slurp" in args and result.stdout:
            raise IncompletePages(result.stdout)
        raise CloudError("GitHub request failed. Check CLI sign-in and repository access.")
    return result.stdout


def api(path, payload=None, lock_fd=None):
    output = gh("api", path, payload=payload, lock_fd=lock_fd)
    return json.loads(output) if output.strip() else {}


def check_run_id(identifier):
    if type(identifier) is not int or not 1 <= identifier < 2**63:
        raise CloudError("Invalid run identifier")
    return identifier


def checked_run(record, run, verify_head=True):
    if (not isinstance(run, dict) or not isinstance(run.get("path"), str)
            or not isinstance(run.get("status"), str)
            or (run["status"] == "completed" and not isinstance(run.get("conclusion"), str))):
        raise CloudError("Invalid workflow response")
    if type(run.get("run_attempt")) is not int or not 1 <= run["run_attempt"] < 2**63:
        raise CloudError("Invalid workflow attempt")
    if any(not isinstance(run.get(key), str) or not run[key].strip()
           for key in ("head_branch", "head_sha", "event", "display_title", "path")):
        raise CloudError("Malformed workflow identity")
    if not re.fullmatch("[0-9a-f]{40}", run["head_sha"]):
        raise CloudError("Malformed workflow commit")
    if run["status"] == "completed" and run["conclusion"] not in (
            "success", "cancelled", "failure", "timed_out", "skipped",
            "neutral", "action_required", "stale", "startup_failure"):
        raise CloudError("Unknown workflow conclusion")
    ref = record.get("ref", REF)
    check_run_id(run["id"])
    if record["run"] and run["id"] != record["run"]:
        raise CloudError("Unexpected run identifier")
    refs = ("main", REF) if ref == "legacy" else (ref,)
    if (run["event"] != "workflow_dispatch" or run["head_branch"] not in refs
            or run["path"].split("@")[0] != ".github/workflows/fixture.yml"
            or run["display_title"] != "Saarang " + record["request"]
            or run["head_sha"] != record["head"]):
        raise IdentityMismatch("GitHub run identity mismatch")
    return run


def observed_identity(record, run):
    """Validate the run and attempt independently of the provider's status fields."""
    return checked_run(record, {**run, "status": "unknown", "conclusion": None})


def preserve_observation(store, record, raw):
    if not isinstance(raw, dict) or raw.get("id") != record["run"]:
        return
    title = raw.get("display_title")
    if (not isinstance(title, str) or not title.strip() or title == "Saarang " + record["request"]
            or raw["id"] in store.duplicate_ids(record["request"])):
        store.record_unresolved(record["request"], raw)
    elif raw["id"] == store.cloud_candidate(record["request"]):
        store.record_observations(record["request"], [raw], associate=False)
    try:
        verified = observed_identity(record, raw)
    except IdentityMismatch:
        # The caller preserves the original error, including malformed provider responses.
        return
    store.observe_matches(record["request"], [verified])


def download(record):
    with tempfile.TemporaryDirectory() as root:
        gh("run", "download", str(record["run"]), "--repo", REPO,
           "--name", "fixture-evidence", "--dir", root)
        path = Path(root) / "evidence.json"
        if path.is_symlink() or path.stat().st_size > 65536:
            raise CloudError("Invalid evidence file")
        payload = json.loads(path.read_text())
    check_run_id(payload.get("run"))
    if any(payload.get(k) != record[k] for k in ("request", "run", "head")):
        raise CloudError("Evidence does not match the cloud run")
    evidence = payload["evidence"]
    if evidence.get("passed") is not True or not fixture.valid(evidence):
        raise CloudError("Cloud verification failed")
    return {**evidence, "cloud": {k: record[k] for k in ("request", "run", "head")}}


def partial_pages(output):
    """Read complete JSON objects from a truncated paginated CLI response."""
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    raw = output.lstrip()
    if not raw.startswith("["):
        raise CloudError("Invalid workflow list")
    decoder = json.JSONDecoder()
    pages = []
    raw = raw[1:].lstrip()
    while raw:
        try:
            page, end = decoder.raw_decode(raw)
        except ValueError:
            array = re.search(r'"workflow_runs"\s*:\s*\[', raw)
            if array:
                entries = []
                items = raw[array.end():].lstrip()
                while items:
                    try:
                        entry, end = decoder.raw_decode(items)
                    except ValueError:
                        break
                    entries.append(entry)
                    items = items[end:].lstrip()
                    if not items.startswith(","):
                        break
                    items = items[1:].lstrip()
                pages.append({"workflow_runs": entries})
            break
        pages.append(page)
        raw = raw[end:].lstrip()
        if not raw.startswith(","):
            break
        raw = raw[1:].lstrip()
    return pages


def matching_runs(record, absence_check=False, store=None):
    ref = record.get("ref", REF)
    if ref == "legacy" and not absence_check:
        raise CloudError("Unbound historical dispatch. Identify the run before recovery.")
    branch = "" if ref == "legacy" else "&branch=" + ref
    failed = False
    try:
        output = gh("api", "--paginate", "--slurp",
                    f"{WORKFLOW}/runs?event=workflow_dispatch{branch}&per_page=100")
    except IncompletePages as error:
        output = error.output
        failed = True
    try:
        pages = json.loads(output)
    except ValueError:
        pages = partial_pages(output)
        failed = True
    if not isinstance(pages, list) or not pages:
        raise CloudError("Invalid workflow list")
    valid = [page for page in pages if isinstance(page, dict) and isinstance(page.get("workflow_runs"), list)]
    entries = [run for page in valid for run in page["workflow_runs"]]
    incomplete = failed or len(valid) != len(pages) or any(
        type(page.get("total_count")) is not int or page["total_count"] != len(entries)
        for page in valid)
    ids = set()
    excluded = store.excluded_ids(record["request"]) if store else set()
    if store:
        known = set(store.duplicate_ids(record["request"])) | {record["run"]}
        candidate = store.cloud_candidate(record["request"])
        observations = []
        for entry in entries:
            if not isinstance(entry, dict) or type(entry.get("id")) is not int or not 1 <= entry["id"] < 2**63:
                continue
            title = entry.get("display_title")
            if entry["id"] not in excluded and (entry["id"] in known or not isinstance(title, str)
                                                or not title.strip() or title == "Saarang " + record["request"]):
                observations.append(entry)
            elif entry["id"] == candidate:
                store.record_observations(record["request"], [entry], associate=False)
        store.record_observations(record["request"], observations)
    matches = []
    unresolved = []
    for entry in entries:
        try:
            identifier = check_run_id(entry["id"])
            if identifier in ids:
                incomplete = True
            ids.add(identifier)
            if not isinstance(entry.get("display_title"), str) or not entry["display_title"].strip():
                if identifier in excluded:
                    continue
                incomplete = True
                unresolved.append(identifier)
                continue
            if entry["display_title"] == "Saarang " + record["request"]:
                try:
                    matches.append(checked_run(record, entry))
                except IdentityMismatch:
                    if identifier not in excluded:
                        raise
        except (CloudError, KeyError, TypeError):
            incomplete = True
            if (isinstance(entry, dict) and entry.get("display_title") == "Saarang " + record["request"]
                    and type(entry.get("id")) is int and 1 <= entry["id"] < 2**63):
                unresolved.append(entry["id"])
                try:
                    matches.append(observed_identity(record, entry))
                except (CloudError, KeyError, TypeError):
                    continue
    if incomplete:
        raise PartialListing(matches, unresolved)
    return matches


def find_run(record, verify_head=True, absence_check=False, store=None):
    if record["run"]:
        raw = api(f"{RUNS}/{record['run']}")
        try:
            run = checked_run(record, raw, verify_head)
        except CloudError:
            if store:
                preserve_observation(store, record, raw)
            raise
        if store:
            store.observe_matches(record["request"], [run])
        return run
    try:
        matches = matching_runs(record, absence_check, store)
    except PartialListing as error:
        if store:
            store.observe_matches(record["request"], error.matches, error.unresolved)
        raise
    if store and matches and not store.observe_matches(record["request"], matches):
        raise CloudError("Workflow attempt regressed")
    if len(matches) > 1:
        if store:
            store.record_duplicates(record["request"], matches)
        raise CloudError("Ambiguous dispatch, inspect GitHub Actions")
    return checked_run(record, matches[0], verify_head) if matches else None


def resolve_legacy(store, record, run_id):
    if record["ref"] != "legacy" or record["run"]:
        raise CloudError("Expected an unbound historical dispatch")
    run = find_run({**record, "run": check_run_id(run_id)}, store=store)
    if not store.observe_matches(record["request"], [run]):
        raise CloudError("Workflow attempt regressed")
    candidate = store.cloud_candidate(record["request"])
    if candidate and candidate != run_id:
        try:
            observed = find_run({**record, "run": candidate}, store=store)
        except IdentityMismatch:
            pass
        else:
            store.observe_matches(record["request"], [observed])
    store.bind_legacy_run(record["request"], run)


def recover(record, active=None, store=None):
    if store:
        store.reopen_cloud(record["request"])
    if record["head"] != WORKER_SHA:
        raise CloudError("Evidence is from an obsolete worker commit")
    run = find_run(record, store=store)
    if store and not store.observe_attempt(run):
        raise CloudError("Workflow attempt regressed")
    if store:
        candidate = store.cloud_candidate(record["request"])
        if candidate and candidate != run["id"]:
            try:
                related = find_run({**record, "run": candidate}, store=store)
            except IdentityMismatch:
                pass
            else:
                store.observe_matches(record["request"], [related])
                raise CloudError("Additional candidate requires reconciliation")
    if store and record.get("ref") == "legacy":
        store.bind_legacy_ref(record["request"], run["head_branch"])
        record = {**record, "ref": run["head_branch"], "historical": True}
    if run["status"] != "completed" or run["conclusion"] != "success" or run.get("run_attempt") != 1:
        raise CloudError("Previous run is no longer a successful first attempt")
    if active and not active():
        raise CloudError("Claim revoked")
    try:
        return download(record)
    finally:
        if store:
            confirm_completion(store, record, active)
        else:
            final = find_run(record)
            if final["status"] != "completed" or final["conclusion"] != "success" or final.get("run_attempt") != 1:
                raise CloudError("Run changed during evidence retrieval")


def cancel(record, store=None):
    """Cancel reachable runs independently and fail closed on incomplete observations."""
    if not record["sent"]:
        return "not dispatched"
    if record.get("ref") == "legacy" and not record["run"]:
        if store:
            cancel_verified_legacy_runs(record, store)
        raise CloudError("Use link-legacy to identify the historical run")
    candidate_error = False
    historical = record.get("historical") or record.get("ref") == "legacy"
    identified = None
    if store and record.get("ref") == "legacy":
        candidate = store.cloud_candidate(record["request"])
        if candidate and not store.observed_ref(candidate):
            try:
                verified = find_run({**record, "run": candidate}, store=store)
            except IdentityMismatch:
                pass
            except (CloudError, OSError, ValueError, KeyError, TypeError):
                candidate_error = True
            else:
                store.observe_matches(record["request"], [verified])
    if record.get("ref") == "legacy" and record["run"] and store:
        try:
            identified = find_run(record, store=store)
        except (CloudError, OSError, TypeError, KeyError, ValueError):
            # The primary identity is unresolved. Continue cancelling independently verified runs.
            secondary = set(store.duplicate_ids(record["request"]))
            if candidate:
                secondary.add(candidate)
            for other in secondary - {record["run"]}:
                ref = store.observed_ref(other) or "legacy"
                try:
                    match = find_run({**record, "ref": ref, "run": other}, store=store)
                    store.observe_matches(record["request"], [match])
                    if match["status"] != "completed":
                        request_cancellation(other, store)
                except (CloudError, OSError, TypeError, KeyError, ValueError):
                    continue
            return None
        store.observe_attempt(identified)
        if not candidate_error:
            store.bind_legacy_ref(record["request"], identified["head_branch"])
        record = {**record, "ref": identified["head_branch"]}
    if record["run"] and not store:
        run = find_run(record)
        if run["status"] == "completed":
            return run["conclusion"]
        request_cancellation(run["id"], store)
        return None
    known = set(store.duplicate_ids(record["request"])) if store else set()
    if record["run"]:
        known.add(record["run"])
    candidate = store.cloud_candidate(record["request"]) if store else None
    pending = candidate_error
    refs = {record.get("ref", REF)}
    if store and historical:
        refs.update(("main", REF))
    matches = []
    for ref in sorted(refs):
        try:
            batch = matching_runs({**record, "ref": ref, "run": None}, store=store)
        except PartialListing as error:
            if store:
                store.observe_matches(record["request"], error.matches, error.unresolved)
                known.update(error.unresolved)
            if not known and not candidate and not error.matches and not matches:
                raise
            pending = True
            batch = error.matches
        except (CloudError, OSError, ValueError, TypeError, KeyError):
            if not known and not candidate and not matches:
                raise
            pending = True
            continue
        if store and batch and not store.observe_matches(record["request"], batch):
            pending = True
        matches.extend(batch)
    if identified and not any(item["id"] == identified["id"] and same_status(item, identified)
                              for item in matches):
        pending = True
    listed = {}
    discovered = {item["id"] for item in matches} | known
    if candidate:
        discovered.add(candidate)
    if store and len(discovered) > 1:
        store.record_duplicates(record["request"], matches)
    for item in matches:
        prior = listed.get(item["id"])
        if prior and not same_status(prior, item):
            pending = True
            if prior["status"] != "completed":
                continue
        listed[item["id"]] = item
    ids = known | listed.keys()
    if candidate and candidate not in ids:
        try:
            observed = find_run({**record, "run": candidate}, store=store)
        except IdentityMismatch:
            pass
        except (CloudError, OSError, KeyError, TypeError, ValueError):
            pending = True
        else:
            pending = True
            if ids:
                store.record_duplicates(record["request"], [observed])
            store.observe_matches(record["request"], [observed])
            listed[candidate] = observed
            ids.add(candidate)
    if not ids:
        return None
    if ids - listed.keys():
        pending = True
    if store and len(ids) == 1 and not record["run"] and next(iter(ids)) in listed:
        store.link_cloud(record["request"], next(iter(ids)))
    results = []
    for run_id in sorted(ids):
        observed = listed.get(run_id)
        try:
            if observed and observed["status"] not in ("completed", "unknown"):
                run = observed
            else:
                ref = store.observed_ref(run_id) if store and historical else None
                # Older journals may lack the ref of a secondary run.
                fallback = record.get("ref", REF)
                if historical and run_id != record["run"]:
                    fallback = "legacy"
                identity = {**record, "run": run_id, "ref": ref or fallback}
                raw = api(f"{RUNS}/{run_id}")
                try:
                    run = checked_run(identity, raw)
                except CloudError:
                    if store:
                        preserve_observation(store, identity, raw)
                    raise
                if observed and not same_status(observed, run):
                    pending = True
            if store and not store.observe_attempt(run):
                pending = True
            if store and not record["run"] and len(ids) == 1 and not observed:
                store.link_cloud(record["request"], run["id"])
            if run["status"] != "completed":
                pending = True
                request_cancellation(run_id, store)
            else:
                results.append(run["conclusion"])
        except (CloudError, OSError, ValueError, KeyError, TypeError):
            pending = True
    if store and set(store.duplicate_ids(record["request"])) - ids:
        pending = True
    if pending:
        return None
    return results[0] if len(ids) == 1 else "duplicate runs terminated"


def cancel_verified_legacy_runs(record, store):
    ids = set(store.duplicate_ids(record["request"]))
    candidate = store.cloud_candidate(record["request"])
    if candidate:
        ids.add(candidate)
    for run_id in sorted(ids):
        ref = store.observed_ref(run_id) or "legacy"
        try:
            run = find_run({**record, "run": run_id, "ref": ref}, store=store)
            store.observe_matches(record["request"], [run])
            if run["status"] != "completed":
                request_cancellation(run_id, store)
        except (CloudError, OSError, KeyError, ValueError, TypeError):
            continue


def same_status(first, second):
    return all(first.get(name) == second.get(name) for name in ("status", "conclusion", "run_attempt"))


def request_cancellation(run_id, store):
    if store:
        import fcntl
        with store.path.with_name(store.path.name + ".worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            api(f"{RUNS}/{run_id}/cancel", {}, lock_fd=lock.fileno())
    else:
        api(f"{RUNS}/{run_id}/cancel", {})


def confirm_completion(store, record, active):
    if not active():
        raise CloudError("Claim revoked")
    final = find_run(record, store=store)
    if not store.observe_attempt(final):
        raise CloudError("Workflow attempt regressed")
    if final["status"] != "completed":
        raise CloudError("Run is still active")
    if not active():
        raise CloudError("Claim revoked")
    matches = []
    refs = ("main", REF) if record.get("historical") else (record.get("ref", REF),)
    for ref in refs:
        try:
            batch = matching_runs({**record, "run": None, "ref": ref}, store=store)
        except PartialListing as error:
            store.observe_matches(record["request"], error.matches, error.unresolved)
            raise
        if not store.observe_matches(record["request"], batch):
            raise CloudError("Workflow attempt regressed")
        matches.extend(batch)
    if any(run["id"] != final["id"] for run in matches):
        store.record_duplicates(record["request"], [final, *matches])
        raise CloudError("Multiple matching runs require reconciliation")
    if set(store.duplicate_ids(record["request"])) - {final["id"]}:
        raise CloudError("Previously observed duplicate requires reconciliation")
    if any(run["id"] == final["id"] and not same_status(run, final) for run in matches):
        raise CloudError("Inconsistent workflow status")
    if not any(run["id"] == final["id"] for run in matches):
        raise CloudError("Linked run missing from workflow listing")
    store.finish_cloud(record["request"], final["conclusion"])
    if final["conclusion"] != "success" or final.get("run_attempt") != 1:
        raise CloudError("Run changed during evidence retrieval")


def dispatch(store, token, active, lock_fd):
    head = api(f"{BASE}/commits/{REF}")["sha"]
    if head != WORKER_SHA:
        raise CloudError("Worker tag does not match the approved commit")
    request_id = uuid.uuid4().hex
    if not active():
        raise CloudError("Claim revoked before dispatch")
    record = store.reserve_cloud(token, request_id, head)
    with store.dispatch_lock:
        if not active():
            raise CloudError("Claim revoked before dispatch")
        store.mark_sent(token, request_id)
        result = api(f"{WORKFLOW}/dispatches", {"ref": REF, "inputs": {"request": request_id}},
                     lock_fd=lock_fd)
    if "workflow_run_id" in result:
        record["run"] = check_run_id(result["workflow_run_id"])
        store.record_candidate(request_id, record["run"])
        if not active():
            raise CloudError("Claim revoked")
        initial = find_run(record, store=store)
        store.observe_matches(record["request"], [initial])
        store.link_cloud(request_id, record["run"])
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if not active():
            raise CloudError("Claim revoked")
        run = find_run(record, store=store)
        if run and not store.observe_attempt(run):
            raise CloudError("Workflow attempt regressed")
        if run and not record["run"]:
            record["run"] = run["id"]
            store.link_cloud(request_id, record["run"])
        if run and run["status"] == "completed":
            try:
                if run["conclusion"] != "success" or run.get("run_attempt") != 1:
                    raise CloudError("Cloud worker ended without first-attempt success")
                if not active():
                    raise CloudError("Claim revoked")
                evidence = download(record)
            finally:
                confirm_completion(store, record, active)
            return evidence
        time.sleep(3)
    raise CloudError("Cloud worker timed out")
