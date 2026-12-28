"""PostgreSQL integration checks. All changes roll back after each test."""
import os
import tempfile
from pathlib import Path
import unittest
from uuid import uuid4
from unittest.mock import patch

from psycopg.types.json import Jsonb

from . import policy, router, versions
from .memory import Memory
from .trace import Trace
from .workflow_fixture import isolated_database


@unittest.skipUnless(os.getenv("SAARANG_PLANNER_DB"), "Requires a local planner database")
class SharedMemory(unittest.TestCase):
    def setUp(self):
        self.db = isolated_database(self, Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(self.db.transaction(force_rollback=True))
        policy.setup(self.db)
        self.prefix = uuid4().hex
        parent = None
        for level in ("org", "division", "project", "repo"):
            scope = self.prefix + level
            self.db.execute("INSERT INTO scopes VALUES (%s,%s,%s,%s)",
                            (scope, level, parent, "test/repo" if level == "repo" else None))
            parent = scope
        self.scope = scope
        self.run_id = self.new_run(1)
        for agent in ("planner", "developer", "reviewer"):
            for name in ("memory", "memory_read", "memory_write"):
                self.db.execute("INSERT INTO agent_grants VALUES (%s,%s,%s,true)", (scope, agent, name))
        trace = Trace(self.db, self.run_id)
        trace.memory = Memory(self.db, self.run_id, "planner")
        for task in ("T1", "T2"):
            with trace.step("handoff", task_id=task) as step:
                step.finish("scheduled", "awaiting_approval")

    def new_run(self, revision, request="story:one", policy_hash="test"):
        name = uuid4().hex
        self.db.execute("""INSERT INTO planner_runs(id,scope,request_id,revision,policy_hash,route)
                           VALUES (%s,%s,%s,%s,%s,'{}')""", (name, self.scope, request, revision, policy_hash))
        return name

    def test_task_sharing_and_retry(self):
        writer = Memory(self.db, self.run_id, "developer", task_id="T1")
        reader = Memory(self.db, self.run_id, "reviewer", task_id="T1")
        first = writer.record("check-1", "test", "failed", evidence_ref="result-1")
        self.assertEqual(first, writer.record("check-1", "test", "failed", evidence_ref="result-1"))
        with self.assertRaises(ValueError):
            writer.record("check-1", "test", "passed")
        self.assertEqual([(r["agent"], r["outcome"]) for r in reader.recall()],
                         [("developer", "failed"), ("planner", "scheduled")])
        self.assertEqual(reader.recall(after_id=first), [])
        writer.record("check-2", "test", "passed")
        self.assertEqual([r["outcome"] for r in reader.recall(after_id=first)], ["passed"])
        for index in range(3, 25):
            writer.record(f"check-{index}", "test", "passed")
        page = reader.recall(after_id=first)
        self.assertEqual(len(page), 20)
        remaining = reader.recall(after_id=page[-1]["id"])
        self.assertEqual(len(remaining), 3)
        self.assertEqual(len({row["id"] for row in page + remaining}), 23)
        self.assertEqual(reader.recall(after_id=remaining[-1]["id"]), [])
        sibling = Memory(self.db, self.run_id, "reviewer", task_id="T2")
        self.assertEqual(sibling.recall(after_id=first), [])
        self.assertEqual([r["outcome"] for r in sibling.recall()], ["scheduled"])
        with self.assertRaises(PermissionError):
            Memory(self.db, self.run_id, "reviewer", task_id="T3")

    def test_conversation_is_run_scoped_and_excludes_sibling_edits(self):
        trace = Trace(self.db, self.run_id)
        trace.memory = Memory(self.db, self.run_id, "developer", task_id="T1")
        with trace.step("implement", task_id="T1", model="test-model") as step:
            step.turn = {"schema": "Candidate", "reply": {"edits": "private content"}}
        sibling = Memory(self.db, self.run_id, "reviewer", task_id="T2")
        self.assertNotIn("private content", str(sibling.conversation({})))
        same = Memory(self.db, self.run_id, "reviewer", task_id="T1")
        self.assertEqual(same.conversation({})[-1]["reply"]["edits"], "private content")
        self.assertEqual(Memory(self.db, self.new_run(2), "planner").conversation({}), [])
        self.db.execute("UPDATE agent_events SET payload='{}' WHERE run_id=%s AND phase='finished'",
                        (self.run_id,))
        with self.assertRaises(PermissionError):
            same.conversation({})

    def test_planner_recall_excludes_unrelated_requests_and_current_run(self):
        current = Memory(self.db, self.new_run(2), "planner")
        current.record("start", "preflight", "passed")
        self.assertEqual([r["revision"] for r in current.recall()], [1, 1])
        self.assertEqual(Memory(self.db, self.new_run(2, "story:two"), "planner").recall(), [])

    def test_approved_plan_requires_matching_intake_and_live_approval(self):
        job = {"id": "story:one", "repository": "test/repo", "revision": 1, "title": "Original"}
        plan = {"policy_hash": "test", "request": job, "decisions": [{"choice": "Keep the first value."}],
                "tasks": [{"id": "T1", "steps": ["Keep the first value."], "checks": ["A1"]}]}
        self.db.execute("UPDATE planner_runs SET spec=%s,spec_hash=%s,approved_by='owner' WHERE id=%s",
                        (Jsonb(plan), policy.digest(plan), self.run_id))
        with Trace(self.db, self.run_id).step("approve"):
            pass
        memory = Memory(self.db, self.new_run(1, policy_hash="updated"), "planner")
        self.assertEqual(memory.approved_plan(job)["decisions"], plan["decisions"])
        with self.assertRaises(PermissionError):
            memory.approved_plan({**job, "title": "Changed"})
        self.assertIsNone(Memory(self.db, self.new_run(2), "planner").approved_plan(job))
        self.assertIsNone(Memory(self.db, self.new_run(1, "story:other"), "planner").approved_plan(job))
        self.db.execute("UPDATE planner_runs SET paused=true WHERE id=%s", (self.run_id,))
        self.assertIsNone(memory.approved_plan(job))
        self.db.execute("UPDATE planner_runs SET paused=false, spec='{}' WHERE id=%s", (self.run_id,))
        with self.assertRaises(PermissionError):
            memory.approved_plan(job)
        self.db.execute("UPDATE planner_runs SET approved_by=NULL WHERE id=%s", (self.run_id,))
        self.assertIsNone(memory.approved_plan(job))

    def test_developer_trace_shared_with_reviewer(self):
        trace = Trace(self.db, self.run_id)
        trace.memory = Memory(self.db, self.run_id, "developer", task_id="T1")
        with trace.step("sandbox", task_id="T1") as step:
            step.finish("failed", "test_failed")
        reviewer = Memory(self.db, self.run_id, "reviewer", task_id="T1")
        latest = reviewer.recall()[0]
        self.assertEqual((latest["agent"], latest["action"], latest["outcome"]),
                         ("developer", "sandbox", "failed"))
        self.assertIsNotNone(latest["step_id"])

    def test_denied_and_revoked_access(self):
        agent = Memory(self.db, self.run_id, "reviewer", task_id="T1")
        self.db.execute("UPDATE agent_grants SET enabled=false WHERE scope=%s AND agent='reviewer'",
                        (self.scope,))
        with self.assertRaises(PermissionError):
            agent.recall()
        with self.assertRaises(PermissionError):
            agent.record("check-1", "review", "passed")

    def test_repository_release_override_and_org_denial(self):
        org = self.prefix + "org"
        for scope in (org, self.scope):
            self.db.execute("INSERT INTO agent_grants VALUES (%s,'developer','dev_router',true)", (scope,))
        previous = self.db.execute("SELECT version FROM active_capabilities WHERE capability='dev_router'").fetchone()
        self.assertIsNotNone(previous)
        version = versions.publish(self.db, "dev_router", "tool", settings={"max_files": 7})
        self.db.execute("INSERT INTO agent_releases VALUES (%s,'developer','dev_router',%s)",
                        (org, previous["version"]))
        self.db.execute("INSERT INTO agent_releases VALUES (%s,'developer','dev_router',%s)",
                        (self.scope, version))

        def resolve():
            grants = policy.resolve(self.db, self.scope, "test/repo", agent="developer")
            return policy.require(grants, "dev_router", "tool")

        self.assertEqual(resolve()["max_files"], 7)
        versions.set_active(self.db, "dev_router", version, False)
        with self.assertRaises(PermissionError):
            resolve()
        self.db.execute("DELETE FROM agent_releases WHERE scope=%s", (self.scope,))
        self.assertNotEqual(resolve().get("max_files"), 7)
        self.db.execute("UPDATE agent_grants SET enabled=false WHERE scope=%s AND agent='developer'", (org,))
        with self.assertRaises(PermissionError):
            resolve()



class RoleSkills(unittest.TestCase):
    def test_roles_require_granted_skills_and_ignore_unrelated_stages(self):
        for role in ("reviewer", "tester"):
            grants = {"skills": [{"stage": "security", "capability": "custom"}],
                      "grants": {name: {"version": 1} for name in router.ROLE_SKILLS[role]}}
            context = {"api": False, "security": False}
            with patch("planner.policy.require", side_effect=lambda grants, name, kind: name):
                _, versions = router.instructions(grants, "bug", context, role=role)
            self.assertEqual(set(versions), set(router.ROLE_SKILLS[role]))
            with self.assertRaises(PermissionError):
                router.instructions({"skills": [], "grants": {}}, "bug", context, role=role)
