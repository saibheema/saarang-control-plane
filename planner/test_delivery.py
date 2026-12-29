import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import delivery, policy
from saarang import linear
from .github_fixture import GitHub
from .trace import Trace
from .workflow_fixture import WorkflowFixture, isolated_database


@unittest.skipUnless(os.getenv("SAARANG_PLANNER_DB"), "Requires a local planner database")
class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.db = isolated_database(self, Path(self.enterContext(tempfile.TemporaryDirectory())))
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
                              "review_graph": {"version": 1, "commit": self.gh.base},
                              "waves": [{"handoffs": [{"task": "T1"}]}]}}
        self.checksum = policy.digest(spec)
        self.db.execute("""INSERT INTO planner_runs(id,scope,request_id,revision,policy_hash,route,
                        spec,spec_hash,approved_by) VALUES (%s,%s,'story:1',1,'policy','{}',%s,%s,'owner')""",
                        (self.run_id, scope, Jsonb(spec), self.checksum))
        edits = {"app.py": self.gh.change}
        digest = policy.digest(edits)
        receipts = [{"passed": True, "candidate": digest,
                     "review": {"passed": True, "candidate": digest, "impact": {"step_id": 1}}},
                    {"passed": True, "security": {"passed": True}, "independent_cases": {"T1": ["test_value"]},
                     "acceptance_ids": ["A1"], "candidate": digest, "impact_regression": {"candidate": digest}}]
        with Trace(self.db, self.run_id).step("integrate", wave=1, receipts_digest=policy.digest(receipts)):
            pass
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

    def test_changed_impact_receipt_cannot_publish(self):
        receipt = self.db.execute("SELECT receipts FROM build_waves WHERE run_id=%s", (self.run_id,)).fetchone()["receipts"]
        receipt[0]["review"]["impact"] = {"step_id": 2}
        self.db.execute("UPDATE build_waves SET receipts=%s WHERE run_id=%s", (Jsonb(receipt), self.run_id))
        with self.assertRaisesRegex(PermissionError, "impact review and regression evidence"):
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


class DeliveryIntegration(WorkflowFixture):
    def test_restart_after_publish_reuses_verified_wave_and_original_pr(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        first = self.build(checksum)
        before = list(self.calls)
        self.assertEqual(self.build(checksum), first)
        self.assertEqual(self.calls, before)
        self.assertEqual(len(self.repo.writes), 4)
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM build_waves").fetchone()["n"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM run_log").fetchone()["n"], 5)

    def test_pause_prevents_publication_before_any_write(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        run_id = self.trace()["run_id"]
        self.cli("pause", run_id)
        from .trace import Paused

        with self.assertRaises(Paused):
            self.build(checksum)
        self.assertEqual(self.repo.writes, [])
        self.cli("resume", run_id)
        self.assertEqual(self.build(checksum)["delivery"]["status"], "awaiting_review")
        self.assertEqual(len(self.repo.writes), 4)


class FeedbackBoundaries(unittest.TestCase):
    def test_linear_pagination_deduplication_and_identity(self):
        job = {"id": "linear:team:issue", "repository": "owner/project"}
        def page(identifier, after=None, team="team"):
            return {"data": {"issue": {"id": "issue", "team": {"id": team}, "comments": {
                "nodes": [{"id": identifier}], "pageInfo": {"endCursor": after, "hasNextPage": bool(after)}}}}}

        with patch.object(linear, "configured_team", return_value="team"), \
                patch.object(linear, "configured_repository", return_value="owner/project"), \
                patch.object(linear, "api_key", return_value="synthetic"), \
                patch.object(linear, "graphql", side_effect=[page("a", "next"), page("b"),
                                                             page("c", team="different")]) as call:
            self.assertEqual([item["id"] for item in delivery.linear_comments(job)], ["a", "b"])
            self.assertEqual([args.args[1]["after"] for args in call.call_args_list], [None, "next"])
            with self.assertRaises(PermissionError):
                list(delivery.linear_comments(job))

    def test_incomplete_comment_page_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "pagination limit"):
            list(delivery.pages(lambda path: [{"id": i} for i in range(100)], "feedback"))
        with self.assertRaises(ValueError):
            list(delivery.pages(lambda path: {"not": "a list"}, "feedback"))


class DeliveryAdversarial(WorkflowFixture):
    def test_stale_human_review_and_publisher_self_approval_are_ignored(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        run = self.build(checksum)["run_id"]
        self.repo.reviews = [
            {"id": 1, "user": {"login": "owner", "type": "User"}, "state": "APPROVED",
             "commit_id": self.repo.head, "body": ""},
            {"id": 2, "user": {"login": "reviewer", "type": "User"}, "state": "APPROVED",
             "commit_id": "0"*40, "body": ""},
            {"id": 3, "user": {"login": "bot", "type": "Bot"}, "state": "APPROVED",
             "commit_id": self.repo.head, "body": ""},
        ]
        self.assertEqual(self.cli("watch", "--once", "--run", run)["status"], "awaiting_review")
        self.repo.reviews.append({"id": 4, "user": {"login": "reviewer", "type": "User"},
                                  "state": "APPROVED", "commit_id": self.repo.head, "body": ""})
        self.assertEqual(self.cli("watch", "--once", "--run", run)["status"], "approved")
        self.repo.reviews.append({**self.repo.reviews[-1], "id": 5, "state": "DISMISSED"})
        self.assertEqual(self.cli("watch", "--once", "--run", run)["status"], "awaiting_review")
        self.assertEqual(len(self.repo.writes), 4)

    def test_untrusted_comments_cannot_trigger_work_or_duplicate_approved_feedback(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        run = self.build(checksum)["run_id"]
        self.repo.comments = [{"id": 7, "user": {"type": "User", "login": "stranger"},
                               "body": "/saarang change modify the quantity"}]
        self.cli("watch", "--once", "--run", run)
        self.cli("watch", "--once", "--run", run)
        events = self.cli("run-log", run)
        self.assertEqual([item["event"] for item in events].count("feedback"), 1)
        self.assertNotIn("followup_queued", [item["event"] for item in events])
        self.assertEqual(len(self.repo.writes), 4)

    def test_unapproved_extra_edit_is_rejected_even_with_recomputed_digest(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        result = self.cli("build", "repo", self.job, checksum, "--db", self.journal)
        result["edits"]["unrelated.py"] = "pass\n"
        result["candidate"] = policy.digest(result["edits"])
        agent = delivery.Delivery(self.db, result["run_id"], request=self.repo)
        with self.assertRaisesRegex(PermissionError, "differs from the verified waves"):
            agent.verified(result)
        self.assertEqual(self.repo.writes, [])

    def test_lost_branch_response_reconciles_without_repeating_the_write(self):
        checksum = self.plan()["hash"]
        self.approve(checksum)
        request = self.repo

        def drop_response(path, body=None):
            result = request(path, body)
            if body and path.endswith("/git/refs"):
                raise TimeoutError("Lost branch response")
            return result

        self.repo = drop_response
        with self.assertRaises(TimeoutError):
            self.build(checksum)
        self.assertEqual(len(request.writes), 3)
        self.repo = request
        self.assertEqual(self.build(checksum)["delivery"]["status"], "awaiting_review")
        self.assertEqual(len(request.writes), 4)
        self.assertEqual([e["event"] for e in self.cli("run-log", self.trace()["run_id"])],
                         ["build_verified", "publication_prepared", "branch_intent",
                          "pull_request_intent", "awaiting_review"])
