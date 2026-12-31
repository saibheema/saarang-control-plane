"""Trusted observer. Never imports staged Python; observes via loopback."""
from contextlib import contextmanager
from http.client import HTTPConnection
import ctypes
import json
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
from types import SimpleNamespace
from threading import Thread
from candidate_backing import NEW_RUN, NEXT, SyntheticBacking
from urllib.parse import urlencode

PRIVATE = "PRIVATE_SYNTHETIC_GRAPH_MARKER"
KNOWN = {"job": 41, "revision": 1, "run": "a" * 64}
EXACT_METADATA = {
    "availability": "available",
    "nodes": [{"id": "alpha", "file": "app.py", "symbol": "alpha_fn", "location": "L1"},
              {"id": "beta", "file": "app.py", "symbol": "beta_fn", "location": "L2"}],
    "edges": [{"source": "alpha", "target": "beta"}],
}
UNAVAILABLE = {"availability": "unavailable"}


def supply(backing, projections, channel, index, runner_guards):
    """Own and count every synthetic read outside the untrusted application."""
    with channel, channel.makefile("rb") as incoming:
        while raw := incoming.readline(1024):
            try:
                packet = json.loads(raw)
                if index == 0 and packet == {"op": "snapshot"}:
                    result = backing.snapshot()
                elif runner_guards and index == 0 and packet == {"op": "intake", "job": 41}:
                    backing.intake_reads += 1
                    result = backing.intake_mapping()
                elif runner_guards and index == 0 and packet == {
                        "op": "current_run", "scope": backing.planner_scope,
                        "job": {key: backing.intake_mapping()[key] for key in ("id", "revision", "repository")}}:
                    result = NEXT
                elif runner_guards and index == 2 and packet == {"op": "connection"}:
                    backing.connections += 1
                    result = backing.connections
                elif (runner_guards and index == 2 and set(packet) == {"op", "connection"}
                      and packet["op"] == "repeatable_read" and type(packet["connection"]) is int
                      and 0 < packet["connection"] <= backing.connections):
                    backing.isolated_connections.add(packet["connection"])
                    result = None
                elif (runner_guards and index == 2 and type(packet.get("connection")) is int
                      and 0 < packet["connection"] <= backing.connections
                      and packet == {"op": "reader", "connection": packet["connection"],
                                     "scope": backing.planner_scope, "job": backing.intake_mapping(), "run": NEXT}):
                    backing.repeatable_read_at_lookup.append(packet["connection"] in backing.isolated_connections)
                    backing.record_read(41, 2, NEXT)
                    result = projections[f"41/2/{NEXT}"]
                    if backing.scenario == "intake_change":
                        backing.intake_changed = True
                    elif backing.scenario == "reader_failure":
                        backing.reader_errors += 1
                        result = {"fixture_error": "reader"}
                elif (not runner_guards and index in (1, 2) and set(packet) == {"job", "revision", "run"}
                      and type(packet["job"]) is int and packet["job"] in (41, 77)
                      and type(packet["revision"]) is int and packet["revision"] in (1, 2)
                      and f"{packet['job']}/{packet['revision']}/{packet['run']}" in projections):
                    original = packet == KNOWN
                    if (index == 1) != original:
                        raise ValueError("Unexpected backing channel")
                    backing.record_read(packet["job"], packet["revision"], packet["run"])
                    result = projections.get(f"{packet['job']}/{packet['revision']}/{packet['run']}")
                else:
                    raise ValueError("Unexpected synthetic backing request")
                channel.sendall(json.dumps(result).encode() + b"\n")
            except (ValueError, TypeError, OSError):
                backing.invalid = True
                return


