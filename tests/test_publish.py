import hashlib
import json
import tempfile
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from saarang import linear, publish, project
from saarang.publish import api as github_api
from saarang.store import Conflict, Store
from saarang.store_common import event


class Draft(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "jobs.sqlite"
        self.store = Store(self.path)
        team = "11111111-1111-4111-8111-111111111111"
        self.repository = "owner/project"
        self.image = "sha256:" + "f"*64
        cases = {"labels": {"input": " QA ", "expected": "QA"}}
        case_file = Path(root.name) / "checks.json"
        case_file.write_text(json.dumps(cases))
        case_digest = project.case_digest(cases)
        settings = patch.dict("os.environ", LINEAR_TEAM_ID=team, SAARANG_REPOSITORY=self.repository,
                              SAARANG_CASES_FILE=str(case_file),
                              SAARANG_PLAN_FILES="labels.py", SAARANG_TEST_COMMAND="python3 -m unittest",
                              SAARANG_TEST_IMAGE=self.image, SAARANG_PUBLISH="1", SAARANG_EXPECTED_CHECKS="labels",
                              SAARANG_GITHUB_BOT="saarang[bot]")
        settings.start()
        self.addCleanup(settings.stop)
        self.ticket = linear.Ticket(team, "alpha", "TEST-1", "Normalize labels", "Trim whitespace",
                                    "https://linear.app/test/issue/TEST-1", "2026-12-01T12:00:00Z")
        self.job = self.store.import_linear(self.ticket, self.repository)
        self.base = "a"*40
        self.head = "b"*40
        self.plan = {"repository": self.repository, "branch": "main", "commit": self.base,
                     "scope": ["labels.py"], "files": ["labels.py"], "image": self.image,
                     "test_command": "python3 -m unittest", "protected": [], "expected_checks": ["labels"],
                     "case_digest": case_digest}
        self.sources = {"labels.py": "def normalize(label):\n    return label\n"}
        changes = {"labels.py": "def normalize(label):\n    return label.strip()\n"}
        self.evidence = {"passed": True, "base": self.base, "image": self.image, "changes": changes,
                         "test_command": self.plan["test_command"], "review": "Verified",
                         "before": {"exit": 1, "checks": {"labels": False}, "case_digest": case_digest},
                         "after": {"exit": 0, "checks": {"labels": True}, "case_digest": case_digest},
                         "suite": project.suite_digest(self.plan, self.sources),
                         "diff": "--- a/labels.py\n+++ b/labels.py\n@@ -1,2 +1,2 @@\n def normalize(label):\n-    return label\n+    return label.strip()\n",
                         "candidate": hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()}
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET state='review',plan=?,evidence=? WHERE id=?",
                       (json.dumps(self.plan), json.dumps(self.evidence), self.job))
        self.generation = self.store.power("on")
        self.writes = []
        self.pull = None
        self.ref = None
        self.response_lost = False
        self.direct = False
        for replacement in (patch.object(linear, "read_current", return_value=self.ticket),
                            patch("saarang.project.context", return_value=("main", self.base, self.sources)),
                            patch.object(publish, "app_jwt", return_value="test-jwt"),
                            patch.object(publish, "api", self.provider)):
            replacement.start()
            self.addCleanup(replacement.stop)

    def provider(self, token, path, body=None):
        if token == "test-jwt":
            if path == "app":
                return {"id": 1, "slug": "saarang"}
            if path == "repos/owner/project/installation":
                return {"id": 2, "app_id": 1, "app_slug": "saarang", "account": {"login": "owner"}}
            self.assertEqual(path, "app/installations/2/access_tokens")
            self.assertEqual(body["repositories"], ["project"])
            return {"token": "test-key", "permissions": body["permissions"],
                    "repositories": [{"full_name": self.repository}]}
        self.assertEqual(token, "test-key")
        if body:
            self.writes.append(path)
        if "/pulls?" in path:
            return [self.pull] if self.pull else []
        if path.endswith("/pulls/1"):
            return self.pull
        if path.endswith("/commits/main"):
            return {"sha": self.base, "commit": {"tree": {"sha": "c"*40}}}
        if path.endswith("/git/commits/" + self.head):
            return {"sha": self.head, "tree": {"sha": "d"*40}, "parents": [{"sha": self.base}]}
        if path.endswith("/git/commits/" + self.base):
            return {"sha": self.base, "tree": {"sha": "c"*40}}
        if "/git/trees/" in path:
            tree = path.split("/")[-1].split("?")[0]
            content = self.sources if tree == "c"*40 else self.evidence["changes"]
            data = content["labels.py"].encode()
            blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            return {"sha": tree, "truncated": False, "tree": [
                {"path": "labels.py", "type": "blob", "mode": "100644", "sha": blob}]}
        if "/git/matching-refs/" in path:
            return [self.ref] if self.ref else []
        if path.endswith("/git/trees"):
            self.assertEqual(body["base_tree"], "c"*40)
            return {"sha": "d"*40}
        if path.endswith("/git/commits"):
            self.assertEqual(body["parents"], [self.base])
            return {"sha": self.head}
        if path.endswith("/git/refs"):
            self.ref = {"ref": body["ref"], "object": {"type": "commit", "sha": body["sha"]}}
            return self.ref
        if path.endswith("/pulls"):
            self.assertIs(body["draft"], not self.direct)
            self.pull = {"draft": body["draft"], "state": "open", "number": 1, "html_url": "https://github.com/owner/project/pull/1",
                         "user": {"login": "owner" if self.direct else "saarang[bot]"}, "title": body["title"], "body": body["body"],
                         "head": {"ref": body["head"], "sha": self.head, "repo": {"full_name": self.repository}},
                         "base": {"ref": "main", "sha": self.base, "repo": {"full_name": self.repository}}}
            if self.response_lost:
                raise publish.PublicationError("Response lost")
            return self.pull
        raise AssertionError(path)

    def run_draft(self, action="publish"):
        approval = self.store.snapshot()["jobs"][0]["approval"]
        self.store.act(self.job, action, approval)
        self.store.run_claim(self.store.claim(self.generation, "repository"))
        return self.store.snapshot()["jobs"][0]

    def direct_story(self):
        self.direct = True
        self.job = self.store.file_story("11111111-1111-4111-8111-111111111111", self.repository,
                                         "Normalize labels", "Trim whitespace")
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET state='review',plan=?,evidence=? WHERE id=?",
                       (json.dumps(self.plan), json.dumps(self.evidence), self.job))
            event(db, self.job, "review", self.evidence)
            db.execute("UPDATE jobs SET evidence=(SELECT detail FROM events WHERE job=? AND kind='review') WHERE id=?",
                       (self.job, self.job))
        self.check = {"head_sha": self.head, "status": "in_progress", "conclusion": None}
        self.access = True

        def cli(path, active, body=None, *, method="POST", use_read_file=True):
            self.assertFalse(use_read_file)
            self.assertTrue(active())
            if path == "user":
                return {"login": "owner"}
            if path == "repos/owner/project":
                return {"full_name": self.repository, "archived": False, "permissions": {"push": self.access},
                        "allow_squash_merge": True}
            if "/check-runs?" in path:
                return {"total_count": 1, "check_runs": [self.check]}
            if "/status?" in path:
                return {"total_count": 0, "statuses": [], "sha": self.head}
            if "/actions/runs?" in path:
                return {"total_count": 1, "workflow_runs": [self.check]}
            if path.endswith("/merge"):
                self.assertEqual(method, "PUT")
                self.assertEqual(body, {"sha": self.head, "merge_method": "squash"})
                self.writes.append(path)
                return {"merged": True, "sha": "e"*40}
            result = self.provider("test-key", path, body)
            if path.endswith(("/pulls", "/pulls/1")):
                result.update(mergeable=True, mergeable_state="clean")
            return result

        mock = patch.object(project, "github_request", side_effect=cli)
        mock.start()
        self.addCleanup(mock.stop)
        return self.store.snapshot()["jobs"][0]

    def tick_release(self):
        self.store.run_claim(self.store.claim(self.generation, "repository"))
        return self.store.snapshot()["jobs"][0]

    def test_story_approval_creates_one_pr_and_merges_only_after_ci(self):
        job = self.direct_story()
        self.store.act(self.job, "release_story", job["approval"])
        self.assertEqual(self.writes, [])
        with self.assertRaises(Conflict):
            self.store.act(self.job, "release_story", job["approval"])
        linked = self.tick_release()
        self.assertEqual(linked["pr"], "https://github.com/owner/project/pull/1")
        self.assertEqual(linked["state"], "release_waiting")
        self.assertEqual(self.tick_release()["state"], "release_waiting")
        self.assertEqual(sum(e["kind"] == "publishing" for e in self.store.snapshot()["events"]), 1)
        self.assertNotIn("repos/owner/project/pulls/1/merge", self.writes)
        self.check.update(status="completed", conclusion="success")
        with patch("saarang.store.time.time", return_value=10**10):
            merged = self.tick_release()
        self.assertEqual(merged["state"], "complete")
        self.assertEqual(merged["pr_status"], "merged")
        self.assertEqual(self.store.story_patch(self.job, merged["approval"]), self.evidence["diff"])
        self.assertEqual(self.writes.count("repos/owner/project/pulls"), 1)
        self.assertEqual(self.writes.count("repos/owner/project/pulls/1/merge"), 1)
        self.assertIsNone(self.store.claim(self.generation, "repository"))

    def test_lost_story_pr_response_is_reconciled_without_a_second_write(self):
        job = self.direct_story()
        self.response_lost = True
        self.store.act(self.job, "release_story", job["approval"])
        pending = self.tick_release()
        self.assertEqual(pending["state"], "publication_pending")
        self.store.act(self.job, "release_story", pending["approval"])
        self.assertEqual(self.tick_release()["pr"], self.pull["html_url"])
        self.assertEqual(self.writes.count("repos/owner/project/pulls"), 1)

    def test_story_release_preserves_pr_when_checks_or_access_block_merge(self):
        for case in ("failed", "permissions", "changed head", "off"):
            with self.subTest(case=case):
                self.setUp()
                job = self.direct_story()
                self.store.act(self.job, "release_story", job["approval"])
                pr = self.tick_release()["pr"]
                self.check.update(status="completed", conclusion="success")
                if case == "failed":
                    self.check["conclusion"] = "failure"
                if case == "permissions":
                    self.access = False
                if case == "changed head":
                    self.pull["head"]["sha"] = "1"*40
                if case == "off":
                    self.store.power("off")
                    self.generation = self.store.power("on")
                    self.assertIsNone(self.store.claim(self.generation, "repository"))
                    blocked = self.store.snapshot()["jobs"][0]
                else:
                    blocked = self.tick_release()
                self.assertEqual(blocked["state"], "publication_pending")
                self.assertEqual(blocked["pr"], pr)
                self.assertNotIn("repos/owner/project/pulls/1/merge", self.writes)

    def test_already_accepted_story_links_only_the_explicitly_approved_pr(self):
        job = self.direct_story()
        self.store.act(self.job, "accept_story", job["approval"])
        accepted = self.store.snapshot()["jobs"][0]
        self.ref = {"ref": "refs/heads/reviewed", "object": {"type": "commit", "sha": self.head}}
        self.pull = {"draft": False, "state": "open", "number": 1, "html_url": "https://github.com/owner/project/pull/1",
                     "user": {"login": "owner"}, "head": {"ref": "reviewed", "sha": self.head, "repo": {"full_name": self.repository}},
                     "base": {"ref": "main", "sha": self.base, "repo": {"full_name": self.repository}}}
        with self.assertRaises(Conflict):
            self.store.act(self.job, "release_story", accepted["approval"], self.pull["html_url"] + "@" + self.base)
        self.store.act(self.job, "release_story", accepted["approval"], self.pull["html_url"] + "@" + self.head)
        self.assertEqual(self.tick_release()["pr"], self.pull["html_url"])
        self.assertEqual(self.writes, [])
        self.check.update(status="completed", conclusion="success")
        self.assertEqual(self.tick_release()["state"], "complete")
        self.assertEqual(self.writes, ["repos/owner/project/pulls/1/merge"])

    def test_app_identity_checked_before_issuing_installation_token(self):
        with patch.object(publish, "api", return_value={"id": 1, "slug": "other"}) as api:
            with self.assertRaises(publish.PublicationError):
                self.run_draft()
            api.assert_called_once_with("test-jwt", "app", None)
        self.assertEqual(self.writes, [])

    def test_late_pr_can_be_adopted_after_both_objects_appeared_missing(self):
        self.response_lost = True
        pending = self.run_draft()
        pull, ref = self.pull, self.ref
        self.pull = self.ref = None
        self.store.act(self.job, "confirm_missing", pending["approval"])
        self.store = Store(self.path)
        self.pull, self.ref = pull, ref
        self.assertEqual(self.run_draft("reconcile")["state"], "draft")
        self.assertEqual(len(self.writes), 4)

    def test_unsafe_continuation_stops_before_provider_reads(self):
        self.response_lost = True
        self.run_draft()
        for app_id, head, sent in [(1, self.head, 1), (1, None, 0), (None, self.head, 0),
                                   (0, self.head, 0), (1, "", 0), (1, "invalid", 0)]:
            with self.subTest(app_id=app_id, head=head, sent=sent):
                with self.store.transaction() as db:
                    db.execute("UPDATE draft_intents SET app_id=?,head=?,pr_sent=?", (app_id, head, sent))
                job = self.store.snapshot()["jobs"][0]
                self.assertFalse(job["can_continue"])
                with patch.object(linear, "read_current") as read, patch.object(project, "context") as context, \
                        patch.object(publish, "api") as api:
                    with self.assertRaisesRegex(Conflict, "recorded branch"):
                        self.store.act(self.job, "continue_draft", job["approval"])
                    read.assert_not_called()
                    context.assert_not_called()
                    api.assert_not_called()
                self.assertEqual(self.store.snapshot()["jobs"][0], job)

    def test_continuation_requires_original_intent_and_linear_metadata(self):
        self.response_lost = True
        self.run_draft()
        with self.store.transaction() as db:
            db.execute("UPDATE draft_intents SET pr_sent=0,branch='saarang/other'")
        job = self.store.snapshot()["jobs"][0]
        self.assertFalse(job["can_continue"])
        with patch.object(linear, "read_current") as read:
            with self.assertRaisesRegex(Conflict, "branch differs"):
                self.store.act(self.job, "continue_draft", job["approval"])
            self.store.power("off")
            with self.store.transaction() as db:
                db.execute("DELETE FROM linear_inputs")
            job = self.store.snapshot()["jobs"][0]
            with self.assertRaisesRegex(Conflict, "Missing Linear"):
                self.store.act(self.job, "continue_draft", job["approval"])
            read.assert_not_called()
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "publication_pending")

    def test_continuation_rechecks_changed_intent_after_preflight(self):
        self.response_lost = True
        self.run_draft()
        with self.store.transaction() as db:
            db.execute("UPDATE draft_intents SET pr_sent=0")
        job = self.store.snapshot()["jobs"][0]
        self.assertTrue(job["can_continue"])

        def change_head(*args):
            with self.store.transaction() as db:
                db.execute("UPDATE draft_intents SET head=?", ("c"*40,))
            return "main", self.base, self.sources

        with patch.object(project, "context", side_effect=change_head):
            with self.assertRaisesRegex(Conflict, "Draft intent changed"):
                self.store.act(self.job, "continue_draft", job["approval"])
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "publication_pending")
        self.assertEqual(len(self.writes), 4)

    def test_worker_rechecks_continuation_before_provider_reads(self):
        self.response_lost = True
        self.run_draft()
        with self.store.transaction() as db:
            db.execute("UPDATE draft_intents SET pr_sent=0")
        job = self.store.snapshot()["jobs"][0]
        self.store.act(self.job, "continue_draft", job["approval"])
        with self.store.transaction() as db:
            db.execute("UPDATE draft_intents SET pr_sent=1")
        with patch.object(linear, "read_current") as read, patch.object(publish, "api") as api:
            self.store.run_claim(self.store.claim(self.generation, "repository"))
            read.assert_not_called()
            api.assert_not_called()
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "publication_pending")

    def test_missing_head_cannot_erase_a_possible_pr(self):
        self.response_lost = True
        self.run_draft()
        with self.store.transaction() as db:
            db.execute("UPDATE draft_intents SET head=NULL")
        current = self.store.snapshot()["jobs"][0]
        with self.assertRaises(Conflict):
            self.store.act(self.job, "abandon", current["approval"])
        self.assertTrue(self.store.snapshot()["jobs"][0]["draft_sent"])

    def test_reconcile_approval_cannot_turn_into_a_write(self):
        self.response_lost = True
        result = self.run_draft()
        self.store.act(self.job, "reconcile", result["approval"])
        self.pull = None
        with self.store.transaction() as db:
            db.execute("UPDATE draft_intents SET pr_sent=0")
        self.store.run_claim(self.store.claim(self.generation, "repository"))
        self.assertEqual(len(self.writes), 4)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "publication_pending")

    def test_preserve_pending_draft_after_changed_issue(self):
        def before_send(token, url, body=None):
            if body and url.endswith("/pulls"):
                raise publish.PublicationError("Interrupted before send")
            return self.provider(token, url, body)
        with patch.object(publish, "api", before_send):
            result = self.run_draft()
        self.assertTrue(result["draft_sent"])
        self.assertFalse(result["can_continue"])
        self.store.act(self.job, "confirm_missing", result["approval"])
        result = self.store.snapshot()["jobs"][0]
        self.assertTrue(result["can_continue"])
        self.assertTrue(result["draft_sent"])
        with patch.object(linear, "read_current", return_value=None):
            with self.assertRaises(Conflict):
                self.store.act(self.job, "retire_branch", result["approval"])
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "publication_pending")
        self.assertFalse(result["can_retire"])

    def test_retire_branch_only_after_change(self):
        def before_send(token, url, body=None):
            if body and url.endswith("/git/refs"):
                self.provider(token, url, body)
                raise publish.PublicationError("Reference response lost")
            return self.provider(token, url, body)
        with patch.object(publish, "api", before_send):
            result = self.run_draft()
        with self.assertRaises(Conflict):
            self.store.act(self.job, "retire_branch", result["approval"])
        with patch.object(linear, "read_current", return_value=None):
            self.store.act(self.job, "retire_branch", result["approval"])
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "review")
        self.assertEqual(len(self.writes), 3)

    def test_approved_candidate_creates_one_verified_draft(self):
        result = self.run_draft()
        self.assertEqual(result["state"], "draft")
        self.assertEqual(result["pr"], self.pull["html_url"])
        self.assertEqual(len(self.writes), 4)
        with self.assertRaises(Conflict):
            self.store.act(self.job, "publish", result["approval"])

    def test_lost_response_reconciles_without_duplicate_write(self):
        self.response_lost = True
        self.assertEqual(self.run_draft()["state"], "publication_pending")
        self.store = Store(self.path)
        self.assertEqual(self.run_draft("reconcile")["state"], "draft")
        self.assertEqual(len(self.writes), 4)

    def test_ci_verifies_exact_head_and_required_sources_without_writes(self):
        job = self.run_draft()
        self.store.power("off")
        run = {"head_sha": self.head, "id": 41, "name": "build", "app": {"id": 7},
               "status": "completed", "conclusion": "success", "output": {"text": "private output"}}
        checks = {"total_count": 1, "check_runs": [run]}
        status = {"id": 42, "context": "deploy", "state": "success", "description": "private description"}
        statuses = {"sha": self.head, "total_count": 1, "statuses": [status], "state": "success"}
        policy = '{"checks":{"build":7},"statuses":["deploy"]}'

        def provider(token, path, body=None):
            if path.endswith("/access_tokens") and "checks" in body["permissions"]:
                self.assertEqual(body["permissions"], {"checks": "read", "statuses": "read",
                                                        "contents": "read", "pull_requests": "read"})
            if path == f"repos/{self.repository}/commits/{self.head}/check-runs?filter=latest&per_page=100":
                return checks
            if path == f"repos/{self.repository}/commits/{self.head}/status?per_page=100":
                return statuses
            return self.provider(token, path, body)

        def refresh():
            approval = self.store.snapshot()["jobs"][0]["approval"]
            self.store.act(self.job, "refresh_ci", approval)
            return self.store.snapshot()["jobs"][0]["ci"]

        with patch.dict("os.environ", SAARANG_REQUIRED_CI=policy), patch.object(publish, "api", provider):
            with self.assertRaises(Conflict):
                self.store.act(self.job, "refresh_ci", job["approval"])
            self.assertEqual(refresh()["status"], "passed")
            with self.store.transaction() as db:
                row = db.execute("SELECT id,detail FROM events WHERE kind='CI passed' ORDER BY id DESC LIMIT 1").fetchone()
                proof = json.loads(row["detail"])
                proof["head"] = self.base
                db.execute("UPDATE events SET detail=? WHERE id=?", (json.dumps(proof), row["id"]))
            self.assertEqual(self.store.snapshot()["jobs"][0]["ci"]["status"], "unconfirmed")
            self.assertEqual(refresh()["status"], "passed")
            with self.store.transaction() as db:
                row = db.execute("SELECT id,detail FROM events WHERE kind='draft' ORDER BY id DESC LIMIT 1").fetchone()
                damaged = json.loads(row["detail"])
                damaged["ci"]["results"] = []
                db.execute("UPDATE events SET detail=? WHERE id=?", (json.dumps(damaged), row["id"]))
            self.assertEqual(self.store.snapshot()["jobs"][0]["ci"]["status"], "unconfirmed")
            self.assertEqual(refresh()["status"], "passed")
            self.assertNotIn("private", json.dumps(self.store.snapshot()))
            self.assertEqual(Store(self.path).snapshot()["jobs"][0]["ci"]["head"], self.head)
            with patch.dict("os.environ", SAARANG_REQUIRED_CI='{"checks":{"build":9},"statuses":[]}'):
                self.assertNotIn("ci", self.store.snapshot()["jobs"][0])
            status["state"] = "pending"
            statuses["state"] = "pending"
            self.assertEqual(refresh()["status"], "pending")
            status["state"] = "failure"
            statuses["state"] = "failure"
            self.assertEqual(refresh()["status"], "failed")
            statuses.update(total_count=0, statuses=[], state="pending")
            self.assertEqual(refresh()["status"], "missing")
            with patch.dict("os.environ", SAARANG_REQUIRED_CI='{"checks":{"build":7},"statuses":[]}'):
                self.assertEqual(refresh()["status"], "passed")
            checks.update(total_count=0, check_runs=[])
            self.assertEqual(refresh()["status"], "missing")
            checks.update(total_count=1, check_runs=[run])
            run.update(status="in_progress", conclusion=None)
            statuses.update(total_count=1, statuses=[dict(status, state="success")], state="success")
            self.assertEqual(refresh()["status"], "pending")
            run.update(status="completed", conclusion="skipped")
            self.assertEqual(refresh()["status"], "failed")
            run.update(conclusion="success")
            self.assertEqual(refresh()["status"], "passed")
            checks.update(total_count=2, check_runs=[run, dict(run, name="private-name", id=42)])
            self.assertEqual(refresh()["additional"]["passed"], 1)
            self.assertNotIn("private-name", json.dumps(self.store.snapshot()))
            checks["check_runs"][1]["id"] = run["id"]
            with self.assertRaises(publish.PublicationError):
                refresh()
            checks.update(total_count=1, check_runs=[run])
            with patch.dict(statuses, total_count=2, statuses=[statuses["statuses"][0], dict(status, context="other")]):
                with self.assertRaises(publish.PublicationError):
                    refresh()
            for entry, key, value in [(run, "app", {"id": 99}), (run, "head_sha", self.base),
                                      (statuses, "state", "failure"),
                                      (statuses, "sha", self.base), (checks, "total_count", 2),
                                      (checks, "check_runs", [run, run]), (run, "conclusion", None)]:
                with self.subTest(key=key), patch.dict(entry, {key: value}):
                    with self.assertRaises(publish.PublicationError):
                        refresh()
                    self.assertEqual(self.store.snapshot()["jobs"][0]["ci"]["status"], "unconfirmed")
            self.assertEqual(refresh()["status"], "passed")
            with patch.dict("os.environ", SAARANG_PUBLISH="0"):
                with self.assertRaises(Conflict):
                    refresh()
                self.assertEqual(self.store.snapshot()["jobs"][0]["ci"]["status"], "unconfirmed")
            self.assertEqual(refresh()["status"], "passed")
            self.ref["object"]["sha"] = self.base
            with self.assertRaises(publish.PublicationError):
                self.store.act(self.job, "refresh_pr", self.store.snapshot()["jobs"][0]["approval"])
            self.assertEqual(self.store.snapshot()["jobs"][0]["ci"]["status"], "unconfirmed")
            self.assertEqual(len(self.writes), 4)

    def test_legacy_refresh_does_not_invent_an_original_app(self):
        job = self.run_draft()
        with self.store.transaction() as db:
            row = db.execute("SELECT id,detail FROM events WHERE kind='draft' ORDER BY id DESC LIMIT 1").fetchone()
            receipt = json.loads(row["detail"])
            del receipt["app_id"]
            db.execute("UPDATE events SET detail=? WHERE id=?", (json.dumps(receipt), row["id"]))
        self.store.act(self.job, "refresh_pr", job["approval"])
        self.assertFalse(self.store.snapshot()["jobs"][0]["ci_available"])
        with patch.dict("os.environ", SAARANG_REQUIRED_CI='{"checks":{"build":7},"statuses":[]}'):
            with self.assertRaises(publish.PublicationError):
                self.store.act(self.job, "refresh_ci", self.store.snapshot()["jobs"][0]["approval"])
            self.assertNotIn("ci", self.store.snapshot()["jobs"][0])

    def test_ci_rechecks_head_after_observing_checks(self):
        job = self.run_draft()
        change = {"merged": True}
        def provider(token, path, body=None):
            if "/check-runs?" in path:
                return {"total_count": 0, "check_runs": []}
            if "/status?" in path:
                self.pull.update(change)
                return {"sha": self.head, "total_count": 1, "state": "success",
                        "statuses": [{"id": 9, "context": "ci", "state": "success"}]}
            return self.provider(token, path, body)
        with patch.dict("os.environ", SAARANG_REQUIRED_CI='{"checks":{},"statuses":["ci"]}'), \
                patch.object(publish, "api", provider):
            with self.assertRaises(publish.PublicationError):
                self.store.act(self.job, "refresh_ci", job["approval"])
            self.pull.pop("merged")
            change = {"updated_at": "2026-12-02T12:00:00Z"}
            self.store.act(self.job, "refresh_ci", self.store.snapshot()["jobs"][0]["approval"])
            self.assertEqual(self.store.snapshot()["jobs"][0]["ci"]["status"], "passed")
            change = {"head": {**self.pull["head"], "sha": self.base}}
            with self.assertRaises(publish.PublicationError):
                self.store.act(self.job, "refresh_ci", self.store.snapshot()["jobs"][0]["approval"])
            self.assertEqual(self.store.snapshot()["jobs"][0]["ci"]["status"], "unconfirmed")
            self.assertEqual(len(self.writes), 4)

    def test_ci_policy_fails_closed_without_breaking_the_board(self):
        self.run_draft()
        for raw in ('{}', '{"checks":{},"statuses":[]}', '{"checks":{"test":true},"statuses":[]}',
                    '{"checks":{"test":1,"test":2},"statuses":[]}', '{"checks":{},"statuses":["ci","ci"]}'):
            with self.subTest(raw=raw), patch.dict("os.environ", SAARANG_REQUIRED_CI=raw):
                self.assertTrue(self.store.snapshot()["ci_error"])
                with self.assertRaises(publish.PublicationError):
                    self.store.act(self.job, "refresh_ci", self.store.snapshot()["jobs"][0]["approval"])
        self.assertEqual(len(self.writes), 4)

    def test_linear_comment_requires_explicit_approval(self):
        job = self.run_draft()
        summary = job["comment"]["body"]
        self.assertIn(job["pr"], summary)
        self.assertIn(self.base, summary)
        self.assertIn(self.head, summary)
        self.assertIn("Candidate passed 1 of 1 checks", summary)
        self.assertNotIn(self.ticket.description, summary)
        self.assertNotIn(self.plan["test_command"], summary)
        with patch.object(linear, "verification_comment") as comment:
            with self.assertRaises(Conflict):
                self.store.linear_comment(self.job, job["comment"]["approval"])
            with patch.dict("os.environ", SAARANG_LINEAR_COMMENTS="1"):
                with self.assertRaises(Conflict):
                    self.store.linear_comment(self.job, "stale")
                self.store.power("off")
                self.assertNotIn("approval", self.store.snapshot()["jobs"][0]["comment"])
                with self.assertRaises(Conflict):
                    self.store.linear_comment(self.job, job["comment"]["approval"])
            comment.assert_not_called()

    def test_comment_preflight_does_not_reserve_when_writer_is_missing_or_stopped(self):
        job = self.run_draft()
        with patch.dict("os.environ", SAARANG_LINEAR_COMMENTS="1"), \
                patch.object(linear, "run_writer") as send:
            with patch.object(linear, "run_writer", side_effect=linear.PreflightError("Missing writer key")):
                with self.assertRaises(linear.IntakeError):
                    self.store.linear_comment(self.job, job["comment"]["approval"])
            self.assertNotIn("id", self.store.snapshot()["jobs"][0]["comment"])
            job = self.store.snapshot()["jobs"][0]
            with patch.object(linear, "read_current", side_effect=lambda issue: self.store.power("off") or self.ticket):
                with self.assertRaises(Conflict):
                    self.store.linear_comment(self.job, job["comment"]["approval"])
            self.assertEqual(self.store.snapshot()["mode"], "off")
            send.assert_not_called()
            self.assertNotIn("id", self.store.snapshot()["jobs"][0]["comment"])

    def test_comment_binds_displayed_head_and_rechecks_draft(self):
        job = self.run_draft()
        with patch.dict("os.environ", SAARANG_LINEAR_COMMENTS="1"), \
                patch.object(linear, "run_writer") as send:
            with self.store.transaction() as db:
                receipt = self.store.publication_receipt(db, db.execute("SELECT * FROM jobs WHERE id=?", (self.job,)).fetchone())
                db.execute("UPDATE events SET detail=? WHERE job=? AND kind='draft'",
                           (json.dumps({**receipt, "head": "9"*40}), self.job))
            with self.assertRaises(Conflict):
                self.store.linear_comment(self.job, job["comment"]["approval"])
            with self.store.transaction() as db:
                db.execute("UPDATE events SET detail=? WHERE job=? AND kind='draft'", (json.dumps(receipt), self.job))
            self.pull["draft"] = False
            with self.assertRaises(Conflict):
                self.store.linear_comment(self.job, job["comment"]["approval"])
            send.assert_not_called()

    def test_comment_grant_is_fenced_by_off_and_unsent_reservation_released(self):
        job = self.run_draft()
        def before_grant(team, operation, fields, authorize):
            self.store.power("off")
            authorize()
            self.fail("Comment authorization survived Off")
        with patch.dict("os.environ", SAARANG_LINEAR_COMMENTS="1"), \
                patch.object(linear, "run_writer", side_effect=before_grant):
            with self.assertRaises(Conflict):
                self.store.linear_comment(self.job, job["comment"]["approval"])
        self.assertNotIn("id", self.store.snapshot()["jobs"][0]["comment"])
        self.store.power("on")
        job = self.store.snapshot()["jobs"][0]
        def unsent(team, operation, fields, authorize):
            authorize()
            raise linear.PreflightError("Writer terminated before receiving the grant")
        with patch.dict("os.environ", SAARANG_LINEAR_COMMENTS="1"), \
                patch.object(linear, "run_writer", side_effect=unsent):
            with self.assertRaises(linear.PreflightError):
                self.store.linear_comment(self.job, job["comment"]["approval"])
        self.assertNotIn("id", self.store.snapshot()["jobs"][0]["comment"])

    def test_lost_linear_comment_response_recovers_by_id_without_another_write(self):
        job = self.run_draft()
        sent = []

        issue = {"id": self.ticket.id, "team": {"id": self.ticket.team}}

        def write(team, operation, fields, authorize):
            self.assertEqual(operation, "--comment")
            self.assertEqual(fields["issueId"], self.ticket.id)
            authorize()
            sent.append({"id": fields["id"], "body": fields["body"], "issue": issue})
            raise linear.IntakeError("Lost response")

        def lookup(team, issue_id, identifier):
            self.assertEqual((issue_id, identifier), (self.ticket.id, sent[0]["id"]))
            return {"data": {"issue": {**issue, "comments": {"nodes": sent, "pageInfo": {"hasNextPage": False}}}}}

        with patch.dict("os.environ", SAARANG_LINEAR_COMMENTS="1"), \
                patch.object(linear, "run_writer", side_effect=write), \
                patch.object(linear, "comment_lookup", side_effect=lookup):
            with self.assertRaises(linear.IntakeError):
                self.store.linear_comment(self.job, job["comment"]["approval"])
            self.store.power("off")
            self.store = Store(self.path)
            job = self.store.snapshot()["jobs"][0]
            self.assertEqual(job["comment"]["id"], sent[0]["id"])
            self.assertFalse(job["comment"]["confirmed"])
            revised = replace(self.ticket, updated_at="2026-12-02T12:00:00Z")
            with self.assertRaisesRegex(Conflict, "pending Linear comment"):
                self.store.import_linear(revised, self.repository)
            with self.assertRaises(Conflict):
                self.store.linear_comment(self.job, job["approval"])
            self.store.linear_comment(self.job, job["approval"], reconcile=True)
            self.assertTrue(self.store.snapshot()["jobs"][0]["comment"]["confirmed"])
            self.store.linear_comment(self.job, job["approval"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(self.writes), 4)

    def test_absent_comment_requires_reapproval_and_reuses_id(self):
        job = self.run_draft()
        sent = []
        issue = {"id": self.ticket.id, "team": {"id": self.ticket.team}}
        def write(team, operation, fields, authorize):
            authorize()
            sent.append(fields["id"])
            if len(sent) == 1:
                raise linear.IntakeError("Lost response")
            return {"data": {"commentCreate": {"success": True, "comment": {
                "id": fields["id"], "body": fields["body"], "issue": issue}}}}
        lookup = {"data": {"issue": {**issue, "comments": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}
        with patch.dict("os.environ", SAARANG_LINEAR_COMMENTS="1"), \
                patch.object(linear, "run_writer", side_effect=write), \
                patch.object(linear, "comment_lookup", return_value=lookup):
            with self.assertRaises(linear.IntakeError):
                self.store.linear_comment(self.job, job["comment"]["approval"])
            self.store.power("off")
            self.store = Store(self.path)
            pending = self.store.snapshot()["jobs"][0]
            with self.assertRaises(linear.IntakeError):
                self.store.linear_comment(self.job, pending["approval"], reconcile=True)
            self.store.linear_comment(self.job, pending["approval"], reconcile=True, acknowledge=True)
            self.assertEqual(self.store.snapshot()["jobs"][0]["comment"]["status"], "absent")
            self.assertEqual(len(sent), 1)
            with self.assertRaises(Conflict):
                self.store.linear_comment(self.job, self.store.snapshot()["jobs"][0]["approval"],
                                          reconcile=True, acknowledge=True)
            self.store.power("on")
            with self.assertRaises(Conflict):
                self.store.linear_comment(self.job, job["comment"]["approval"])
            retry = self.store.snapshot()["jobs"][0]["comment"]
            self.store.linear_comment(self.job, retry["approval"])
        self.assertEqual(sent, [retry["id"], retry["id"]])
        self.assertTrue(self.store.snapshot()["jobs"][0]["comment"]["confirmed"])

    def test_comment_rejects_mismatched_provider_receipt(self):
        job = self.run_draft()
        def response(team, operation, fields, authorize):
            authorize()
            return {"data": {"commentCreate": {"success": True, "comment": {
                "id": fields["id"], "body": fields["body"], "issue": {"id": "other", "team": {"id": self.ticket.team}}
            }}}}
        with patch.dict("os.environ", SAARANG_LINEAR_COMMENTS="1"), \
                patch.object(linear, "run_writer", side_effect=response):
            with self.assertRaises(linear.IntakeError):
                self.store.linear_comment(self.job, job["comment"]["approval"])
        self.assertFalse(self.store.snapshot()["jobs"][0]["comment"]["confirmed"])

    def test_stale_absence_lookup_cannot_release_a_new_attempt(self):
        job = self.run_draft()
        def lose_response(team, operation, fields, authorize):
            authorize()
            raise linear.IntakeError("Lost response")
        issue = {"id": self.ticket.id, "team": {"id": self.ticket.team}}
        empty = {"data": {"issue": {**issue, "comments": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}
        with patch.dict("os.environ", SAARANG_LINEAR_COMMENTS="1"), \
                patch.object(linear, "run_writer", side_effect=lose_response):
            with self.assertRaises(linear.IntakeError):
                self.store.linear_comment(self.job, job["comment"]["approval"])
            pending = self.store.snapshot()["jobs"][0]
            def delayed_lookup(*args):
                with patch.object(linear, "comment_lookup", return_value=empty):
                    self.store.linear_comment(self.job, pending["approval"], reconcile=True, acknowledge=True)
                    retry = self.store.snapshot()["jobs"][0]["comment"]["approval"]
                    with self.assertRaises(linear.IntakeError):
                        self.store.linear_comment(self.job, retry)
                return empty
            with patch.object(linear, "comment_lookup", side_effect=delayed_lookup), self.assertRaises(Conflict):
                self.store.linear_comment(self.job, pending["approval"], reconcile=True, acknowledge=True)
            self.assertEqual(self.store.snapshot()["jobs"][0]["comment"]["status"], "pending")

    def test_corrupt_publication_event_cannot_hide_other_jobs(self):
        self.run_draft()
        other = self.store.file("Unrelated task")
        with self.store.transaction() as db:
            db.execute("UPDATE events SET detail='{' WHERE job=? AND kind='draft'", (self.job,))
        snapshot = self.store.snapshot()
        self.assertEqual(snapshot["jobs"][0]["id"], other)
        self.assertIn("Unreadable", snapshot["jobs"][1]["publication_error"])
        with self.assertRaises(Conflict):
            self.store.refresh_pr(self.job, snapshot["jobs"][1]["approval"])

    def test_unreadable_pending_receipt_keeps_other_jobs_visible(self):
        self.response_lost = True
        self.assertEqual(self.run_draft()["state"], "publication_pending")
        other = self.store.file("Unrelated task")
        for invalid in ("[]", '{"error":NaN}', "{"):
            with self.store.transaction() as db:
                db.execute("UPDATE events SET detail=? WHERE job=? AND kind='publication_pending'", (invalid, self.job))
            snapshot = self.store.snapshot()
            self.assertEqual(snapshot["jobs"][0]["id"], other)
            self.assertIn("Unreadable", snapshot["jobs"][1]["publication_error"])
            json.dumps(snapshot, allow_nan=False)

    def test_confirm_missing_is_read_only_and_requires_renewed_approval(self):
        for boundary in ("branch", "draft"):
            with self.subTest(boundary=boundary):
                self.setUp()
                path = "/git/refs" if boundary == "branch" else "/pulls"
                def before_send(token, url, body=None):
                    if body and url.endswith(path):
                        raise publish.PublicationError("Interrupted before send")
                    return self.provider(token, url, body)
                with patch.object(publish, "api", before_send):
                    self.assertEqual(self.run_draft()["state"], "publication_pending")
                self.store = Store(self.path)
                writes = list(self.writes)
                job = self.store.snapshot()["jobs"][0]
                self.store.act(self.job, "confirm_missing", job["approval"])
                self.assertEqual(self.writes, writes)
                self.assertIsNone(self.store.claim(self.generation, "repository"))
                if boundary == "branch":
                    self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "review")
                    self.assertEqual(self.run_draft()["state"], "draft")
                else:
                    self.assertEqual(self.run_draft("continue_draft")["state"], "draft")
                self.assertEqual(self.writes.count("repos/owner/project/pulls"), 1)

    def test_incomplete_lookup_is_not_evidence_of_absence(self):
        ref = {"ref": "refs/heads/saarang/branch", "object": {"type": "commit", "sha": self.head}}
        for responses in (({}, []), ([], {}), ([{"id": 1}], []), ([None], [ref]),
                          ([], [ref, ref]), ([], [{**ref, "object": {"sha": None}}]),
                          ([], [{**ref, "object": {"type": "tag", "sha": self.head}}]),
                          ([], [{"ref": "refs/heads/saarang/branch-malformed"}])):
            items = iter(responses)
            with self.assertRaises(publish.PublicationError):
                publish.lookup(lambda path: next(items), self.repository, "saarang/branch")

    def test_recovery_rejects_changed_branch(self):
        self.response_lost = True
        result = self.run_draft()
        with self.store.transaction() as db:
            db.execute("UPDATE draft_intents SET branch='saarang/other'")
        with patch.object(publish, "confirm_absence") as check:
            with self.assertRaisesRegex(Conflict, "branch"):
                self.store.act(self.job, "confirm_missing", result["approval"])
            check.assert_not_called()

    def test_reconcile_closed_or_converted_pr_without_republishing(self):
        for status in ("closed", "merged", "open"):
            with self.subTest(status=status):
                self.setUp()
                self.response_lost = True
                self.assertEqual(self.run_draft()["state"], "publication_pending")
                self.pull["draft"] = False
                if status != "open":
                    self.ref = None
                    self.pull.update(state="closed", closed_at="2026-12-01T12:10:00Z",
                                     merged_at="2026-12-01T12:10:00Z" if status == "merged" else None)
                result = self.run_draft("reconcile")
                self.assertEqual(result["state"], "draft")
                self.assertEqual(result["pr_status"], status)
                self.assertEqual(len(self.writes), 4)
                newer = replace(self.ticket, description="New requirements", updated_at="2026-12-02T12:00:00Z")
                if status == "closed":
                    self.assertEqual(self.store.import_linear(newer, self.repository), self.job)
                    job = self.store.snapshot()["jobs"][0]
                    self.assertEqual((job["revision"], job["state"], job["pr"]), (2, "queued", None))
                    self.assertTrue(any(event["kind"] == "closed PR archived" for event in self.store.snapshot()["events"]))
                else:
                    with self.assertRaises(Conflict):
                        self.store.import_linear(newer, self.repository)

    def test_refresh_pr_before_followup_rechecks_remote_closure(self):
        result = self.run_draft()
        self.pull.update(state="closed", closed_at="2026-12-01T12:10:00Z", merged_at=None)
        self.store.act(self.job, "refresh_pr", result["approval"])
        self.assertEqual(self.store.snapshot()["jobs"][0]["pr_status"], "closed")
        self.pull.update(state="open", closed_at=None)
        updated = replace(self.ticket, updated_at="2026-12-02T12:00:00Z", description="New request")
        with self.assertRaises(Conflict):
            self.store.import_linear(updated, self.repository)
        self.assertEqual(self.store.snapshot()["jobs"][0]["pr_status"], "draft")
        self.assertEqual(len(self.writes), 4)
        self.pull.update(state="closed", closed_at="2026-12-01T12:10:00Z", merged_at=None)
        current = self.store.snapshot()["jobs"][0]
        self.store.act(self.job, "refresh_pr", current["approval"])
        self.assertEqual(self.store.import_linear(updated, self.repository), self.job)
        self.assertEqual(self.store.snapshot()["jobs"][0]["revision"], 2)

    def test_refresh_rejects_invalid_closed_metadata(self):
        result = self.run_draft()
        for value in (False, 0, "", "invalid"):
            self.pull.update(state="closed", closed_at="2026-12-01T12:10:00Z", merged_at=value)
            with self.assertRaises(publish.PublicationError):
                self.store.act(self.job, "refresh_pr", result["approval"])
        self.assertEqual(self.store.snapshot()["jobs"][0]["pr_status"], "draft")

    def test_merged_receipt_cannot_regress_to_closed(self):
        result = self.run_draft()
        merged_at = "2026-12-01T12:10:00Z"
        for state, merged, timestamp in [("open", True, merged_at), ("closed", True, None)]:
            self.pull.update(state=state, merged=merged, merged_at=timestamp)
            with self.assertRaises(publish.PublicationError):
                self.store.act(self.job, "refresh_pr", result["approval"])
        self.pull.update(state="closed", closed_at=merged_at, merged=True, merged_at=merged_at)
        with self.assertRaises(publish.PublicationError):
            self.store.act(self.job, "refresh_pr", result["approval"])
        self.pull.update(draft=False, title="Edited title", body="Edited description")
        self.store.act(self.job, "refresh_pr", result["approval"])
        current = self.store.snapshot()["jobs"][0]
        self.pull.update(merged=False, merged_at=None)
        with self.assertRaises(Conflict):
            self.store.act(self.job, "refresh_pr", current["approval"])
        self.assertEqual(self.store.snapshot()["jobs"][0]["pr_status"], "merged")

    def test_pending_publication_requires_original_bot(self):
        self.response_lost = True
        self.assertEqual(self.run_draft()["state"], "publication_pending")
        with patch.dict("os.environ", SAARANG_GITHUB_BOT="different[bot]"):
            self.assertEqual(self.run_draft("reconcile")["state"], "publication_pending")
        self.assertEqual(len(self.writes), 4)
        self.assertEqual(self.run_draft("reconcile")["state"], "draft")

    def test_replacement_app_cannot_continue_an_approved_draft(self):
        current = self.store.snapshot()["jobs"][0]
        self.store.act(self.job, "publish", current["approval"])
        with patch.object(publish, "api", return_value={"id": 42, "slug": "saarang"}) as api:
            self.store.run_claim(self.store.claim(self.generation, "repository"))
            api.assert_called_once_with("test-jwt", "app", None)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "publication_pending")

    def test_reconcile_moved_base_records_warning_without_writes(self):
        self.response_lost = True
        self.assertEqual(self.run_draft()["state"], "publication_pending")
        self.pull["base"]["sha"] = "9"*40
        result = self.run_draft("reconcile")
        self.assertEqual(result["state"], "draft")
        self.assertTrue(result["base_changed"])
        self.assertEqual(len(self.writes), 4)

    def test_reject_mismatched_draft_number(self):
        self.response_lost = True
        self.run_draft()
        self.pull["number"] = 2
        self.assertEqual(self.run_draft("reconcile")["state"], "publication_pending")
        self.assertEqual(len(self.writes), 4)

    def test_issue_change_after_branch_creation_prevents_pr(self):
        with patch.object(linear, "read_current", side_effect=[self.ticket]*4 + [None]):
            result = self.run_draft()
        self.assertEqual(result["state"], "publication_pending")
        self.assertTrue(result["branch_sent"])
        self.assertFalse(result["draft_sent"])
        self.assertIsNone(self.pull)

    def test_final_issue_check_cannot_hide_a_moved_head(self):
        def refresh(*args):
            if self.ref:
                self.ref["object"]["sha"] = "9"*40
            return self.ticket
        with patch.object(linear, "read_current", side_effect=refresh):
            result = self.run_draft()
        self.assertEqual(result["state"], "publication_pending")
        self.assertTrue(result["branch_sent"])
        self.assertFalse(result["draft_sent"])
        self.assertIsNone(self.pull)

    def test_unreadable_settings_do_not_retire_a_branch(self):
        def interrupt(token, path, body=None):
            result = self.provider(token, path, body)
            if body and path.endswith("/git/refs"):
                raise publish.PublicationError("Lost response")
            return result
        with patch.object(publish, "api", interrupt):
            result = self.run_draft()
        with patch.object(project, "cases", side_effect=project.PlanningError("Unreadable cases")):
            with self.assertRaises(project.PlanningError):
                self.store.act(self.job, "retire_branch", result["approval"])
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "publication_pending")

    def test_case_change_after_approval_prevents_all_writes(self):
        approval = self.store.snapshot()["jobs"][0]["approval"]
        self.store.act(self.job, "publish", approval)
        with patch.object(project, "cases", return_value={"labels": {"input": "changed", "expected": "QA"}}):
            self.store.run_claim(self.store.claim(self.generation, "repository"))
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "publication_pending")
        self.assertFalse(self.writes)

    def test_cannot_confirm_absence_when_draft_exists(self):
        self.response_lost = True
        result = self.run_draft()
        with self.assertRaises(publish.PublicationError):
            self.store.act(self.job, "confirm_missing", result["approval"])
        self.assertEqual(self.run_draft("reconcile")["state"], "draft")

    def test_reconciliation_cannot_adopt_another_actors_pr(self):
        self.response_lost = True
        self.assertEqual(self.run_draft()["state"], "publication_pending")
        self.pull["user"]["login"] = "other[bot]"
        self.assertEqual(self.run_draft("reconcile")["state"], "publication_pending")
        self.assertEqual(len(self.writes), 4)

    def test_transport_has_absolute_deadline_and_keeps_token_out_of_arguments(self):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("http", 6)) as run:
            with self.assertRaises(publish.PublicationError):
                github_api("test-key", "repos/owner/project/pulls", {"draft": True})
            self.assertEqual(run.call_args.kwargs["timeout"], 6)
            self.assertEqual(run.call_args.kwargs["pass_fds"], (int(run.call_args.args[0][-1]),))
            self.assertNotIn("test-key", str(run.call_args.args))

    def test_base_moves_during_commit_prevents_branch_creation(self):
        def moving_base(token, path, body=None):
            if path.endswith("/commits/main") and self.writes:
                return {"sha": "9"*40}
            return self.provider(token, path, body)
        with patch.object(publish, "api", moving_base):
            result = self.run_draft()
        self.assertEqual(result["state"], "publication_pending")
        self.assertFalse(result["branch_sent"])
        self.assertIsNone(self.ref)

    def test_partial_or_paginated_provider_response_rejected(self):
        from saarang import github_http
        with patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            for status, headers in ((206, {}), (200, {"Link": "next"}), (200, {"Content-Range": "0-0/2"})):
                response.status, response.headers = status, headers
                with self.assertRaises(ValueError):
                    github_http.exchange("test-key", "repos/owner/project/pulls", None)
            response.read.assert_not_called()

    def test_duplicate_provider_fields_are_rejected(self):
        data = subprocess.CompletedProcess([], 0, b'{"id":1,"id":2}')
        with patch("subprocess.run", return_value=data):
            with self.assertRaises(publish.PublicationError):
                github_api("test-key", "app")

    def test_wrong_tree_blocks_branch_creation(self):
        def wrong_tree(token, path, body=None):
            result = self.provider(token, path, body)
            if path.endswith("d"*40 + "?recursive=1"):
                result["tree"][0]["sha"] = "0"*40
            return result
        with patch.object(publish, "api", wrong_tree):
            result = self.run_draft()
        self.assertEqual(result["state"], "publication_pending")
        self.assertIsNone(self.ref)
        self.assertIsNone(self.pull)

    def test_approval_rejects_tampered_candidate(self):
        self.evidence["changes"]["labels.py"] = "changed"
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET evidence=?", (json.dumps(self.evidence),))
        with self.assertRaises(publish.PublicationError):
            self.run_draft()
        self.assertFalse(self.writes)

    def test_off_prevents_publication(self):
        self.store.power("off")
        with self.assertRaises(Conflict):
            self.run_draft()
        self.assertFalse(self.writes)

    def test_off_cancels_queued_approval_before_worker_claim(self):
        approval = self.store.snapshot()["jobs"][0]["approval"]
        self.store.act(self.job, "publish", approval)
        self.store.power("off")
        reopened = Store(self.path)
        self.assertIsNone(reopened.claim(reopened.power("on"), "repository"))
        self.assertEqual(reopened.snapshot()["jobs"][0]["state"], "publication_pending")
        self.assertFalse(self.writes)

    def test_interrupted_publication_can_resume_without_breaking_snapshots(self):
        approval = self.store.snapshot()["jobs"][0]["approval"]
        self.store.act(self.job, "publish", approval)
        self.assertTrue(self.store.claim(self.generation, "repository"))
        self.store.power("off")
        reopened = Store(self.path)
        job = reopened.snapshot()["jobs"][0]
        reopened.act(self.job, "resume", job["approval"])
        self.assertEqual(reopened.snapshot()["jobs"][0]["state"], "publication_pending")
        self.assertFalse(self.writes)

    def test_off_on_invalidates_previous_approval(self):
        approval = self.store.snapshot()["jobs"][0]["approval"]
        self.store.power("off")
        self.store.power("on")
        with self.assertRaises(Conflict):
            self.store.act(self.job, "publish", approval)
        self.assertFalse(self.writes)

    def test_off_during_approval_fences_late_confirmation(self):
        def stop(*args):
            self.store.power("off")
            return self.ticket
        with patch.object(linear, "read_current", stop):
            with self.assertRaises(Conflict):
                self.run_draft()
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "review")
        self.assertFalse(self.writes)

    def test_stale_head_prevents_publication(self):
        with patch("saarang.project.context", return_value=("main", "9"*40, self.sources)):
            with self.assertRaises(Conflict):
                self.run_draft()
        self.assertFalse(self.writes)
