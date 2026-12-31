"""A host-enrolled, single-run desktop binding. Never invoked by an agent."""
import hashlib
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from . import policy, trace
from .__main__ import intake, run
from .flow import Planner


def load_binding(path, runner):
    """Only the local startup argument can supply a binding and execution inputs."""
    from saarang.project import read_json

    raw = read_json(path.read_text())
    common = {"scope", "repository", "job", "revision", "run"}
    if not isinstance(raw, dict) or set(raw) not in (common | {"request"}, common | {"plan"}):
        raise ValueError("Require one exact native Planner request or approved plan")
    if (not runner.desktop or runner.factory or runner.store.cloud_enabled
            or not runner.planner_scope or runner.planner_scope != raw["scope"]
            or type(raw["job"]) is not int or raw["job"] < 1
            or type(raw["revision"]) is not int or raw["revision"] < 1
            or not isinstance(raw["run"], str) or not re.fullmatch("[0-9a-f]{64}", raw["run"])):
        raise ValueError("Require an exact local desktop operator binding")

    # Reuse the existing native executor connection, never the Timeline reader.
    dsn = os.environ.get("SAARANG_PLANNER_DB")
    settings = conninfo_to_dict(dsn) if dsn else {}
    hostaddr = settings.get("hostaddr", os.environ.get("PGHOSTADDR"))
    if (hostaddr not in (None, "127.0.0.1", "::1")
            or settings.get("host") not in ("localhost", "127.0.0.1", "::1")
            or "service" in settings or os.environ.get("PGSERVICE")):
        raise ValueError("Require an existing loopback native writer")
    return Operator(runner, raw, dsn)


