"""Planner steps record safe metadata and stable exit reasons, never prompts or raw tool output."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
import os
import threading
import time
from uuid import uuid4

from langgraph.errors import GraphInterrupt
from psycopg.types.json import Jsonb

EVENT_CHANNEL = "saarang_agent_events"


active_step = ContextVar("active_step", default=None)


def record_usage(model, usage, *, provider=None):
    step = active_step.get()
    if step is not None:
        from saarang.providers import coding_provider

        step.details.update(provider=provider or coding_provider().name, model=model, usage=usage, cost=None)


EXITS = {
    "test_host_walkthrough": "Independently observe the exact staged application through a finite host contract",
    "preflight": "Safe intake, resolved route, authorized capabilities and approved paths",
    "recall": "Read bounded prior episodes for the same repository and request, including an empty result",
    "intake_review": "Review passes, requests clarification or blocks unsafe input",
    "prepare": "Select a fresh snapshot or reuse the pinned snapshot",
    "context": "Commit, graph and scoped memory are available",
    "repo_read": "All approved files match the pinned Git tree and fit the byte limit",
    "graphify_index": "Return a nonempty graph of the approved source",
    "memory_read": "Return only approved, unexpired scoped learnings, including an empty result",
    "extensions": "Every assigned extension returns bounded JSON",
    "extension": "One approved extension returns a JSON object up to 32 KB",
    "triage": "Ready, actionable decision frontier, or stop with supporting evidence",
    "rewrite": "Return a measurable proposal with evidence, invariant and verification method",
    "research": "Compare distinct subjects with at least two verified source references",
    "public_search": "Return cited evidence for the authorized public topic",
    "public_evidence": "Match the topic and validate the source bundle",
    "assess": "Resolve all criteria or ask for missing evidence",
    "draft": "Produce a structured draft or an actionable question",
    "check_draft": "All requirements, evidence, scenarios, tests and dependencies validate",
    "handoff_review": "Independent review passes, requests clarification or blocks the draft",
    "clarify": "Wait for the owner, accept a safe answer, or stop on repetition or round limit",
    "validate": "Recheck policy and persist the exact spec and hash",
    "dispatch": "Every task has a bounded assignment and a pinned base",
    "handoff": "Task scope, acceptance checks, dependencies and stop conditions are recorded",
    "approve": "Match current intake, policy and spec hash and record the owner",
    "build": "Validate the approved plan, current source, developer policy and image",
    "route_model": "Select a granted model within the remaining task attempt budget",
    "implement": "Apply uniquely anchored edits within the task attempt budget",
    "compose_ui": "Generate only the approved UI sections",
    "compose_tests": "Generate the assigned executable checks using the local test drivers",
    "check_ui": "Validate JavaScript syntax, serializer behavior and real downloads before writing tests",
    "check_methods": "Compile each assigned method and execute in handoff order, stopping at the first failure",
    "method_feedback": "Route the failed method to the developer within the approved correction limit",
    "integrate": "Verify the combined wave and all earlier acceptance checks before saving edits",
    "measure": "Measure every approved target with a protected probe and compare on the host",
    "review": "Accept the scoped change or stop with a concrete defect and a source location",
    "test_drawit": "Independently validate the reviewed architecture against the scoped candidate",
    "review_runtime": "Record independent review of one exact scoped runtime successor",
    "review_static": "Preserve existing tests and check that new test methods contain assertions",
    "test_scenarios": "Execute every independent task scenario in a fresh container",
    "test_plan": "Design independent input and expected-output fixtures for every assigned check",
    "test_plan_review": "Review fixture coverage and expected outcomes before implementation",
    "test_acceptance": "Run the reviewed fixtures against the exact candidate in an isolated workspace",
    "test_design": "Return independent, executable scenarios for the approved behavior",
    "test_wave": "Pass the protected suite, all assigned checks and independent scenarios",
    "browser_probe": "Report a bounded failure location for the rejected candidate",
    "browser_diagnostic": "Retain a private diagnostic copy of a failed browser candidate",
    "browser_gate": "Verify real Chromium downloads before review and checkpointing",
    "test_behavior": "Reject source-text assertions in place of browser behavior",
    "test_browser": "Parse independently downloaded files and verify isolated job history and controls",
    "security_scan": "Scan the entire approved snapshot offline and block incomplete or over-threshold reports",
    "publish": "Verify the approved tree, publish one reviewable PR or reconcile the original intent",
    "watch": "Record new feedback and stop polling when GitHub closes or merges the PR",
    "recheck": "Repeat independent checks on the exact published candidate",
    "hawkeye": "Verify the approved workflow, candidate and every original acceptance check",
    "restore": "Verify the saved task, input snapshot, candidate digest and test receipt",
    "model": "Return a schema-valid response within the model budget and provider timeout",
    "sandbox": "Pass the protected test or stop on repeated candidate, attempt limit or invalid access",
    "merge_preview": "Report conflicting paths or a candidate tree requiring integration tests",
}


class Paused(RuntimeError):
    pass


def check_pause(db, run_id):
    if db.execute("SELECT paused FROM planner_runs WHERE id=%s", (run_id,)).fetchone()["paused"]:
        raise Paused("Run paused. Resume it before continuing.")


def control(db, run_id, pause):
    with db.transaction():
        row = db.execute("""UPDATE planner_runs SET paused=%s WHERE id=%s AND paused<>%s
                            RETURNING id""", (pause, run_id, pause)).fetchone()
        if not row and not db.execute("SELECT id FROM planner_runs WHERE id=%s", (run_id,)).fetchone():
            raise ValueError("Unknown run")
        status = "paused" if pause else "resumed"
        if row:
            db.execute("""INSERT INTO run_log(run_id,event_key,event,details)
                          VALUES (%s,%s,%s,'{}')""", (run_id, status + ":" + uuid4().hex, status))
        return {"run_id": run_id, "status": status, "changed": bool(row)}


class ModelBudgetExceeded(ValueError):
    pass


@dataclass
class Step:
    step_id: int | None = None
    status: str = "passed"
    reason: str = "complete"
    details: dict = field(default_factory=dict)
    reader: object = None
    turn: dict | None = None

    def finish(self, status, reason):
        self.status = status
        self.reason = reason


def agent_for(name):
    actor = "planner"
    if name in ("build", "route_model", "implement", "compose_ui", "check_ui", "compose_tests", "check_methods", "method_feedback", "sandbox", "browser_probe", "browser_diagnostic", "browser_gate", "test_behavior",
                "restore", "integrate", "merge_preview"):
        actor = "developer"
    elif name in ("review", "review_static", "test_plan_review", "review_runtime"):
        actor = "reviewer"
    elif name.startswith("test_") or name in ("security_scan", "measure"):
        actor = "tester"
    elif name in ("publish", "watch", "recheck"):
        actor = "delivery"
    elif name in ("approve", "clarify"):
        actor = "owner"
    elif name == "hawkeye":
        actor = "hawkeye"
    return actor


class Trace:
    def __init__(self, db, run_id):
        self.db = db
        self.run_id = run_id
        self.memory = None

    def recover(self):
        """Called only after the CLI owns the run's advisory lock."""
        with self.db.transaction():
            rows = self.db.execute("""UPDATE planner_steps SET status='stopped',reason='interrupted_process',
                                finished_at=clock_timestamp() WHERE run_id=%s AND status='running'
                                RETURNING id,step,task_id""", (self.run_id,)).fetchall()
            for row in rows:
                self.event(row["id"], row["step"], row["task_id"], "finished",
                           {"status": "stopped", "reason": "interrupted_process"})

    def event(self, step_id, name, task_id, phase, payload):
        from . import policy
        actor = agent_for(name)
        body = {"step": name, **payload}
        # Serialize short appends within a run so an SSE cursor cannot skip a late commit.
        self.db.execute("SELECT id FROM planner_runs WHERE id=%s FOR UPDATE", (self.run_id,))
        self.db.execute("""INSERT INTO agent_events(run_id,step_id,phase,agent,task_id,payload,digest)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        (self.run_id, step_id, phase, actor, task_id, Jsonb(body), policy.digest(body)))
        self.db.execute("SELECT pg_notify(%s, %s)", (EVENT_CHANNEL, self.run_id))

    @contextmanager
    def step(self, name, *, task_id=None, **details):
        with self.db.transaction():
            row = self.db.execute("""
                INSERT INTO planner_steps(run_id,step,task_id,attempt,exit_criteria,details)
                SELECT %s,%s,%s,coalesce(max(attempt),0)+1,%s,%s
                FROM planner_steps WHERE run_id=%s AND step=%s AND task_id IS NOT DISTINCT FROM %s
                RETURNING id""", (self.run_id, name, task_id, EXITS[name], Jsonb(details),
                                  self.run_id, name, task_id)).fetchone()
            self.event(row["id"], name, task_id, "started", {"status": "running"})
        record = Step(step_id=row["id"], details=details, reader=self.memory)
        token = active_step.set(record)
        try:
            yield record
        except GraphInterrupt:
            record.finish("waiting", "owner_input_required")
            raise
        except Paused:
            record.finish("waiting", "operator_pause")
            raise
        except ModelBudgetExceeded:
            record.finish("stopped", "model_call_limit")
            raise
        except PermissionError:
            record.finish("blocked", "authorization_or_policy_check")
            raise
        except BaseException as error:
            # Exception messages may include repository contents, credentials or model responses.
            if record.status != "failed":
                record.finish("failed", type(error).__name__)
            raise
        finally:
            active_step.reset(token)
            with self.db.transaction():
                self.db.execute("""UPDATE planner_steps SET status=%s,reason=%s,details=%s,
                                   finished_at=clock_timestamp() WHERE id=%s AND status='running'""",
                                (record.status, record.reason, Jsonb(record.details), row["id"]))
                if self.memory:
                    self.memory.record_step(row["id"])
                event = {"status": record.status, "reason": record.reason}
                for key in ("model", "capability", "candidate", "acceptance_ids", "failed_check_ids",
                            "handoff_digest", "spec_hash", "repair_keys", "correction", "recalled_event_ids",
                            "request_bytes", "reply_digest", "decision", "missing_methods",
                            "received_methods", "requested_methods", "suite_digest", "case_ids", "results_digest",
                            "checklist", "checklist_review", "review_inputs_digest", "drawit_digest"):
                    if key in record.details:
                        event[key] = record.details[key]
                if record.turn is not None:
                    event["turn"] = record.turn
                self.event(row["id"], name, task_id, "finished", event)


def runtime_pin(spec):
    """Identify the approved execution scope and installed host implementation."""
    from pathlib import Path
    from . import checklist, evidence, fixture_continuation, native_evidence, policy

    return policy.digest(["runtime-v1", spec["execution"], policy.scripts(),
                          *[policy.digest(Path(module.__file__).read_text(encoding="utf-8"))
                            for module in (checklist, fixture_continuation, evidence, native_evidence)]])


def finished_evidence(db, run_id, step_id, name, task, role):
    """Read exactly one durable role event, without writing or reclassifying it."""
    from .policy import digest

    rows = db.execute("""
        SELECT s.status,s.details,e.payload,e.digest
        FROM planner_steps s JOIN agent_events e ON e.run_id=s.run_id AND e.step_id=s.id
        AND e.task_id IS NOT DISTINCT FROM s.task_id
        WHERE s.run_id=%s AND s.id=%s AND s.step=%s AND s.task_id IS NOT DISTINCT FROM %s
        AND e.phase='finished' AND e.agent=%s
        """, (run_id,step_id,name,task,role)).fetchall()
    if len(rows) != 1:
        raise PermissionError("Missing or duplicate scoped trace event")
    row, = rows
    body = row["payload"]
    if (row["digest"] != digest(body) or body.get("status") != row["status"]
            or body.get("step") != name):
        raise PermissionError("Invalid sealed trace evidence")
    return row


def current_timeline_run(db, scope, job, *, run_id=None):
    """The single selector shared by Timeline and its current-run references."""
    return db.execute("""
        SELECT r.id FROM planner_runs r JOIN planner_steps s ON s.run_id=r.id
        WHERE r.scope=%s AND r.request_id=%s AND r.revision=%s AND (%s::text IS NULL OR r.id=%s)
        GROUP BY r.id ORDER BY max(s.id) DESC LIMIT 1
        """, (scope, job["id"], job["revision"], run_id, run_id)).fetchone()


def history(db, scope, job, *, run_id=None, task_id=None):
    """Return one run for the exact intake revision, optionally restricted to one task."""
    row = current_timeline_run(db, scope, job, run_id=run_id)
    if not row:
        return {"run_id": None, "steps": [], "timeline": []}
    steps = db.execute("""
        SELECT id,step,task_id,attempt,status,reason,exit_criteria,details,
               started_at::text AS started_at,finished_at::text AS finished_at,
               round(extract(epoch FROM finished_at-started_at)*1000)::bigint AS duration_ms
        FROM planner_steps WHERE run_id=%s AND (%s::text IS NULL OR task_id=%s) ORDER BY id
        """, (row["id"], task_id, task_id)).fetchall()
    run_id = row["id"]
    context = {"run_id": run_id, "request_id": job["id"], "revision": job["revision"], "scope": scope}
    timeline = []
    for step in steps:
        name = step["step"]
        actor = agent_for(name)
        entry = {**context, "stage": name, "agent": actor, "task_id": step["task_id"], "attempt": step["attempt"]}
        key = f"step:{step['id']}"
        timeline.append({**entry, "id": key + ":start", "timestamp": step["started_at"], "status": "running"})
        if step["finished_at"]:
            timeline.append({**entry, "id": key + ":end", "timestamp": step["finished_at"],
                             "status": step["status"], "reason": step["reason"]})
    if task_id is None:
        events = db.execute("""SELECT id,event,created_at::text AS timestamp FROM run_log
                               WHERE run_id=%s ORDER BY id""", (run_id,)).fetchall()
        for event in events:
            timeline.append({**context, "id": f"log:{event['id']}", "timestamp": event["timestamp"],
                             "stage": "control" if event["event"] in ("paused", "resumed", "approval_continuity") else "delivery",
                             "agent": "owner" if event["event"] in ("paused", "resumed", "approved", "approval_continuity") else "delivery",
                             "status": event["event"], "task_id": None, "attempt": None})
    timeline.sort(key=lambda entry: datetime.fromisoformat(entry["timestamp"]))
    result = {"run_id": run_id, "steps": steps, "timeline": timeline}
    if task_id is None:
        from .metrics import report

        result["metrics"] = report(db, run_id, steps, timeline)
    return result


def read_connection():
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    from psycopg.rows import dict_row

    url = os.environ["SAARANG_PLANNER_DB"]
    options = conninfo_to_dict(url).get("options", "")
    options += " -c default_transaction_read_only=on -c statement_timeout=2000"
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=2, options=options)


class EventHub:
    """Single shared PostgreSQL LISTEN/NOTIFY fan-out hub for SSE streams.

    Avoids holding one idle Postgres connection per connected browser tab.
    """

    def __init__(self, channel=EVENT_CHANNEL):
        self.channel = channel
        self._lock = threading.Lock()
        self._subscribers = {}
        self._listener = None
        self._listener_url = None
        self._stop = threading.Event()

    def _ensure_listener(self, url):
        if (self._listener is not None and self._listener.is_alive()
                and not self._stop.is_set() and self._listener_url == url):
            return
        self._stop.set()
        self._stop = threading.Event()
        self._listener_url = url
        stop = self._stop
        self._listener = threading.Thread(target=self._run, args=(url, stop), daemon=True, name="saarang-sse-hub")
        self._listener.start()

    def _has_subscribers(self):
        with self._lock:
            return any(self._subscribers.values())

    def _dispatch(self, run_id):
        with self._lock:
            targets = list(self._subscribers.get(run_id, ()))
        for waiter in targets:
            waiter.set()

    def _wake_all(self):
        with self._lock:
            targets = [w for group in self._subscribers.values() for w in group]
        for waiter in targets:
            waiter.set()

    def _run(self, url, stop):
        import psycopg

        while not stop.is_set() and self._has_subscribers():
            try:
                with psycopg.connect(url, autocommit=True, connect_timeout=2) as conn:
                    conn.execute(f"LISTEN {self.channel}")
                    # Wake subscribers once LISTEN is active so no event committed during connect is missed.
                    self._wake_all()
                    while not stop.is_set() and self._has_subscribers():
                        for notify in conn.notifies(timeout=0.5):
                            self._dispatch(notify.payload)
            except Exception:
                # Fall back to periodic wakeups if LISTEN temporarily drops.
                self._wake_all()
                stop.wait(1.0)

    @contextmanager
    def subscribe(self, run_id, stop_event):
        url = os.environ["SAARANG_PLANNER_DB"]
        signal = threading.Event()
        with self._lock:
            self._subscribers.setdefault(run_id, set()).add(signal)
            self._ensure_listener(url)

        def wait(timeout=15.0):
            deadline = time.monotonic() + timeout
            while not stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                if signal.wait(min(0.25, remaining)):
                    signal.clear()
                    return True
            return False

        try:
            yield wait
        finally:
            with self._lock:
                group = self._subscribers.get(run_id)
                if group is not None:
                    group.discard(signal)
                    if not group:
                        self._subscribers.pop(run_id, None)
                if not self._subscribers:
                    self._stop.set()


event_hub = EventHub()


def event_page(db, scope, job, run_id, after):
    """Read a single ordered SSE page. Model replies and private source stay in PostgreSQL."""
    from . import policy
    grants = policy.resolve(db, scope, job["repository"])
    policy.require(grants, "trace", "script")
    if not db.execute("""SELECT 1 FROM planner_runs WHERE id=%s AND scope=%s AND request_id=%s
                       AND revision=%s""", (run_id, scope, job["id"], job["revision"])).fetchone():
        raise PermissionError("Unknown run for this revision")
    if after and not db.execute("SELECT 1 FROM agent_events WHERE run_id=%s AND id=%s",
                                (run_id, after)).fetchone():
        raise PermissionError("Cursor outside this run")
    rows = db.execute("""
        SELECT id, run_id, step_id, agent, task_id, phase, created_at::text AS timestamp,
               %s::integer AS revision, digest AS event_digest, payload
        FROM agent_events WHERE run_id=%s AND id>%s ORDER BY id LIMIT 100
    """, (job["revision"], run_id, after)).fetchall()
    for row in rows:
        payload = row.pop("payload")
        if policy.digest(payload) != row["event_digest"]:
            raise PermissionError("Run event evidence changed")
        row["has_reply"] = "turn" in payload
        row["progress"] = {key: value for key, value in payload.items() if key != "turn"}
    return rows


def for_jobs(scope, jobs):
    """Read only the current repository, ticket and revision from the configured planner."""
    result = {}
    summaries = {}
    with read_connection() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        repository = db.execute("SELECT repository FROM scopes WHERE id=%s", (scope,)).fetchone()
        for job in jobs:
            if (job["executor"] != "repository" or not repository
                    or repository["repository"] != job["repository"]):
                continue
            selected = {"id": job["ticket"], "revision": job["revision"]}
            report = history(db, scope, selected)
            result[job["id"]] = report["timeline"]
            if report["run_id"]:
                summaries[job["id"]] = report["metrics"]
    return result, summaries
