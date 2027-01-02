"""Tests for Saarang v0.3 Software Factory capabilities (Refinery, Digital Twins, Playbooks, Webhooks, Repo UX)."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from urllib import error as urlerror
from urllib import request as urlrequest

from saarang import digital_twin, playbooks, refinery, server


class RefineryAndDigitalTwinTests(unittest.TestCase):
    def test_refinery_detects_clean_disjoint_merge_vs_overlapping_hunks(self):
        diff_a = "--- a/app.py\n+++ b/app.py\n@@ -1,3 +1,3 @@\n-a=1\n+a=2\n"
        diff_b_clean = "--- a/app.py\n+++ b/app.py\n@@ -40,3 +40,3 @@\n-z=1\n+z=2\n"
        diff_b_conflict = "--- a/app.py\n+++ b/app.py\n@@ -2,3 +2,3 @@\n-a=1\n+a=3\n"

        jobs_clean = [
            {"id": 1, "repository": "acme/api", "state": "complete", "plan": {"files": ["app.py"]}, "evidence": {"diff": diff_a}},
            {"id": 2, "repository": "acme/api", "state": "review", "plan": {"files": ["app.py"]}, "evidence": {"diff": diff_b_clean}},
        ]
        res_clean = refinery.run_refinery(jobs_clean[1], jobs_clean)
        self.assertEqual(res_clean["status"], "clean_merge")
        self.assertTrue(res_clean["clean_merge"])
        self.assertEqual(res_clean["combined_branch"], "saarang/refinery-run-2")

        jobs_conflict = [
            {"id": 1, "repository": "acme/api", "state": "complete", "plan": {"files": ["app.py"]}, "evidence": {"diff": diff_a}},
            {"id": 2, "repository": "acme/api", "state": "review", "plan": {"files": ["app.py"]}, "evidence": {"diff": diff_b_conflict}},
        ]
        res_conflict = refinery.run_refinery(jobs_conflict[1], jobs_conflict)
        self.assertEqual(res_conflict["status"], "needs_human_rebase")
        self.assertFalse(res_conflict["clean_merge"])
        self.assertIn("git rebase origin/main", res_conflict["pr_comment_markdown"])

    def test_digital_twin_renders_internet_isolated_compose(self):
        validated = digital_twin.validate_twins(["postgres", "redis", "mock_http"], run_id="r42")
        self.assertTrue(validated["valid"])
        self.assertEqual(validated["service_count"], 3)
        self.assertIn("internal: true", validated["compose_yaml"])
        self.assertIn("postgres:16-alpine", validated["compose_yaml"])
        self.assertIn("redis:7-alpine", validated["compose_yaml"])


class PlaybookLearningTests(unittest.TestCase):
    def test_playbook_distillation_deduplication_and_lineage_selection(self):
        r1 = playbooks.distill_rule("diff_comment", "Clamp limit <= 200", repository="acme/api", file_hint="api.py")
        r2 = playbooks.distill_rule("pr_review_comment", "Clamp limit <= 200", repository="acme/api", file_hint="api.py")
        items, _ = playbooks.upsert_playbook_rule([], r1)
        items, saved = playbooks.upsert_playbook_rule(items, r2)
        self.assertEqual(len(items), 1)
        self.assertEqual(saved["hits"], 2)

        org_rule = playbooks.distill_rule("manual", "Never commit credentials", repository="acme", scope="org")
        items, _ = playbooks.upsert_playbook_rule(items, org_rule)
        matched = playbooks.select_relevant_rules(items, repository="acme/api", files=["src/api.py"])
        self.assertEqual(len(matched), 2)


class V03ServerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.srv = server.create_server(Path(self.tmp.name) / "v03.sqlite")
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.base = self.srv.origin
        self.headers = {
            "Authorization": f"Bearer {self.srv.token}",
            "Content-Type": "application/json",
            "Origin": self.srv.origin,
        }

    def tearDown(self):
        self.srv.shutdown()
        self.srv.runner.close()
        self.srv.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None, extra_headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {**self.headers, **(extra_headers or {})}
        req = urlrequest.Request(f"{self.base}{path}", data=data, headers=hdrs, method=method)
        with urlrequest.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_scoped_assignments_are_inherited_pinned_and_revision_checked(self):
        for repo in ("acme/web", "acme/api"):
            self._req("POST", "/workspaces", {
                "repository": repo, "org": "acme", "division": "engineering", "project": "store",
            })
        _, config = self._req("GET", "/configurables")
        scopes = {entry["name"]: entry["id"] for entry in config["scopes"]}
        change = {"scope": scopes["engineering"], "agent": "planner", "name": "ui_testing",
                  "action": "assign", "revision": config["revision"]}
        _, saved = self._req("POST", "/configurables", change)
        with self.assertRaises(urlerror.HTTPError) as stale:
            self._req("POST", "/configurables", {**change, "action": "deny"})
        self.assertEqual(stale.exception.code, 409)
        stale.exception.close()
        _, first = self._req("POST", "/file", {"repository": "acme/web", "task": "Update labels"})
        self.assertIn("ui_testing", first["jobs"][0]["assigned_skills"])
        self._req("POST", "/configurables", {
            **change, "scope": scopes["acme/web"], "action": "deny", "revision": saved["revision"],
        })
        _, second = self._req("POST", "/file", {"repository": "acme/web", "task": "Update formatting"})
        self.assertNotIn("assigned_skills", second["jobs"][0])
        self.assertIn("ui_testing", second["jobs"][1]["assigned_skills"])
        workspaces = {ws["repository"]: ws for ws in second["workspaces"]}
        self.assertEqual(workspaces["acme/api"]["skills"], ["ui_testing"])
        self.assertEqual(workspaces["acme/web"]["skills"], [])

    def test_indexed_target_routes_to_repository_planning(self):
        from unittest.mock import patch

        runner = self.srv.runner
        index = {"repository": "owner/repo", "default_branch": "trunk", "commit": "a" * 40,
                 "indexed_at": 100, "nodes": 1, "edges": 0}
        runner.store.save_repository_graph(index, {"nodes": [{"label": "internal project symbol"}], "edges": []})
        _, snap = self._req("GET", "/snapshot")
        self.assertEqual(snap["workspaces"][0]["repository"], "owner/repo")
        self.assertEqual(snap["workspaces"][0]["graphify"]["commit"], "a" * 40)
        self.assertNotIn("internal project symbol", json.dumps(snap))
        for field in ({"ticket": "X-1"}, {"revision": 2}):
            with self.assertRaises(urlerror.HTTPError) as denied:
                self._req("POST", "/file", {"repository": "owner/repo", "task": "Change label", **field})
            self.assertEqual(denied.exception.code, 409)
            denied.exception.close()
        self.assertEqual(runner.store.snapshot()["jobs"], [])
        with patch.dict(os.environ, {"SAARANG_REPOSITORY": ""}):
            _, snap = self._req("POST", "/file", {"repository": "owner/repo", "branch": "trunk",
                                                   "task": "Adjust label\nKeep whitespace", "tier": "T2"})
            job = snap["jobs"][0]
            self.assertTrue(job["story"])
            self.assertEqual(job["task"], "Adjust label\n\nKeep whitespace")
            self.assertEqual((job["executor"], job["branch"], job["tier"]), ("repository", "trunk", "T2"))
            generation = runner.store.power("on")
            claim = runner.store.claim(generation, "repository")
            self.assertTrue(runner.store.run_claim(claim))
            blocked = runner.store.snapshot()["jobs"][0]
            self.assertEqual(blocked["state"], "blocked")
            self.assertIn("owner/repo", blocked["plan"]["question"])
            runner.store.power("off")

    def test_failed_draft_is_visible_in_preview_but_cannot_be_posted(self):
        from unittest.mock import patch

        _, snapshot = self._req("POST", "/file", {"task": "Check behavior", "tier": "T2"})
        job_id = snapshot["jobs"][0]["id"]
        with self.srv.runner.store.transaction() as db:
            db.execute("UPDATE jobs SET state='draft', pr=?, plan=?, evidence=? WHERE id=?", (
                "demo-pr/1", json.dumps({"checks": ["smoke"]}),
                json.dumps({"passed": False, "after": {"checks": {"smoke": False}}}), job_id,
            ))
        _, preview = self._req("POST", "/pr/signoff-comment", {"id": job_id, "post": False})
        self.assertIn("Tier `T2`", preview["markdown"])
        self.assertIn("`0/1` passed", preview["markdown"])
        self.assertIn("`failed`", preview["markdown"])
        _, analytics = self._req("GET", "/analytics")
        self.assertEqual(analytics["verified_runs"], 0)
        with patch("saarang.server.subprocess.run") as send, self.assertRaises(urlerror.HTTPError) as denied:
            self._req("POST", "/pr/signoff-comment", {"id": job_id, "post": True})
        self.assertEqual(denied.exception.code, 409)
        denied.exception.close()
        send.assert_not_called()

    def test_repo_aware_story_directions_refinery_playbooks_twins_and_webhooks(self):
        # 1. File run with explicit repository, branch, tier, and initial directions
        st, snap = self._req("POST", "/file", {
            "task": "Harden JWT auth verification",
            "repository": "acme/auth-service",
            "branch": "main",
            "tier": "T2",
            "directions": "Keep zero external crypto dependencies",
        })
        self.assertEqual(st, 200)
        job = snap["jobs"][0]
        self.assertEqual(job["repository"], "acme/auth-service")
        self.assertEqual(job["tier"], "T2")

        # 2. Inline diff comment auto-distills a Playbook rule
        st, snap2 = self._req("POST", "/diff/comment", {
            "id": job["id"], "file": "auth.py", "line": 15, "body": "Reject tokens without exp claim",
        })
        self.assertEqual(st, 200)
        self.assertEqual(len(snap2["playbooks"]), 1)
        rule_id = snap2["playbooks"][0]["id"]

        st, toggled = self._req("POST", "/playbooks", {"action": "toggle", "id": rule_id, "enabled": False})
        self.assertEqual(st, 200)
        self.assertFalse(toggled["playbooks"][0]["enabled"])

        # 3. Digital Twin validation endpoint
        st, twins = self._req("POST", "/twins/validate", {"services": ["postgres", "mock_http"], "run_id": "test"})
        self.assertEqual(st, 200)
        self.assertEqual(twins["service_count"], 2)
        self.assertIn("internal: true", twins["compose_yaml"])

        # 4. Refinery endpoint
        st, ref = self._req("POST", "/refinery/run", {"id": job["id"]})
        self.assertEqual(st, 200)
        self.assertEqual(ref["status"], "no_conflicts")

        # 5. GitHub Webhook with HMAC-SHA256 verification (issues + PR review comment -> Playbook)
        os.environ["SAARANG_GITHUB_WEBHOOK_SECRET"] = "test-webhook-secret"
        try:
            issue_payload = {
                "action": "labeled",
                "repository": {"full_name": "acme/auth-service"},
                "issue": {"number": 88, "title": "Fix token leeway", "body": "Allow 30s clock skew",
                          "labels": [{"name": "saarang:run"}]},
            }
            raw_issue = json.dumps(issue_payload).encode("utf-8")
            good_sig = "sha256=" + hmac.new(b"test-webhook-secret", raw_issue, hashlib.sha256).hexdigest()

            # Invalid signature must be rejected with 403
            bad_req = urlrequest.Request(
                f"{self.base}/webhooks/github",
                data=raw_issue,
                headers={"Content-Type": "application/json", "X-GitHub-Event": "issues", "X-Hub-Signature-256": "sha256=bad"},
                method="POST",
            )
            with self.assertRaises(urlerror.HTTPError) as ctx:
                urlrequest.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            # Valid signature creates run automatically
            good_req = urlrequest.Request(
                f"{self.base}/webhooks/github",
                data=raw_issue,
                headers={"Content-Type": "application/json", "X-GitHub-Event": "issues", "X-Hub-Signature-256": good_sig},
                method="POST",
            )
            with urlrequest.urlopen(good_req, timeout=5) as resp:
                hook_res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(hook_res["accepted"])
            self.assertEqual(hook_res["action"], "created_run")

            # PR review comment webhook auto-learns a Playbook rule
            pr_payload = {
                "action": "created",
                "repository": {"full_name": "acme/auth-service"},
                "comment": {"body": "Always log request_id on 401", "path": "auth.py", "user": {"login": "alice"}},
            }
            raw_pr = json.dumps(pr_payload).encode("utf-8")
            pr_sig = "sha256=" + hmac.new(b"test-webhook-secret", raw_pr, hashlib.sha256).hexdigest()
            pr_req = urlrequest.Request(
                f"{self.base}/webhooks/github",
                data=raw_pr,
                headers={"Content-Type": "application/json", "X-GitHub-Event": "pull_request_review_comment", "X-Hub-Signature-256": pr_sig},
                method="POST",
            )
            with urlrequest.urlopen(pr_req, timeout=5) as resp:
                pr_res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(pr_res["accepted"])
            self.assertEqual(pr_res["action"], "playbook_learned")
        finally:
            os.environ.pop("SAARANG_GITHUB_WEBHOOK_SECRET", None)


if __name__ == "__main__":
    unittest.main()
