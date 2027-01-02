"""Comprehensive tests for Saarang v0.2 ADLC capabilities."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib import error as urlerror
from urllib import request as urlrequest

from saarang import (
    __version__,
    adlc_policy,
    parallel,
    providers,
    server,
    skill_packs,
    workspaces,
)
from saarang.mcp_server import SaarangMCPServer


class AdlcPolicyAndRoutingTests(unittest.TestCase):
    def test_version_is_0_2_0(self):
        self.assertEqual(__version__, "0.3.0")

    def test_load_policy_clamps_parallel_runs_to_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "saarang.json").write_text(json.dumps({"max_parallel_runs": 12}), encoding="utf-8")
            pol = adlc_policy.load_policy(tmp)
            self.assertEqual(pol["max_parallel_runs"], 3)

    def test_risk_tier_classification_and_skills(self):
        t0 = adlc_policy.classify_story("Fix typo in README docstring", files=["README.md"])
        self.assertEqual(t0["tier"], "T0")
        self.assertEqual(t0["model_size"], "small")
        self.assertEqual(t0["stages"]["Plan Review"], "bypass")
        self.assertEqual(t0["stages"]["Tester"], "run")

        t1 = adlc_policy.classify_story("Add pagination filter to API endpoint", files=["saarang/server.py"])
        self.assertEqual(t1["tier"], "T1")
        self.assertIn("api_contract", t1["skills"])

        t2 = adlc_policy.classify_story("Rotate JWT signing secret", files=["saarang/auth.py"])
        self.assertEqual(t2["tier"], "T2")
        self.assertTrue(t2["require_four_eyes"])
        self.assertIn("cve_security", t2["skills"])

        t3 = adlc_policy.classify_story(
            "Migrate end-to-end across modules",
            files=["a.py", "b.py", "c.py", "d.py", "e.py"],
        )
        self.assertEqual(t3["tier"], "T3")

    def test_high_risk_paths_and_plan_tier_cannot_be_downgraded(self):
        for job in (
            {"task": "Rotate JWT signing secret", "tier": "T0"},
            {"task": "Update helper", "tier": "T1", "plan": {"files": ["app.py"], "scope": ["infra/gate.yaml"]}},
            {"task": "Update helper", "tier": "T1", "plan": {"tier": "T2"}},
        ):
            with self.subTest(job=job):
                run = server.dashboard.project([{"id": 1, "state": "design", **job}], [])["runs"][0]
                self.assertEqual(run["tier"], "T2")

    def test_fallback_chain_deduplicates_primary_first(self):
        chain = adlc_policy.fallback_chain("copilot", "expert", primary_model="gemini-4-neon")
        self.assertEqual(chain[0], "gemini-4-neon")
        self.assertEqual(len(chain), len(set(chain)))
        self.assertGreaterEqual(len(chain), 2)

    def test_generate_with_fallback_recovers_from_primary_error(self):
        calls = []

        class FlakyProvider:
            def generate(self, prompt, active, lock_fd, *, model_name=None, effort=None):
                calls.append(model_name)
                if len(calls) == 1:
                    raise RuntimeError("rate limited")
                return f"ok:{model_name}"

        orig = providers.coding_provider
        providers.coding_provider = lambda name=None, **kw: FlakyProvider()
        try:
            res, meta = providers.generate_with_fallback("hello", lambda: True, None, role="developer", model_size="large")
            self.assertTrue(res.startswith("ok:"))
            self.assertEqual(meta["fallbacks_tried"], 1)
        finally:
            providers.coding_provider = orig


class ParallelPoolAndConflictTests(unittest.TestCase):
    def test_parallel_pool_respects_max_3_cap(self):
        self.assertEqual(parallel.resolve_max_parallel(99), 3)
        self.assertEqual(parallel.resolve_max_parallel(0), 1)
        pool = parallel.ParallelRunPool(max_workers=10)
        self.assertEqual(pool.max_workers, 3)
        gate = threading.Event()
        try:
            self.assertIsNotNone(pool.submit(1, gate.wait, 5))
            self.assertIsNotNone(pool.submit(2, gate.wait, 5))
            self.assertIsNotNone(pool.submit(3, gate.wait, 5))
            self.assertIsNone(pool.submit(4, gate.wait, 5))
            self.assertEqual(pool.status()["active_count"], 3)
            self.assertEqual(pool.status()["available_slots"], 0)
        finally:
            gate.set()
            pool.shutdown(wait=True)

    def test_same_repo_branch_conflict_detection_and_clean_merge_guide(self):
        jobs = [
            {"id": 1, "ticket": "ADLC-1", "repository": "org/app", "state": "complete",
             "plan": {"branch": "saarang/run-1", "files": ["saarang/auth.py", "saarang/server.py"]}},
            {"id": 2, "ticket": "ADLC-2", "repository": "org/app", "state": "building",
             "plan": {"branch": "saarang/run-2", "files": ["saarang/server.py", "web/src/App.tsx"]}},
            {"id": 3, "ticket": "ADLC-3", "repository": "org/other", "state": "building",
             "plan": {"branch": "saarang/run-3", "files": ["saarang/server.py"]}},
        ]
        report = parallel.analyze_branch_conflicts(jobs[1], jobs)
        self.assertTrue(report["has_conflicts"])
        self.assertEqual(report["conflict_count"], 1)
        c = report["conflicts"][0]
        self.assertEqual(c["other_job_id"], 1)
        self.assertEqual(c["overlapping_files"], ["saarang/server.py"])
        self.assertEqual(c["merge_order"], [1, 2])
        self.assertIn("git rebase origin/main", c["clean_merge_guide"])
        self.assertIn("Saarang Branch Conflict & Clean-Merge Advisory", report["pr_comment_markdown"])


class WorkspacesSkillPacksAndMcpTests(unittest.TestCase):
    def test_flexible_2_to_4_level_workspace_hierarchy(self):
        w2 = workspaces.validate_workspace({"repository": "acme/api"})
        self.assertEqual(w2["lineage"], ["acme", "acme/api"])
        w3 = workspaces.validate_workspace({"org": "acme", "project": "checkout", "repository": "acme/api"})
        self.assertEqual(w3["lineage"], ["acme", "checkout", "acme/api"])
        w4 = workspaces.validate_workspace({
            "org": "acme", "division": "commerce", "project": "checkout", "repository": "acme/api",
        })
        self.assertEqual(w4["lineage"], ["acme", "commerce", "checkout", "acme/api"])

    def test_cve_security_skill_flags_leaked_key(self):
        clean = skill_packs.run_cve_security_scan(diff_text="+def ok(): return 1\n")
        self.assertTrue(clean["passed"])
        leaked = skill_packs.run_cve_security_scan(diff_text="+KEY='AKIA1234567890ABCDEF'\n")
        self.assertFalse(leaked["passed"])
        self.assertTrue(any(f["rule"] == "aws_key" for f in leaked["findings"]))

    def test_mcp_cannot_approve_t2_without_a_distinct_identity(self):
        from saarang import fixture

        with tempfile.TemporaryDirectory() as tmp:
            mcp = SaarangMCPServer(Path(tmp) / "mcp.sqlite")
            job = mcp._call_tool("saarang_create_run", {"task": fixture.TASK, "tier": "T2"})
            fixture.advance(mcp.store, mcp.store.power("on"))
            result = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "saarang_approve_plan", "arguments": {"job_id": job["job_id"]},
            }})
            self.assertTrue(result["result"]["isError"])
            self.assertEqual(mcp.store.snapshot()["jobs"][0]["state"], "design")

    def test_mcp_server_stdio_tools_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            mcp = SaarangMCPServer(Path(tmp) / "mcp.sqlite")
            init = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(init["result"]["serverInfo"]["version"], "0.3.0")
            listed = mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            names = {t["name"] for t in listed["result"]["tools"]}
            self.assertIn("saarang_create_run", names)
            self.assertIn("saarang_check_conflicts", names)

            created = mcp.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "saarang_create_run", "arguments": {"task": "Add JWT middleware"}},
            })
            payload = json.loads(created["result"]["content"][0]["text"])
            self.assertEqual(payload["job_id"], 1)
            self.assertEqual(payload["classification"]["tier"], "T2")

            steered = mcp.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "saarang_steer_run", "arguments": {"job_id": 1, "guidance": "Use HS256 only"}},
            })
            self.assertTrue(json.loads(steered["result"]["content"][0]["text"])["steered"])


class V02ServerHttpIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.srv = server.create_server(Path(self.tmp.name) / "v02.sqlite")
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

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urlrequest.Request(f"{self.base}{path}", data=data, headers=self.headers, method=method)
        with urlrequest.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_v02_endpoints_end_to_end(self):
        st, pol = self._req("GET", "/policy/adlc")
        self.assertEqual(st, 200)
        self.assertEqual(pol["version"], "0.3.0")
        self.assertEqual(pol["parallel_pool"]["max_workers"], 3)

        st, ws = self._req("POST", "/workspaces", {"org": "acme", "project": "core", "repository": "acme/web"})
        self.assertEqual(st, 200)
        self.assertEqual(ws["workspaces"][0]["lineage"], ["acme", "core", "acme/web"])

        st, snap = self._req("POST", "/file", {"task": "Add JWT auth guard"})
        self.assertEqual(st, 200)
        jid = snap["jobs"][0]["id"]

        st, _ = self._req("POST", "/steer", {"id": jid, "guidance": "Keep zero external deps"})
        self.assertEqual(st, 200)

        st, consult = self._req("POST", "/consult", {"id": jid, "question": "Is docker available?"})
        self.assertEqual(st, 200)
        self.assertIn("Architect guidance", consult["answer"])

        st, _ = self._req("POST", "/diff/comment", {"id": jid, "file": "saarang/auth.py", "line": 42, "body": "Check expiry"})
        self.assertEqual(st, 200)

        st, cmp_res = self._req("POST", "/runs/compare", {"id": jid})
        self.assertEqual(st, 200)
        self.assertEqual(cmp_res["tier"], "T2")

        st, sk = self._req("POST", "/skills/run", {"id": jid, "skills": ["runtime_inspection", "cve_security"]})
        self.assertEqual(st, 200)
        self.assertTrue(sk["all_passed"])

        st, pr_md = self._req("POST", "/pr/signoff-comment", {"id": jid, "post": False})
        self.assertEqual(st, 200)
        self.assertIn("Saarang ADLC Sign-Off", pr_md["markdown"])
        self.assertIn("Tier `T2`", pr_md["markdown"])

        # Advance job to failed so we verify bounded CI self-heal (2 allowed, 3rd rejected with 409)
        with self.srv.runner.store.transaction() as db:
            db.execute("UPDATE jobs SET state='failed' WHERE id=?", (jid,))
        st, _ = self._req("POST", "/ci/heal", {"id": jid, "failure_log": "AssertionError line 10"})
        self.assertEqual(st, 200)
        self.assertEqual(self.srv.runner.store.snapshot()["jobs"][0]["state"], "design")
        with self.srv.runner.store.transaction() as db:
            db.execute("UPDATE jobs SET state='failed' WHERE id=?", (jid,))
        st, _ = self._req("POST", "/ci/heal", {"id": jid, "failure_log": "AssertionError line 12"})
        self.assertEqual(st, 200)
        with self.srv.runner.store.transaction() as db:
            db.execute("UPDATE jobs SET state='failed' WHERE id=?", (jid,))
        with self.assertRaises(urlerror.HTTPError) as ctx:
            self._req("POST", "/ci/heal", {"id": jid, "failure_log": "3rd attempt should fail"})
        self.assertEqual(ctx.exception.code, 409)

        st, analytics = self._req("GET", "/analytics")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(analytics["recent_spans"]), 1)

        # Verify SSE /events/stream returns text/event-stream ready frame
        req = urlrequest.Request(f"{self.base}/events/stream", headers={"Authorization": f"Bearer {self.srv.token}"})
        with urlrequest.urlopen(req, timeout=5) as resp:
            self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
            first_chunk = resp.readline().decode("utf-8") + resp.readline().decode("utf-8")
            self.assertIn("retry: 2000", first_chunk)


if __name__ == "__main__":
    unittest.main()