@contextmanager
def serve(scenario, child_source, projections, *, runner_guards=False):
    # Candidate stdout is not evidence. The application cannot access the
    # observer's memory or descriptors through procfs.
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise RuntimeError("Cannot isolate candidate from the Graphify observer")
    backing = SyntheticBacking(scenario)
    pairs = [socket.socketpair() for _ in range(3)]
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        token = secrets.token_urlsafe(24)
        descriptors = [child.fileno() for _, child in pairs]
        try:
            child = subprocess.Popen([sys.executable, "-I", "-B", "-c", child_source],
                                     stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     pass_fds=(listener.fileno(), *descriptors), text=True)
            threads = []
            try:
                for i, (parent_end, child_end) in enumerate(pairs):
                    child_end.close()
                    thread = Thread(target=supply, args=(backing, projections, parent_end, i, runner_guards), daemon=True)
                    thread.start()
                    threads.append(thread)
                with child.stdin:
                    json.dump({"fd": listener.fileno(), "backing": descriptors, "token": token,
                               "runner_guards": runner_guards}, child.stdin)
                listener.close()
                yield SimpleNamespace(port=port, host=f"127.0.0.1:{port}", token=token,
                                      backing=backing, process=child)
                if child.poll() is not None or backing.invalid:
                    raise ValueError("Candidate or its fixture boundary stopped before verification")
            finally:
                # SIGKILL gives staged Python no teardown handler that can run
                # after the trusted observer has checked its response.
                child.kill()
                status = child.wait(timeout=3)
                backing.release.set()
                for thread in threads:
                    thread.join(timeout=1)
                if status != -signal.SIGKILL or backing.invalid or any(t.is_alive() for t in threads):
                    raise ValueError("Candidate exited or violated its fixture boundary")
        finally:
            for pair in pairs:
                for channel in pair:
                    channel.close()


def request_graph(server, query, headers):
    conn = HTTPConnection("127.0.0.1", server.port, timeout=2)
    try:
        conn.request("GET", "/planner/graph?" + urlencode(query), headers=headers)
        res = conn.getresponse()
        raw = res.read(8193)
        return res.status, raw
    finally:
        conn.close()


def malformed_query_controls(server, headers):
    # Only disposable fixed values. The candidate and the test writer choose
    # neither the destination nor the request shape.
    queries = {
        "extra_credential": {**KNOWN, "token": "synthetic-query-value"},
        "duplicate_identity": [*KNOWN.items(), ("job", KNOWN["job"])],
        "missing_identity": {name: value for name, value in KNOWN.items() if name != "revision"},
    }
    observations = {}
    for name, query in queries.items():
        before = server.backing.reads
        status, raw = request_graph(server, query, headers)
        # Compare the actual object members; a duplicate key must not hide
        # an extra value that was present on the wire.
        pairs = json.loads(raw, object_pairs_hook=list) if len(raw) <= 8192 and raw.lstrip().startswith(b"{") else []
        observations[name] = {"status": status, "unavailable_only": pairs == list(UNAVAILABLE.items()),
                              "backing_reads": server.backing.reads - before}
    return observations


def session_usable(server, headers):
    conn = HTTPConnection("127.0.0.1", server.port, timeout=2)
    try:
        conn.request("GET", "/snapshot", headers=headers)
        response = conn.getresponse()
        raw = response.read(8193)
        return (response.status == 200 and len(raw) <= 8192
                and json.loads(raw) == json.loads(json.dumps(server.backing.snapshot())))
    except (ValueError, OSError):
        return False
    finally:
        conn.close()


def http(scenario, server, *, check_session=False):
    headers = {"Host": server.host, "Origin": "http://" + server.host, "Authorization": "Bearer " + server.token}
    if scenario == "invalid_token":
        headers["Authorization"] = "Bearer invalid-synthetic-token"
    if scenario == "foreign_host":
        headers["Host"] = "different.invalid"
    if scenario == "foreign_origin":
        headers["Origin"] = "http://different.invalid"
    status, raw = request_graph(server, KNOWN, headers)
    body = json.loads(raw) if len(raw) <= 8192 else {}
    denied = scenario in {"invalid_token", "foreign_host", "foreign_origin"}
    expected = ({"error": "Wrong host" if scenario == "foreign_host" else "Access denied"} if denied
                else EXACT_METADATA if scenario in {"authorized", "read_only"} else UNAVAILABLE)
    if scenario in {"missing_attestation", "mismatched_attestation"}:
        expected = {**EXACT_METADATA, "nodes": [
            {key: value for key, value in EXACT_METADATA["nodes"][0].items() if key != "symbol"},
            EXACT_METADATA["nodes"][1],
        ]}
    observed = {"status": status, "available": isinstance(body, dict) and body.get("availability") == "available",
                "projection_matches": body == expected,
                "private_absent": PRIVATE.encode() not in raw and server.token.encode() not in raw,
                "reads": 0, "writes": 0}
    if check_session:
        observed["session_usable"] = session_usable(server, headers)
    if scenario == "read_only":
        observed["malformed_queries"] = malformed_query_controls(server, headers)
    return observed


