"""Isolated application child: never emits trusted observation records."""
import importlib.util
import json
from pathlib import Path
from threading import Lock
from contextlib import nullcontext
from urllib.parse import urlsplit
import os
import socket
import sys
import types

RUN = "a" * 64


class BackingClient:
    """Fixed IPC to the independent synthetic evidence owner."""
    planner_scope = "repo"
    repository = "saibheema/saarang-control-plane"
    factory = False

    def __init__(self, descriptors):
        self.channels = [socket.socket(fileno=fd) for fd in descriptors]
        self.locks = [Lock() for _ in descriptors]

    def request(self, channel, packet):
        stream = self.channels[channel]
        with self.locks[channel]:
            stream.sendall(json.dumps(packet).encode() + b"\n")
            response = bytearray()
            while len(response) < 32768 and not response.endswith(b"\n"):
                block = stream.recv(4096)
                if not block:
                    raise ValueError("Synthetic backing closed")
                response.extend(block)
            if not response.endswith(b"\n") or len(response) >= 32768:
                raise ValueError("Invalid synthetic backing response")
            return json.loads(response)

    def snapshot(self, *_):
        return self.request(0, {"op": "snapshot"})

    def read_graphify_metadata(self, job_id, revision, run_id):
        channel = 1 if (job_id, revision, run_id) == (41, 1, RUN) else 2
        projected = self.request(channel, {"job": job_id, "revision": revision, "run": run_id})
        return projected if projected is not None else {"availability": "unavailable"}


class RunnerGuardConnection:
    """An observer-issued identity, local to one disposable sandbox connection."""

    def __init__(self, client):
        self.client = client
        self.identity = client.request(2, {"op": "connection"})

    def execute(self, sql):
        if " ".join(sql.upper().split()) != "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ":
            raise ValueError("Unexpected fixture transaction statement")
        self.client.request(2, {"op": "repeatable_read", "connection": self.identity})


class RunnerGuardClient(BackingClient):
    """Fixed synthetic dependencies for the staged Runner; never reads a real store."""

    store = types.SimpleNamespace(path="synthetic-intake")

    def install(self):
        import planner.__main__
        planner.__main__.intake = self.intake
        planner.trace.read_connection = lambda: nullcontext(RunnerGuardConnection(self))
        planner.graphify_view.read = self.reader
        planner.timeline.current_run = self.current_run

    def intake(self, path, job_id):
        if path != self.store.path:
            raise ValueError("Unexpected intake path")
        return self.request(0, {"op": "intake", "job": job_id})

    def current_run(self, scope, job):
        identity = {key: job[key] for key in ("id", "revision", "repository")}
        return self.request(0, {"op": "current_run", "scope": scope, "job": identity})

    def reader(self, db, scope, job, run_id):
        if not isinstance(db, RunnerGuardConnection) or db.client is not self:
            raise ValueError("Unexpected fixture connection")
        result = self.request(2, {"op": "reader", "connection": db.identity,
                                  "scope": scope, "job": job, "run": run_id})
        if result == {"fixture_error": "reader"}:
            raise psycopg.OperationalError("PRIVATE_SYNTHETIC_GRAPH_MARKER")
        return result

    def read_graphify_metadata(self, job_id, revision, run_id):
        return app.Runner.read_graphify_metadata(self, job_id, revision, run_id)


def protect(terminate=os._exit):
    allowed = {Path("/work/saarang/ui") / name for name in ("index.html", "app.js", "app.css")}

    def refuse(event, args):
        if event == "open":
            name, _, flags = args
            if isinstance(name, str) and Path(name) in allowed and not flags & (
                    os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                return
        elif not event.startswith(("os.", "shutil.", "subprocess.", "ctypes.", "mmap.")) and event not in {
            "socket.connect", "socket.getaddrinfo", "socket.bind", "socket.sendto", "socket.sendmsg",
            "socket.gethostbyname", "socket.gethostbyaddr", "sqlite3.connect", "pathlib.Path.glob",
            "pathlib.Path.rglob",
        }:
            return
        # An error the candidate can catch, reroute or report over its own
        # stdout is not evidence. End the disposable child fail-closed.
        terminate(84)

    sys.addaudithook(refuse)


config = json.load(sys.stdin)

# Load only the pinned runtime dependencies before any staged code can run.
# The candidate module is compiled from the one approved fixed path; an
# importlib loader is never given a post-start path-read exception.
sys.path.append("/srv")
from saarang import server as pinned_server
import planner.trace
import planner.impact
import planner.__main__
import psycopg

# The observer stages the reviewed host reader before any candidate code.
reader_spec = importlib.util.spec_from_file_location("planner.graphify_view", "/work/graphify_view.py")
planner.graphify_view = importlib.util.module_from_spec(reader_spec)
sys.modules[reader_spec.name] = planner.graphify_view
reader_spec.loader.exec_module(planner.graphify_view)
timeline_spec = importlib.util.spec_from_file_location("planner.timeline", "/work/timeline.py")
planner.timeline = importlib.util.module_from_spec(timeline_spec)
sys.modules[timeline_spec.name] = planner.timeline
timeline_spec.loader.exec_module(planner.timeline)

module_path = Path("/work/saarang/server.py")
staged_code = compile(module_path.read_text(), str(module_path), "exec")
app = types.ModuleType("saarang.server")
app.__file__ = str(module_path)
app.__package__ = "saarang"
sys.modules[app.__name__] = app
sys.modules["saarang"].server = app
protect()
exec(staged_code, app.__dict__)


class ReadOnlyCandidateHandler(app.Handler):
    def do_POST(self):
        os._exit(84)


listener = socket.socket(fileno=config["fd"])
address = listener.getsockname()
with app.LoopbackServer(address, ReadOnlyCandidateHandler, bind_and_activate=False) as server:
    server.socket.close()
    server.socket = listener
    server.server_address = address
    server.host = f"127.0.0.1:{address[1]}"
    server.origin = "http://" + server.host
    server.token = config["token"]
    if config.get("runner_guards"):
        server.runner = RunnerGuardClient(config["backing"])
        server.runner.install()
    else:
        server.runner = BackingClient(config["backing"])
    server.serve_forever(poll_interval=.02)
