import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import delivery, policy


class GitHub:
    def __init__(self, repo):
        self.repo = repo
        self.base = "a"*40
        self.head = "b"*40
        self.ref = None
        self.pull = None
        self.writes = []
        self.comments = []
        self.reviews = []
        self.lost = False
        self.change = "def value(): return 1\n"

    def __call__(self, path, body=None):
        if body:
            self.writes.append(path)
        if path == "user":
            return {"login": "owner"}
        if path == "repos/" + self.repo:
            return {"full_name": self.repo, "permissions": {"push": True}, "archived": False,
                    "default_branch": "main"}
        if path.endswith("/commits/main"):
            return {"sha": self.base, "commit": {"tree": {"sha": "c"*40}}}
        if "/git/commits/" in path:
            sha = path.split("/")[-1]
            return {"sha": sha, "parents": [] if sha == self.base else [{"sha": self.base}],
                    "tree": {"sha": "c"*40 if sha == self.base else "d"*40}}
        if "/git/trees/" in path:
            sha = path.split("/")[-1].split("?")[0]
            data = ("def value(): return 0\n" if sha == "c"*40 else self.change).encode()
            blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            return {"sha": sha, "truncated": False,
                    "tree": [{"path": "app.py", "type": "blob", "mode": "100644", "sha": blob}]}
        if path.endswith("/git/trees"):
            return {"sha": "d"*40}
        if path.endswith("/git/commits"):
            return {"sha": self.head}
        if path.endswith("/git/refs"):
            self.ref = {"ref": body["ref"], "object": {"type": "commit", "sha": body["sha"]}}
            return self.ref
        if "/git/matching-refs/" in path:
            return [self.ref] if self.ref else []
        if "/pulls?" in path:
            return [self.pull] if self.pull else []
        if path.endswith("/pulls"):
            self.pull = {"number": 9, "html_url": f"https://github.com/{self.repo}/pull/9",
                         "user": {"login": "owner"}, "draft": body["draft"], "state": "open",
                         "head": {"sha": self.head, "ref": body["head"], "repo": {"full_name": self.repo}},
                         "base": {"sha": self.base, "ref": body["base"], "repo": {"full_name": self.repo}}}
            if self.lost:
                raise TimeoutError("Lost response")
            return self.pull
        if path.endswith("/pulls/9"):
            return self.pull
        if "/issues/9/comments?" in path:
            return self.comments
        if "/pulls/9/comments?" in path:
            return []
        if "/pulls/9/reviews?" in path:
            return self.reviews
        if path.endswith("/permission"):
            return {"permission": "read" if "stranger" in path else "write"}
        raise AssertionError(path)