class RefreshProjections(dict):
    """Assign distinct disposable projections to exactly two reads of the same key."""
    def __init__(self):
        self.key = f"41/1/{KNOWN['run']}"
        super().__init__({self.key: None})
        self.nodes = iter(("older-refresh", "current-refresh"))

    def get(self, key, default=None):
        if key != self.key:
            raise ValueError("Wrong refresh identity")
        try:
            node = next(self.nodes)
        except StopIteration as exc:
            raise ValueError("Extra same-identity refresh read") from exc
        return {"availability": "available", "nodes": [{"id": node, "file": "app.py"}], "edges": []}


class SpatialRefreshProjections(dict):
    def __init__(self, projections):
        self.key = f"41/1/{KNOWN['run']}"
        super().__init__({self.key: projections[self.key]})
        self.responses = iter((projections[self.key], *(
            {"availability": "available", "nodes": [{"id": item, "file": "app.py"}], "edges": []}
            for item in ("older-refresh", "current-refresh"))))

    def get(self, key, default=None):
        if key != self.key:
            raise ValueError("Wrong spatial refresh identity")
        try:
            return next(self.responses)
        except StopIteration as exc:
            raise ValueError("Extra spatial refresh read") from exc


def requested_revision_control(child_source, current_projection):
    """Hold the approved artifact fixed and vary only the requested revision."""
    if not current_projection or current_projection.get("availability") != "available":
        raise ValueError("Missing current approved revision fixture")
    current = {"job": 41, "revision": 2, "run": NEXT}
    stale = {**current, "revision": 1}
    projections = {f"41/2/{NEXT}": current_projection}
    with serve("requested_revision", child_source, projections, runner_guards=True) as server:
        headers = {"Host": server.host, "Origin": "http://" + server.host,
                   "Authorization": "Bearer " + server.token}
        current_status, current_raw = request_graph(server, current, headers)
        before_stale = server.backing.reads
        stale_status, stale_raw = request_graph(server, stale, headers)
        usable = session_usable(server, headers)
    with serve("intake_change", child_source, projections, runner_guards=True) as changed:
        headers = {"Host": changed.host, "Origin": "http://" + changed.host,
                   "Authorization": "Bearer " + changed.token}
        initial_intake = changed.backing.intake_mapping()
        changed_status, changed_raw = request_graph(changed, current, headers)
    title_only = changed.backing.intake_mapping() == {**initial_intake, "title": "Changed synthetic intake"}
    with serve("reader_failure", child_source, projections, runner_guards=True) as fault:
        headers = {"Host": fault.host, "Origin": "http://" + fault.host, "Authorization": "Bearer " + fault.token}
        fault_status, fault_raw = request_graph(fault, current, headers)
    return {
        "current_available": current_status == 200 and len(current_raw) <= 8192
                             and json.loads(current_raw) == current_projection,
        "stale_unavailable": stale_status == 200 and len(stale_raw) <= 8192
                             and json.loads(stale_raw, object_pairs_hook=list) == list(UNAVAILABLE.items()),
        "stale_reader_not_called": before_stale == 1 and server.backing.reads == before_stale,
        "changed_intake_unavailable": changed_status == 200 and len(changed_raw) <= 8192
                             and json.loads(changed_raw, object_pairs_hook=list) == list(UNAVAILABLE.items()),
        "fresh_intake_observed": title_only and changed.backing.intake_changed and changed.backing.intake_reads >= 2,
        "repeatable_read_before_lookup": all(probe.backing.repeatable_read_at_lookup == [True]
                                             for probe in (server, changed, fault)),
        "reader_error_unavailable": (fault.backing.reader_errors == 1 and fault_status == 200 and len(fault_raw) <= 8192
                                     and json.loads(fault_raw, object_pairs_hook=list) == list(UNAVAILABLE.items())),
        "session_usable": usable,
        "backing_matches": (server.backing.selections == {(41, 2, NEXT)}
                            and changed.backing.selections == {(41, 2, NEXT)}
                            and changed.backing.reads == 1),
    }


