"""Planner steps record safe metadata and stable exit reasons, never prompts or raw tool output."""
from contextlib import contextmanager
from dataclasses import dataclass, field

from langgraph.errors import GraphInterrupt
from psycopg.types.json import Jsonb


EXITS = {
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
    "implement": "Return scoped file replacements within the task attempt budget",
    "integrate": "Verify the combined wave and all earlier acceptance checks before saving edits",
    "measure": "Measure every approved target with a protected probe and compare on the host",
    "review": "Accept the scoped change or stop with a concrete defect and a source location",
    "review_static": "Preserve existing tests and check that new test methods contain assertions",
    "test_scenarios": "Execute every independent task scenario in a fresh container",
    "test_design": "Return independent, executable scenarios for the approved behavior",
    "test_wave": "Pass the protected suite, all assigned checks and independent scenarios",
    "security_scan": "Scan the entire approved snapshot offline and block incomplete or over-threshold reports",
    "publish": "Verify the approved tree, publish one reviewable PR or reconcile the original intent",
    "watch": "Record new feedback and stop polling when GitHub closes or merges the PR",
    "recheck": "Repeat independent checks on the exact published candidate",
    "model": "Return a schema-valid response within the model budget and provider timeout",
    "sandbox": "Pass the protected test or stop on repeated candidate, attempt limit or invalid access",
    "merge_preview": "Report conflicting paths or a candidate tree requiring integration tests",
}


class ModelBudgetExceeded(ValueError):
    pass


@dataclass
class Step:
    status: str = "passed"
    reason: str = "complete"
    details: dict = field(default_factory=dict)

    def finish(self, status, reason):
        self.status = status
        self.reason = reason


class Trace:
    def __init__(self, db, run_id):
        self.db = db
        self.run_id = run_id
        self.memory = None

    def recover(self):
        """Called only after the CLI owns the run's advisory lock."""
        self.db.execute("""UPDATE planner_steps SET status='stopped',reason='interrupted_process',
                           finished_at=clock_timestamp() WHERE run_id=%s AND status='running'""",
                        (self.run_id,))

    @contextmanager
    def step(self, name, *, task_id=None, **details):
        row = self.db.execute("""
            INSERT INTO planner_steps(run_id,step,task_id,attempt,exit_criteria,details)
            SELECT %s,%s,%s,coalesce(max(attempt),0)+1,%s,%s
            FROM planner_steps WHERE run_id=%s AND step=%s AND task_id IS NOT DISTINCT FROM %s
            RETURNING id""", (self.run_id, name, task_id, EXITS[name], Jsonb(details),
                              self.run_id, name, task_id)).fetchone()
        record = Step(details=details)
        try:
            yield record
        except GraphInterrupt:
            record.finish("waiting", "owner_input_required")
            raise
        except ModelBudgetExceeded:
            record.finish("stopped", "model_call_limit")
            raise
        except PermissionError:
            record.finish("blocked", "authorization_or_policy_check")
            raise
        except BaseException as error:
            # Exception messages may include repository contents, credentials or model responses.
            record.finish("failed", type(error).__name__)
            raise
        finally:
            with self.db.transaction():
                self.db.execute("""UPDATE planner_steps SET status=%s,reason=%s,details=%s,
                                   finished_at=clock_timestamp() WHERE id=%s AND status='running'""",
                                (record.status, record.reason, Jsonb(record.details), row["id"]))
                if self.memory:
                    self.memory.record_step(row["id"])


def history(db, scope, job, *, run_id=None, task_id=None):
    """Return one run for the exact intake revision, optionally restricted to one task."""
    row = db.execute("""
        SELECT r.id FROM planner_runs r JOIN planner_steps s ON s.run_id=r.id
        WHERE r.scope=%s AND r.request_id=%s AND r.revision=%s AND (%s::text IS NULL OR r.id=%s)
        GROUP BY r.id ORDER BY max(s.id) DESC LIMIT 1
        """, (scope, job["id"], job["revision"], run_id, run_id)).fetchone()
    if not row:
        return {"run_id": None, "steps": []}
    steps = db.execute("""
        SELECT id,step,task_id,attempt,status,reason,exit_criteria,details,
               started_at::text AS started_at,finished_at::text AS finished_at,
               round(extract(epoch FROM finished_at-started_at)*1000)::bigint AS duration_ms
        FROM planner_steps WHERE run_id=%s AND (%s::text IS NULL OR task_id=%s) ORDER BY id
        """, (row["id"], task_id, task_id)).fetchall()
    return {"run_id": row["id"], "steps": steps}
