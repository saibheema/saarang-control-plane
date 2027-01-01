"""Host-side episodes. The runner supplies the trusted agent identity and task."""
import json
import re

from psycopg import sql

from . import policy


def model_reply(turn):
    # JSONB canonicalizes object keys. Some fixture inputs are ordered maps.
    reply = turn["reply"]
    if "ordered_reply" not in turn:
        return reply
    ordered = json.loads(turn["ordered_reply"])
    if policy.digest(ordered) != policy.digest(reply):
        raise PermissionError("Ordered fixture differs from the durable reply")
    return ordered


class Memory:
    def __init__(self, db, run_id, agent, *, task_id=None):
        self.db = db
        self.run_id = run_id
        self.agent = agent
        self.task_id = task_id
        self.run = db.execute("""
            SELECT r.scope, r.request_id, r.revision, s.repository,
                   r.handoff_protocol, r.spec->'intake_requirements' AS requirements
            FROM planner_runs r JOIN scopes s ON s.id=r.scope WHERE r.id=%s
            """, (run_id,)).fetchone()
        if not self.run or not agent or (agent != "planner" and not task_id):
            raise PermissionError("Bind memory to a known run and assigned task")
        if task_id and not db.execute("""
            SELECT 1 FROM planner_steps WHERE run_id=%s AND task_id=%s
                AND step='handoff' AND status='scheduled'
            """, (run_id, task_id)).fetchone():
            raise PermissionError("Unknown task in this run")

    def require(self, capability):
        grants = policy.resolve(self.db, self.run["scope"], self.run["repository"], self.agent)
        policy.require(grants, "memory", "script")
        return policy.require(grants, capability, "tool")

    def record(self, event_key, action, outcome, *, evidence_ref=None):
        """A retry with the same key must describe the same event."""
        self.require("memory_write")
        row = self.db.execute("""
            INSERT INTO agent_memory(run_id,agent,task_id,event_key,action,outcome,evidence_ref)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(run_id,agent,task_id,event_key) DO UPDATE SET event_key=EXCLUDED.event_key
            WHERE agent_memory.action=EXCLUDED.action AND agent_memory.outcome=EXCLUDED.outcome
                AND agent_memory.evidence_ref IS NOT DISTINCT FROM EXCLUDED.evidence_ref
            RETURNING id
            """, (self.run_id, self.agent, self.task_id or "", event_key, action, outcome, evidence_ref)).fetchone()
        if not row:
            raise ValueError("The event key already identifies a different outcome")
        return row["id"]

    def record_step(self, step_id):
        """Called in the same transaction that closes the step."""
        self.require("memory_write")
        row = self.db.execute("""
            INSERT INTO agent_memory(run_id,agent,task_id,event_key,action,outcome,step_id)
            SELECT run_id,%s,coalesce(task_id,''),'step:' || id,step,status,id
            FROM planner_steps WHERE id=%s AND run_id=%s AND status<>'running'
                AND (%s::text IS NULL OR task_id=%s)
            RETURNING id
            """, (self.agent, step_id, self.run_id, self.task_id, self.task_id)).fetchone()
        if not row:
            raise PermissionError("Step is outside the assigned run or task")

    def recall(self, *, after_id=None):
        """Task IDs can be reused in a new plan. Only the planner sees prior revisions."""
        if after_id is not None and (type(after_id) is not int or not 0 <= after_id < 2**63):
            raise ValueError("Invalid episode cursor")
        limit = self.require("memory_read").get("limit", 20)
        # A cursor must return the oldest unseen page so the caller never skips events.
        order = "m.id ASC" if after_id is not None else "r.revision DESC, m.id DESC"
        return self.db.execute(f"""
            SELECT m.id, r.revision, m.agent, nullif(m.task_id,'') AS task_id,
                   m.action, m.outcome, m.step_id, m.evidence_ref,
                   r.spec_hash, r.approved_by IS NOT NULL AS approved
            FROM agent_memory m JOIN planner_runs r ON r.id=m.run_id
            WHERE r.scope=%s AND r.request_id=%s AND r.revision<=%s AND m.id>%s
              AND (CASE WHEN %s::text IS NULL THEN r.id<>%s
                        ELSE r.id=%s AND m.task_id=%s END)
            ORDER BY {order} LIMIT %s
            """, (self.run["scope"], self.run["request_id"], self.run["revision"],
                  after_id or 0, self.task_id, self.run_id, self.run_id, self.task_id, limit)).fetchall()

    def approved_plan(self, job, reference=None):
        """Read planning decisions for this exact intake. Never transfer an approval."""
        self.require("memory_read")
        if self.agent != "planner" or self.task_id:
            raise PermissionError("Only the planner may recall approved decisions")
        schema, run_id, checksum = reference or (None, None, None)
        if reference and not (re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema)
                              and all(re.fullmatch(r"[a-f0-9]{64}", v) for v in (run_id, checksum))):
            raise ValueError("Invalid approved plan reference")
        prefix = sql.SQL("{}.").format(sql.Identifier(schema)) if schema else sql.SQL("")
        rows = self.db.execute(sql.SQL("""
            SELECT r.id,r.spec,r.spec_hash,r.policy_hash
            FROM {prefix}planner_runs r JOIN {prefix}scopes s ON s.id=r.scope
            WHERE r.scope=%s AND r.request_id=%s AND r.revision=%s AND s.repository=%s
              AND r.mode='plan' AND r.id<>%s AND r.approved_by IS NOT NULL AND NOT r.paused
              AND (%s::text IS NULL OR r.id=%s AND r.spec_hash=%s)
              AND EXISTS (SELECT 1 FROM {prefix}planner_steps a
                          WHERE a.run_id=r.id AND a.step='approve' AND a.status='passed')
            ORDER BY r.id LIMIT 2
        """).format(prefix=prefix), (self.run["scope"], self.run["request_id"], self.run["revision"],
                                     self.run["repository"], self.run_id, run_id, run_id, checksum)).fetchall()
        if len(rows) != 1:
            if reference:
                raise PermissionError("Missing or revoked approved plan for this intake")
            return None
        row = rows[0]
        plan = row["spec"]
        if not plan or policy.digest(plan) != row["spec_hash"] or plan["policy_hash"] != row["policy_hash"]:
            raise PermissionError("Changed approved plan")
        if plan["request"] != job:
            raise PermissionError("Approved plan belongs to different intake content")
        return {"run_id": row["id"], "spec_hash": row["spec_hash"],
                "decisions": plan["decisions"],
                "tasks": [{k: task[k] for k in ("id", "steps", "checks")} for task in plan["tasks"]]}

    @property
    def reference_only(self):
        return self.run["handoff_protocol"] == 1 or self.run["requirements"] is not None

    def run_envelope(self):
        return {"version": 1, "run_id": self.run_id, "intake_id": self.run["request_id"],
                "revision": self.run["revision"]}

    def approved_task_context(self, feed):
        """Project approved design constraints, not a replay of the Planner turn."""
        if (self.agent not in ("developer", "reviewer") or not self.task_id
                or (feed["run_id"], feed["task_id"]) != (self.run_id, self.task_id)):
            raise PermissionError("Approved constraints require the assigned review or implementation task")
        self.require("memory_read")
        row = self.db.execute("""SELECT spec,spec_hash FROM planner_runs
                                 WHERE id=%s AND approved_by IS NOT NULL AND NOT paused""",
                              (self.run_id,)).fetchone()
        if not row or row["spec_hash"] != feed["spec_hash"] or policy.digest(row["spec"]) != row["spec_hash"]:
            raise PermissionError("Missing or changed approved task context")
        plan = row["spec"]
        tasks = [task for task in plan["tasks"] if task["id"] == self.task_id]
        if len(tasks) != 1:
            raise PermissionError("Missing or ambiguous approved task")
        citations = set(tasks[0]["nodes"]) | set(plan.get("inputs", {}))
        return {key: plan[key] for key in ("goal", "exclusions", "test_boundary")} | {
            "decisions": [decision for decision in plan["decisions"] if decision["source"] in citations],
        }

    def task_feed(self, handoff):
        """Resolve the approved task by ID and return only bounded, same-task episode references."""
        if not self.task_id or handoff["task"] != self.task_id:
            raise PermissionError("Task feed requires the assigned handoff")
        episodes = self.recall()
        row = self.db.execute("""
            SELECT s.id, s.details->>'handoff_digest' AS digest, r.spec_hash
            FROM planner_steps s JOIN planner_runs r ON r.id=s.run_id
            WHERE s.run_id=%s AND s.task_id=%s AND s.step='handoff'
              AND s.status='scheduled' AND r.approved_by IS NOT NULL AND NOT r.paused
            """, (self.run_id, self.task_id)).fetchone()
        if not row or row["digest"] != policy.digest(handoff):
            raise PermissionError("Missing or changed approved handoff")
        envelope = {"run_id": self.run_id, "task_id": self.task_id, "spec_hash": row["spec_hash"],
                "handoff_step_id": row["id"], "handoff_digest": row["digest"],
                "episodes": [{key: item[key] for key in ("id", "step_id", "agent", "action", "outcome")}
                             for item in episodes]}
        if self.reference_only:
            from . import checklist

            bound = checklist.load(self.db, self.run_id, handoff)
            if not bound:
                raise PermissionError("Missing checklist for reference handoff")
            envelope.update(self.run_envelope(), checklist_id=bound["id"], parent_ids=bound["parents"])
            if self.run["requirements"]:
                envelope["requirements"] = self.run["requirements"]
        return envelope

    def conversation(self, data):
        """Resolve this run's turns for the host. A sibling's private edits stay in its task."""
        self.require("memory_read")
        rows = self.db.execute("""
            SELECT id,step_id,agent,task_id,payload,digest FROM agent_events
            WHERE run_id=%s AND phase='finished' ORDER BY id
            """, (self.run_id,)).fetchall()
        history = []
        for row in rows:
            payload = row["payload"]
            if policy.digest(payload) != row["digest"]:
                raise PermissionError("Changed conversation event")
            item = {key: row[key] for key in ("id", "step_id", "agent", "task_id")}
            item.update(step=payload["step"], status=payload["status"], reason=payload["reason"])
            turn = payload.get("turn")
            if turn:
                item.update(schema=turn["schema"], model=payload["model"])
                if "capability" in payload:
                    item["capability"] = payload["capability"]
                if self.reference_only:
                    item["reply_digest"] = policy.digest(turn["reply"])
                elif self.agent == "tester" or row["task_id"] in (None, self.task_id):
                    item["reply"] = self.project_reply(turn, data)
            elif payload["step"] in ("check_ui", "check_methods", "sandbox", "browser_gate", "test_wave",
                                     "test_browser", "test_scenarios", "test_acceptance", "handoff", "approve", "clarify"):
                item.update({k: payload[k] for k in ("candidate", "acceptance_ids", "failed_check_ids",
                                                     "handoff_digest", "spec_hash", "suite_digest", "case_ids")
                             if k in payload})
            else:
                continue
            history.append(item)
        return history

    def project_reply(self, turn, data):
        """Reference values already supplied in this request instead of repeating entire files."""
        reply = model_reply(turn)
        schema = turn["schema"]
        for field in ("draft", "triage", "current_ui", "previous_ui"):
            if reply == data.get(field):
                return {"provided_as": field}
        if schema == "NativeDraft" and self.agent != "planner":
            # Required checks are already in the handoff. Preserve the planner's reasoning and links.
            return {k: reply[k] for k in ("goal", "problem", "solution", "decisions", "exclusions",
                                         "scenarios", "test_boundary")}
        if schema == "AcceptancePlan":
            cases = reply["cases"]
            if data.get("fixtures", {}).get("cases", [])[:len(cases)] == cases:
                return {"provided_as": "fixtures"}
            if data.get("correction", {}).get("previous_cases") == cases:
                return {"provided_as": "correction.previous_cases"}
        if schema == "AcceptancePlan" and self.agent == "developer" and "independent_tests" in data:
            return {"provided_as": "independent_tests"}
        if schema == "Verdict" and self.agent == "developer":
            # Keep the reviewer's untrusted prose out of the developer's instructions.
            return {"findings": [{k: f[k] for k in ("check_id", "issue", "condition", "path", "line")}
                                  for f in reply["findings"]]}
        if schema == "ExportTests" and data.get("previous_tests"):
            if all(data["previous_tests"].get(key) == body for key, body in reply["bodies"].items()):
                return {"provided_as": "previous_tests", "keys": sorted(reply["bodies"])}
        return reply