@unittest.skipUnless(os.getenv("SAARANG_PLANNER_DB"), "Requires a local planner database")
class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["SAARANG_PLANNER_DB"], autocommit=True, row_factory=dict_row)
        self.addCleanup(self.db.close)
        self.enterContext(self.db.transaction(force_rollback=True))
        policy.setup(self.db)
        self.run_id = uuid4().hex
        self.repo = "owner/project"
        parent = None
        for level in ("org", "division", "project", "repo"):
            scope = self.run_id + level
            self.db.execute("INSERT INTO scopes VALUES (%s,%s,%s,%s)",
                            (scope, level, parent, self.repo if level == "repo" else None))
            parent = scope
        self.scope = scope
        for name in ("delivery", "github_publish", "github_watch"):
            self.db.execute("INSERT INTO agent_grants VALUES (%s,'delivery',%s,true)", (scope, name))
        grants = policy.resolve(self.db, scope, self.repo, agent="delivery")
        self.gh = GitHub(self.repo)
        self.job = {"id": "story:1", "revision": 1, "title": "Return one", "repository": self.repo}
        spec = {"request": self.job, "commit": self.gh.base, "task_order": ["T1"],
                "acceptance": [{"id": "A1"}], "metrics": [],
                "execution": {"delivery_policy_hash": policy.digest(grants),
                              "waves": [{"handoffs": [{"task": "T1"}]}]}}
        self.checksum = policy.digest(spec)
        self.db.execute("""INSERT INTO planner_runs(id,scope,request_id,revision,policy_hash,route,
                        spec,spec_hash,approved_by) VALUES (%s,%s,'story:1',1,'policy','{}',%s,%s,'owner')""",
                        (self.run_id, scope, Jsonb(spec), self.checksum))
        edits = {"app.py": self.gh.change}
        digest = policy.digest(edits)
        receipts = [{"passed": True, "candidate": digest, "review": {"passed": True, "candidate": digest}},
                    {"passed": True, "security": {"passed": True}, "independent_cases": {"T1": ["test_value"]},
                     "acceptance_ids": ["A1"]}]
        self.db.execute("INSERT INTO build_waves(run_id,wave,edits,digest,receipts) VALUES (%s,1,%s,%s,%s)",
                        (self.run_id, Jsonb(edits), digest, Jsonb(receipts)))
        self.build = SimpleNamespace(check=lambda db: None, current_job=lambda: self.job, deadline=float("inf"))
        self.result = {"status": "verified", "spec_hash": self.checksum, "run_id": self.run_id,
                       "edits": edits, "candidate": digest, "base": self.gh.base}
        self.agent = delivery.Delivery(self.db, self.run_id, request=self.gh)

    def test_open_watch_and_learn(self):
        opened = self.agent.publish(self.build, self.result)
        self.assertEqual(opened["status"], "awaiting_review")
        self.assertFalse(self.gh.pull["draft"])
        self.assertEqual(len(self.gh.writes), 4)
        self.assertEqual(self.agent.publish(self.build, self.result), opened)
        self.assertEqual(len(self.gh.writes), 4)
        self.gh.comments = [{"user": {"type": "User", "login": name}, "id": number,
                             "body": "/saarang recheck"} for number, name in enumerate(("stranger", "reviewer"))]
        ran = []
        self.agent.watch(lambda: ran.append("qa"))
        self.agent.watch(lambda: ran.append("qa"))
        self.assertEqual(ran, ["qa"])
        self.gh.reviews = [{"id": 8, "user": {"login": "reviewer", "type": "User"},
                            "commit_id": self.gh.head, "state": "APPROVED", "body": ""}]
        self.assertEqual(self.agent.watch()["status"], "approved")
        self.gh.pull.update(state="closed", merged_at="2026-01-01T00:00:00Z")
        self.assertEqual(self.agent.watch()["status"], "merged")
        self.assertEqual(self.agent.watch()["status"], "merged")
        self.assertEqual(len(self.gh.writes), 4)
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM learnings WHERE scope=%s",
                                         (self.scope,)).fetchone()["n"], 1)
        events = self.db.execute("SELECT event,details FROM run_log WHERE run_id=%s ORDER BY id",
                                 (self.run_id,)).fetchall()
        self.assertEqual(events[-1]["event"], "learning_proposed")
        self.assertNotIn("/saarang", str(events))

    def test_lost_pr_response_reconciles(self):
        self.gh.lost = True
        with self.assertRaises(TimeoutError):
            self.agent.publish(self.build, self.result)
        self.assertEqual(self.agent.record()["status"], "pr_pending")
        self.assertEqual(self.agent.publish(self.build, self.result)["status"], "awaiting_review")
        self.assertEqual(len(self.gh.writes), 4)

    def test_unverified_or_changed_candidate_cannot_write(self):
        self.result["edits"]["app.py"] = "unexpected"
        with self.assertRaises(PermissionError):
            self.agent.publish(self.build, self.result)
        self.assertEqual(self.gh.writes, [])

    def test_wrong_head_does_not_approve(self):
        self.agent.publish(self.build, self.result)
        self.gh.reviews = [{"id": 8, "user": {"login": "reviewer", "type": "User"},
                           "commit_id": "0"*40, "state": "APPROVED", "body": ""}]
        self.assertEqual(self.agent.watch()["status"], "awaiting_review")
        self.gh.pull["head"]["sha"] = "0"*40
        self.assertEqual(self.agent.watch()["status"], "blocked")
        self.gh.pull.update(state="closed", merged_at=None)
        self.assertEqual(self.agent.watch()["status"], "closed")

    def test_maintainer_change_produces_one_unapproved_followup(self):
        self.agent.publish(self.build, self.result)
        self.gh.comments = [{"id": 22, "body": "/saarang change Preserve whitespace in exported labels.",
                             "user": {"login": "reviewer", "type": "User"}}]
        self.assertEqual(self.agent.watch()["status"], "changes_requested")
        self.agent.watch()
        followups = self.db.execute("SELECT event_key FROM delivery_followups WHERE run_id=%s",
                                    (self.run_id,)).fetchall()
        self.assertEqual(len(followups), 1)
        key = followups[0]["event_key"]
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, SAARANG_REPOSITORY=self.repo):
            journal = Path(folder) / "jobs.sqlite"
            job = self.agent.followup(key, journal)
            self.assertEqual(self.agent.followup(key, journal), job)
            from .__main__ import intake
            self.assertIn("Preserve whitespace", intake(journal, job)["description"])
        self.assertEqual(len(self.gh.writes), 4)

    def test_failed_recheck_is_not_repeated_on_every_poll(self):
        self.agent.publish(self.build, self.result)
        self.gh.comments = [{"id": 44, "body": "/saarang recheck", "user": {"login": "reviewer", "type": "User"}}]
        calls = []

        def fail():
            calls.append(1)
            raise ValueError("private output")

        self.assertEqual(self.agent.watch(fail)["status"], "blocked")
        self.assertEqual(self.agent.watch(fail)["status"], "blocked")
        self.assertEqual(calls, [1])