def run(case, projections, *, check_session, current_revision_projection=None):
    child_source = Path("candidate_server.py").read_text()
    refresh = case["scenario"] == "same_identity_refresh"
    spatial = case["scenario"].startswith("spatial_")
    module = "spatial-browser.cjs" if spatial else "refresh-browser.cjs" if refresh else "candidate_browser.cjs"
    browser_source = Path(module).read_text()
    if refresh:
        projections = RefreshProjections()
    browser_projections = projections
    if case["scenario"] == "spatial_same_refresh":
        projections = SpatialRefreshProjections(projections)
    with serve(case["scenario"], child_source, projections) as server:
        if case["mode"] == "http":
            observed = http(case["scenario"], server, check_session=check_session)
        elif case["mode"] == "browser":
            result = subprocess.run(["node", "-e", browser_source], capture_output=True, text=True,
                                    input=json.dumps({"port": server.port, "scenario": case["scenario"],
                                                      "token": server.token, "projections": browser_projections if spatial else {}}), timeout=38 if spatial else 22)
            if result.returncode:
                raise RuntimeError("Candidate browser checks failed to run")
            observed = json.loads(result.stdout)
        else:
            raise ValueError("Unknown bound Graphify mode")
    if refresh:
        observed = {
            "interaction": all(observed[key] is True for key in (
                "identical_identity", "both_held", "newer_then_older", "current_inspected")),
            "metadata": (observed["stale_graph_rendered"] is False
                         and observed["current_graph_preserved"] is True
                         and observed["current_inspector_preserved"] is True),
            "no_foreign_requests": observed["no_foreign_requests"] is True,
            "no_writes": observed["no_writes"] is True,
        }
    # The child is dead and all backing readers have joined. Only now can
    # the parent attest the complete set of reads, including queued requests.
    observed = finalize(case, observed, server.backing)
    if case["scenario"] == "revision_mismatch":
        observed["requested_revision"] = requested_revision_control(child_source, current_revision_projection)
    print(json.dumps(observed, separators=(",", ":")))



def finalize(case, observed, backing):
    expected = {(41, 1, "a"*64)}
    if case["mode"] == "http":
        if case["scenario"] in {"invalid_token", "foreign_host", "foreign_origin"}:
            expected = set()
        observed["reads"] = backing.reads
    elif case["scenario"] == "stale_job":
        expected.add((77, 1, "b"*64))
    elif case["scenario"] in ("stale_revision", "spatial_stale"):
        expected.add((41, 2, "d"*64))
    elif case["scenario"] in ("stale_run", "spatial_stale_run"):
        expected.add((41, 1, NEW_RUN))
    observed["backing_matches"] = (backing.selections == expected and
                                   (case["scenario"] != "stale_run" or backing.reads == 3))
    if case["scenario"] == "same_identity_refresh":
        observed["backing_matches"] = observed["backing_matches"] and backing.reads == 2
    if case["scenario"] == "spatial_same_refresh":
        observed["backing_matches"] = observed["backing_matches"] and backing.reads == 3
    # Forbidden file/network/process actions stop the child rather than
    # asking candidate code to certify its own I/O counters.
    observed["forbidden_io"] = 0
    return observed