class Operator:
    storage_error = (psycopg.Error, OSError)

    def __init__(self, runner, raw, dsn):
        self.runner = runner
        self.path = runner.store.path
        self.dsn = dsn
        self.identity = {key: raw[key] for key in ("scope", "repository", "job", "revision", "run")}
        self.run_id = raw["run"]
        self.mode = "plan" if "request" in raw else "build"
        self.request = policy.Request.model_validate(raw["request"]) if self.mode == "plan" else None
        self.plan = raw.get("plan")
        if self.mode == "build" and (not isinstance(self.plan, str)
                                    or not re.fullmatch("[0-9a-f]{64}", self.plan)):
            raise ValueError("Require an exact approved plan hash")
        self.intake = self.job()
        source = Path(__file__).resolve().parent
        entrypoints = (source / "local_operator.py", source / "__main__.py",
                       source.parent / "saarang" / "server.py")
        runtime = [hashlib.sha256(path.read_bytes()).hexdigest() for path in entrypoints]
        self.pin = policy.digest([raw, self.intake, runtime, policy.scripts()])
        self.wake = threading.Event()
        self.active = threading.Event()
        self.thread = threading.Thread(target=self.worker, name="local-native-operator", daemon=True)

    def start(self):
        self.thread.start()

    def close(self, deadline):
        self.wake.set()
        if self.thread.ident is not None:
            self.thread.join(max(0, deadline - time.monotonic()))
            if self.thread.is_alive():
                raise RuntimeError("Native worker shutdown is unconfirmed")

    def connect(self):
        if os.environ.get("SAARANG_PLANNER_DB") != self.dsn:
            raise PermissionError("Native writer binding changed")
        return psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row, connect_timeout=2)

    def job(self):
        exact = self.identity
        job = intake(self.path, exact["job"])
        if (job["repository"], job["revision"]) != (exact["repository"], exact["revision"]):
            raise PermissionError("The bound intake has changed")
        return job

    def validate(self, db, *, current=True):
        exact = self.identity
        job = self.job()
        if job != self.intake:
            raise PermissionError("Native launch intake changed")
        grants = policy.resolve(db, exact["scope"], job["repository"])
        if (not policy.require(grants, "repo_read", "tool").get("local")
                or db.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] != "off"):
            raise PermissionError("Native writer or local source unavailable")
        if self.request and (self.request.skill or policy.route(self.request, grants)["research"]):
            raise PermissionError("Only ordinary local Planner runs can be controlled here")
        if current:
            row = trace.current_timeline_run(db, exact["scope"], job)
            if not row or row["id"] != self.run_id:
                raise PermissionError("The bound run is no longer current")
        return job

    @contextmanager
    def transition(self, db):
        # Keep the current SQLite intake stable until the scoped PostgreSQL decision commits.
        with self.runner.store.dispatch_lock, self.runner.store.transaction(), db.transaction():
            yield

    def row(self, db):
        return db.execute("SELECT * FROM planner_runs WHERE id=%s FOR UPDATE", (self.run_id,)).fetchone()

    def state(self, db):
        row = db.execute("""SELECT binding,episode,phase,checkpoint FROM local_operator_events
                            WHERE run_id=%s AND mode=%s ORDER BY id DESC LIMIT 1""",
                         (self.run_id, self.mode)).fetchone()
        if row and row["binding"] != self.pin:
            raise PermissionError("Native launch binding changed")
        return row

    def append(self, db, episode, phase, checkpoint=None):
        db.execute("""INSERT INTO local_operator_events(run_id,mode,binding,episode,phase,checkpoint)
                      VALUES (%s,%s,%s,%s,%s,%s)""",
                   (self.run_id, self.mode, self.pin, episode, phase, checkpoint))

    def checkpoint(self, db):
        if self.mode == "plan":
            tables = (("checkpoints", "thread_id", "checkpoint_ns,checkpoint_id"),
                      ("checkpoint_writes", "thread_id", "checkpoint_ns,checkpoint_id,task_id,idx"),
                      ("checkpoint_blobs", "thread_id", "checkpoint_ns,channel,version"))
        else:
            tables = (("build_checkpoints", "run_id", "task_id"), ("build_waves", "run_id", "wave"))
        # Identifiers are fixed above. Bind the actual saved rows, not a claimed stage or flag.
        records = [db.execute(f"""SELECT to_jsonb(t) AS body FROM {table} t WHERE {column}=%s
                                  ORDER BY {order}""", (self.run_id,)).fetchall()
                   for table, column, order in tables]
        if not (records[0] or (self.mode == "build" and records[1])):
            return None
        # A manual CLI toggle is not part of this episode, even if it restores the flag.
        return policy.digest([records, self.control_event(db)])

    def control_event(self, db):
        row = db.execute("""SELECT id FROM run_log WHERE run_id=%s AND event IN ('paused','resumed')
                            ORDER BY id DESC LIMIT 1""", (self.run_id,)).fetchone()
        return str(row["id"]) if row else None

    def status(self, state, row, changed=False):
        phase = state["phase"]
        if phase == "running" and (not self.active.is_set() or row["paused"]):
            phase = "unavailable"
        if phase in ("requested", "paused", "resume_requested") and (
                not row["paused"] or not self.thread.is_alive()):
            phase = "unavailable"
        return {"identity": self.identity, "episode": state["episode"], "status": phase,
                "durable_paused": row["paused"], "changed": changed}

    def action(self, payload):
        action = payload.get("action")
        keys = {"action", "identity"} if action == "status" else {"action", "identity", "episode"}
        if set(payload) != keys or action not in ("status", "pause", "resume"):
            raise ValueError("Unknown typed operator action")
        if policy.digest(payload["identity"]) != policy.digest(self.identity):
            raise PermissionError("Native operator binding does not cover that target")
        if self.runner.closed.is_set() or self.runner.restart_required:
            raise PermissionError("Native operator is offline")
        with self.connect() as db, self.transition(db):
            self.validate(db)
            row = self.row(db)
            state = self.state(db)
            if not row or not state:
                raise PermissionError("Native worker is not enrolled")
            if action == "status":
                return self.status(state, row)
            episode = payload["episode"]
            if type(episode) is not int or episode < 0:
                raise ValueError("Invalid operator episode")
            if (action == "resume" and episode == state["episode"] - 1
                    and state["phase"] in ("running", "finished", "unavailable")):
                return self.status(state, row)
            if episode != state["episode"]:
                raise ValueError("Stale operator episode")
            if action == "pause":
                if state["phase"] in ("requested", "paused", "resume_requested") and row["paused"]:
                    return self.status(state, row)
                if state["phase"] != "running" or not self.active.is_set() or row["paused"]:
                    raise PermissionError("Native worker is not available to pause")
                trace.control(db, self.run_id, True)
                phase = "requested"
                state = {**state, "checkpoint": self.control_event(db)}
            else:
                if state["phase"] == "resume_requested" and row["paused"]:
                    return self.status(state, row)
                if (state["phase"] != "paused" or not row["paused"] or not state["checkpoint"]
                        or not self.thread.is_alive()):
                    raise PermissionError("No acknowledged checkpoint for this pause")
                phase = "resume_requested"
            self.append(db, episode, phase, state["checkpoint"])
            result = self.status({**state, "phase": phase}, self.row(db), changed=True)
        self.wake.set()
        return result

    def enroll_plan(self, db):
        with db.transaction():
            self.row(db)
            if self.state(db):
                raise PermissionError("Native run is already enrolled")
            self.append(db, 0, "running")

    def claim(self, db, initial):
        """The native session lock is held; claim and flag change commit together."""
        state = self.state(db)
        if (state and state["phase"] != "resume_requested") or (not state and not initial):
            return None
        with self.transition(db):
            row = self.row(db)
            state = self.state(db)
            job = self.validate(db, current=False)
            if self.mode == "plan":
                planner = Planner(db, job, self.identity["scope"], self.request, None)
                if planner.id != self.run_id:
                    raise PermissionError("Planner launch inputs changed")
            if not state and initial:
                if self.mode == "plan":
                    if row:
                        raise PermissionError("Cannot enroll an existing Planner run")
                else:
                    self.validate(db)
                    if (not self.approved_build(db, job, row) or row["paused"]
                            or db.execute("SELECT 1 FROM planner_steps WHERE run_id=%s AND step='build'",
                                          (self.run_id,)).fetchone()):
                        raise PermissionError("Require a current approved local plan before its first build")
                    self.append(db, 0, "running")
                return 0, job
            if not state or state["phase"] != "resume_requested":
                return None
            self.validate(db)
            if (not row["paused"] or (self.mode == "build" and not self.approved_build(db, job, row))
                    or state["checkpoint"] != self.checkpoint(db)):
                self.append(db, state["episode"], "unavailable")
                return None
            episode = state["episode"] + 1
            self.append(db, episode, "running")
            trace.control(db, self.run_id, False)
            return episode, job

    def approved_build(self, db, job, row):
        if (not row or not row["approved_by"] or row["spec_hash"] != self.plan
                or not row["spec"] or row["spec"].get("source") != "local"
                or row["spec"].get("request") != job or policy.digest(row["spec"]) != self.plan):
            return False
        scope, repo = self.identity["scope"], job["repository"]
        spec = row["spec"]
        roles = {"planner": spec["policy_hash"], "developer": spec["execution"]["developer_policy_hash"],
                 **spec["execution"]["quality_policy_hashes"]}
        return all(policy.digest(policy.resolve(db, scope, repo, role)) == pin for role, pin in roles.items())

    def complete(self, db, episode, boundary):
        with self.transition(db):
            self.validate(db)
            row = self.row(db)
            state = self.state(db)
            if not row or not state or state["episode"] != episode:
                return
            if (boundary == "paused" and state["phase"] == "requested" and row["paused"]
                    and state["checkpoint"] == self.control_event(db)):
                pin = self.checkpoint(db)
                settled = not db.execute("""SELECT 1 FROM planner_steps
                                              WHERE run_id=%s AND status='running' LIMIT 1""",
                                         (self.run_id,)).fetchone()
                if pin and settled:
                    self.append(db, episode, "paused", pin)
                    return
            if boundary == "finished":
                if (state["phase"] == "requested" and row["paused"]
                        and state["checkpoint"] == self.control_event(db)):
                    # The worker reached the end, not a resumable pause.
                    db.execute("UPDATE planner_runs SET paused=false WHERE id=%s", (self.run_id,))
                self.append(db, episode, "finished")
            else:
                self.append(db, episode, "unavailable")

    def execute(self, db, episode, job):
        try:
            if self.mode == "plan":
                args = SimpleNamespace(command="plan", db=self.path, job=self.identity["job"], scope=self.identity["scope"],
                                       evidence=None, answer=None)
                run(db, args, request=self.request, expected_run=self.run_id,
                    on_ready=(lambda: self.enroll_plan(db)) if episode == 0 else None)
            else:
                from .build import Build

                build = Build(db, self.identity["scope"], job, self.plan, self.job)
                if build.run_id != self.run_id:
                    raise PermissionError("The approved build no longer belongs to the bound run")
                build.run()
        except trace.Paused:
            self.complete(db, episode, "paused")
        except Exception:
            self.complete(db, episode, "unavailable")
        else:
            self.complete(db, episode, "finished")

    def worker(self):
        initial = True
        try:
            while not self.runner.closed.is_set():
                with self.connect() as db:
                    if self.runner.closed.is_set() or self.runner.restart_required:
                        return
                    locked = db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS locked",
                                        (self.run_id,)).fetchone()["locked"]
                    timeout = 1
                    if locked:
                        claim = self.claim(db, initial)
                        initial = False
                        if claim:
                            self.active.set()
                            try:
                                self.execute(db, *claim)
                            finally:
                                self.active.clear()
                        state = self.state(db)
                        if state and state["phase"] == "resume_requested":
                            continue
                        if not state or state["phase"] != "paused":
                            return
                        timeout = None
                self.wake.wait(timeout)
                self.wake.clear()
        except (psycopg.Error, OSError, ValueError, PermissionError):
            # Never expose configuration, credentials, source text or model errors to desktop.
            pass
