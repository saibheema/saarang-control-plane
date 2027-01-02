"""Enterprise readiness tests covering Phase 1 (hardening/pagination/telemetry),
Phase 2 (RBAC/4-eyes/governance/SIEM/rate-limiting), and Phase 3 (Postgres HA/ASGI).
"""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from saarang import auth, fixture, governance, providers
from saarang.server import create_server
from saarang.store import Store


class EnterpriseGovernanceUnitTests(unittest.TestCase):
    def tearDown(self):
        governance.set_runtime_policy(governance.DEFAULT_POLICY)
        providers.set_runtime_agent_config({})

    def test_jwt_issue_verify_and_reject_tampered_or_expired(self):
        secret = "super-secret-enterprise-signing-key-32bytes"
        tok = auth.issue_hs256_jwt("alice@example.com", "approver", secret, ttl_seconds=120, issuer="saarang-sso")
        principal = auth.verify_hs256_jwt(tok, secret, issuer="saarang-sso")
        self.assertEqual(principal.subject, "alice@example.com")
        self.assertEqual(principal.role, "approver")
        self.assertTrue(principal.can("approve_job"))
        self.assertFalse(principal.can("manage_policy"))

        # Tampered token rejected
        bad = tok[:-2] + ("AA" if tok[-2:] != "AA" else "BB")
        self.assertIsNone(auth.verify_hs256_jwt(bad, secret, issuer="saarang-sso"))
        # Expired token rejected
        expired = auth.issue_hs256_jwt("alice@example.com", "approver", secret, ttl_seconds=-10)
        self.assertIsNone(auth.verify_hs256_jwt(expired, secret))

    def test_secret_redaction_cost_budget_and_audit_hash_chain(self):
        dirty = {
            "msg": "failed with ghp_1234567890abcdefghij1234567890 and sk-abcdef1234567890abcdef123456",
            "auth": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig",
        }
        clean = governance.redact_secrets(dirty)
        self.assertNotIn("ghp_", clean["msg"])
        self.assertNotIn("sk-", clean["msg"])
        self.assertIn("[REDACTED]", clean["msg"])
        self.assertIn("[REDACTED]", clean["auth"])

        cost = governance.estimate_cost_usd("gemini-4-neon", 1_000_000, 1_000_000)
        self.assertEqual(cost, 12.5)
        with self.assertRaises(governance.SpendLimitExceeded):
            governance.check_spend_budget(12.5, {"max_spend_usd": 10.0})

        entries = governance.chain_audit_entries([
            {"id": 1, "job": 1, "created": 100.0, "kind": "filed", "stage": "intake", "status": "ok", "detail": {"actor": "alice"}},
            {"id": 2, "job": 1, "created": 101.0, "kind": "approved", "stage": "approval", "status": "ok", "detail": {"actor": "bob"}},
        ])
        self.assertTrue(governance.verify_audit_chain(entries))
        entries[1]["detail"]["actor"] = "mallory"
        self.assertFalse(governance.verify_audit_chain(entries))

    def test_rate_limiter_enforces_window(self):
        limiter = governance.RateLimiter(limit=2, window_seconds=10.0)
        self.assertTrue(limiter.allow("127.0.0.1", now=1.0)[0])
        self.assertTrue(limiter.allow("127.0.0.1", now=2.0)[0])
        allowed, remaining, retry_after = limiter.allow("127.0.0.1", now=3.0)
        self.assertFalse(allowed)
        self.assertEqual(remaining, 0)
        self.assertGreater(retry_after, 0)
        self.assertTrue(limiter.allow("127.0.0.1", now=12.0)[0])


class EnterpriseHttpAndRbacTests(unittest.TestCase):
    def tearDown(self):
        governance.set_runtime_policy(governance.DEFAULT_POLICY)
        providers.set_runtime_agent_config({})

    def _start_server(self, env_overrides):
        directory = tempfile.TemporaryDirectory(prefix="saarang-ent-")
        self.addCleanup(directory.cleanup)
        db_path = Path(directory.name) / "journal.sqlite"
        patcher = patch.dict(os.environ, env_overrides, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        server = create_server(db_path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.runner.close)
        self.addCleanup(server.shutdown)
        return server, db_path

    def _req(self, url, *, token=None, body=None, method=None):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=headers, method=method or ("POST" if data is not None else "GET"))
        return urlopen(req, timeout=5)

    def test_rbac_four_eyes_policy_allowlist_and_approval_invalidation(self):
        jwt_secret = "test-enterprise-jwt-secret-1234567890"
        server, _ = self._start_server({"SAARANG_JWT_SECRET": jwt_secret})

        viewer_tok = auth.issue_hs256_jwt("viewer@co.io", "viewer", jwt_secret)
        dev_tok = auth.issue_hs256_jwt("alice@co.io", "developer", jwt_secret)
        approver_alice_tok = auth.issue_hs256_jwt("alice@co.io", "approver", jwt_secret)
        approver_bob_tok = auth.issue_hs256_jwt("bob@co.io", "approver", jwt_secret)
        admin_tok = auth.issue_hs256_jwt("admin@co.io", "admin", jwt_secret)

        # Unauthenticated /livez and /readyz probes work
        with self._req(server.origin + "/livez") as resp:
            self.assertEqual(json.loads(resp.read())["status"], "ok")
        with self._req(server.origin + "/readyz") as resp:
            ready = json.loads(resp.read())
            self.assertTrue(ready["ready"])
            self.assertIn("providers", ready)

        # Viewer can read snapshot & metrics, cannot file a job
        with self._req(server.origin + "/snapshot", token=viewer_tok) as resp:
            snap = json.loads(resp.read())
            self.assertEqual(snap["principal"]["role"], "viewer")
        with self._req(server.origin + "/metrics", token=viewer_tok) as resp:
            prom = resp.read().decode()
            self.assertIn("saarang_http_requests_total", prom)
            self.assertIn("saarang_runs_total", prom)
        with self.assertRaises(HTTPError) as denied:
            self._req(server.origin + "/file", token=viewer_tok, body={"task": fixture.TASK})
        self.assertEqual(denied.exception.code, 403)
        denied.exception.close()

        with self._req(server.origin + "/configurables", token=viewer_tok) as resp:
            self.assertFalse(json.loads(resp.read())["editable"])
        with self.assertRaises(HTTPError) as denied:
            self._req(server.origin + "/configurables", token=viewer_tok, body={"action": "assign"})
        self.assertEqual(denied.exception.code, 403)
        denied.exception.close()

        # Admin enables 4-eyes and restricts allowed providers to copilot + gemini-4-* models
        with self._req(server.origin + "/policy/providers", token=admin_tok, body={
            "policy": {
                "allowed_providers": ["copilot"],
                "allowed_models": ["gemini-4-*"],
                "require_four_eyes": True,
                "max_spend_usd": 25.0,
                "retention_days": 30,
            }
        }) as resp:
            snap = json.loads(resp.read())
            self.assertTrue(snap["provider_policy"]["require_four_eyes"])

        # Disallowed provider rejected by policy
        with self.assertRaises(HTTPError) as blocked:
            self._req(server.origin + "/agents/config", token=admin_tok, body={
                "agents": {"planner": {"provider": "claude", "model": "claude-opus-4-6"}}
            })
        self.assertEqual(blocked.exception.code, 400)
        blocked.exception.close()

        # Allowed provider + model succeeds and is audit-logged
        with self._req(server.origin + "/agents/config", token=admin_tok, body={
            "agents": {
                "planner": {"provider": "copilot", "model": "gemini-4-neon"},
                "developer": {"provider": "copilot", "model": "gemini-4-hydrogen"},
            }
        }) as resp:
            snap = json.loads(resp.read())
            self.assertEqual(snap["agent_config"]["planner"]["model"], "gemini-4-neon")

        # Developer (alice) files job, advance to design stage
        with self._req(server.origin + "/file", token=dev_tok, body={"task": fixture.TASK, "ticket": "ENT-1"}) as resp:
            self.assertEqual(len(json.loads(resp.read())["jobs"]), 1)
        server.runner.store.power("on")
        gen = server.runner.store.snapshot()["generation"]
        server.runner.store.run_claim(server.runner.store.claim(gen))
        server.runner.store.power("off")

        with self._req(server.origin + "/snapshot", token=approver_bob_tok) as resp:
            design_job = json.loads(resp.read())["jobs"][0]
        self.assertEqual(design_job["state"], "design")

        # 4-eyes: Alice (author) CANNOT self-approve her own job!
        with self.assertRaises(HTTPError) as self_approve:
            self._req(server.origin + "/act", token=approver_alice_tok, body={
                "id": design_job["id"], "action": "approve", "approval": design_job["approval"]
            })
        self.assertEqual(self_approve.exception.code, 403)
        self_approve.exception.close()

        # Changing agent config invalidates pending design approval digest!
        with self._req(server.origin + "/agents/config", token=admin_tok, body={
            "agents": {
                "planner": {"provider": "copilot", "model": "gemini-4-hydrogen"},
                "developer": {"provider": "copilot", "model": "gemini-4-hydrogen"},
            }
        }):
            pass
        with self.assertRaises(HTTPError) as stale:
            self._req(server.origin + "/act", token=approver_bob_tok, body={
                "id": design_job["id"], "action": "approve", "approval": design_job["approval"]
            })
        self.assertEqual(stale.exception.code, 409)
        stale.exception.close()

        # Bob fetches fresh approval digest and approves successfully (4-eyes satisfied)
        with self._req(server.origin + "/snapshot", token=approver_bob_tok) as resp:
            fresh_job = json.loads(resp.read())["jobs"][0]
        with self._req(server.origin + "/act", token=approver_bob_tok, body={
            "id": fresh_job["id"], "action": "approve", "approval": fresh_job["approval"]
        }) as resp:
            approved_snap = json.loads(resp.read())
            self.assertEqual(approved_snap["jobs"][0]["state"], "approved")

        # Paginated /runs/dashboard + filtered query
        with self._req(server.origin + "/runs/dashboard?provider=copilot&limit=1&offset=0", token=viewer_tok) as resp:
            page = json.loads(resp.read())
            self.assertEqual(page["total_filtered"], 1)
            self.assertEqual(len(page["runs"]), 1)
            self.assertFalse(page["has_more"])

        # Hash-chained SIEM Audit Export (JSON + CSV)
        with self._req(server.origin + "/audit/export?format=json", token=viewer_tok) as resp:
            audit_data = json.loads(resp.read())
            self.assertTrue(audit_data["verified"])
            kinds = [e["kind"] for e in audit_data["entries"]]
            self.assertIn("policy_changed", kinds)
            self.assertIn("agent_config_changed", kinds)
        with self._req(server.origin + "/audit/export?format=csv", token=viewer_tok) as resp:
            csv_text = resp.read().decode()
            self.assertIn("entry_hash", csv_text)
            self.assertIn("policy_changed", csv_text)

    def test_t2_requires_independent_approval_at_both_gates(self):
        secret = "test-enterprise-jwt-secret-1234567890"
        server, _ = self._start_server({"SAARANG_JWT_SECRET": secret, "SAARANG_REQUIRE_FOUR_EYES": "0"})
        author = auth.issue_hs256_jwt("alice", "approver", secret)
        reviewer = auth.issue_hs256_jwt("bob", "approver", secret)
        with self._req(server.origin + "/file", token=author, body={"task": fixture.TASK, "tier": "T2"}) as resp:
            snap = json.load(resp)
        self.assertFalse(snap["provider_policy"]["require_four_eyes"])
        self.assertEqual(snap["runs_dashboard"]["runs"][0]["tier"], "T2")
        store = server.runner.store
        generation = store.power("on")
        for state in ("design", "review"):
            self.assertTrue(fixture.advance(store, generation))
            job = store.snapshot()["jobs"][0]
            self.assertEqual(job["state"], state)
            action = {"id": job["id"], "action": "approve", "approval": job["approval"]}
            with self.assertRaises(HTTPError) as denied:
                self._req(server.origin + "/act", token=author, body=action)
            self.assertEqual(denied.exception.code, 403)
            denied.exception.close()
            self.assertEqual(store.snapshot()["jobs"][0]["state"], state)
            with self._req(server.origin + "/act", token=reviewer, body=action) as resp:
                self.assertEqual(json.load(resp)["jobs"][0]["state"], "approved" if state == "design" else "draft")

    def test_tier_change_invalidates_approval_and_duplicate_filing_keeps_author(self):
        secret = "test-enterprise-jwt-secret-1234567890"
        server, _ = self._start_server({"SAARANG_JWT_SECRET": secret, "SAARANG_REQUIRE_FOUR_EYES": "0"})
        author = auth.issue_hs256_jwt("alice", "approver", secret)
        reviewer = auth.issue_hs256_jwt("bob", "approver", secret)
        payload = {"task": fixture.TASK, "ticket": "tier-replay", "tier": "T2"}
        with self._req(server.origin + "/file", token=author, body=payload):
            pass
        store = server.runner.store
        fixture.advance(store, store.power("on"))
        job = store.snapshot()["jobs"][0]
        with self._req(server.origin + "/file", token=reviewer, body={**payload, "tier": "T1"}):
            pass
        self.assertEqual(store.job_author(job["id"]), "alice")
        self.assertEqual(store.snapshot()["jobs"][0]["tier"], "T2")
        with self._req(server.origin + "/plan/edit", token=author, body={
            "id": job["id"], "approval": job["approval"], "updates": {"tier": "T0"}
        }) as resp:
            updated = json.load(resp)
        self.assertEqual(updated["runs_dashboard"]["runs"][0]["tier"], "T2")
        with self.assertRaises(HTTPError) as stale:
            self._req(server.origin + "/act", token=reviewer, body={
                "id": job["id"], "approval": job["approval"], "action": "approve"
            })
        self.assertEqual(stale.exception.code, 409)
        stale.exception.close()

    def test_rate_limit_returns_429(self):
        server, _ = self._start_server({"SAARANG_RATE_LIMIT": "2"})
        with self._req(server.origin + "/snapshot", token=server.token):
            pass
        with self._req(server.origin + "/snapshot", token=server.token):
            pass
        with self.assertRaises(HTTPError) as limited:
            self._req(server.origin + "/snapshot", token=server.token)
        self.assertEqual(limited.exception.code, 429)
        limited.exception.close()

    def test_retention_prunes_old_terminal_events_preserving_audit_records(self):
        directory = tempfile.TemporaryDirectory(prefix="saarang-ret-")
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "journal.sqlite")
        j1 = store.file(fixture.TASK, ticket="RET-1")
        store.power("on")
        gen = store.snapshot()["generation"]
        store.run_claim(store.claim(gen))
        store.act(j1, "approve", store.snapshot()["jobs"][0]["approval"])
        store.run_claim(store.claim(gen))
        store.act(j1, "approve", store.snapshot()["jobs"][0]["approval"])
        store.power("off")
        with store.transaction() as db:
            db.execute("UPDATE events SET created=?", (time.time() - 100 * 86400,))
        deleted = store.prune_older_than(30)
        self.assertGreater(deleted, 0)
        remaining_kinds = {e["kind"] for e in store.snapshot()["events"]}
        self.assertIn("approved", remaining_kinds)
        self.assertIn("draft", remaining_kinds)


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL") or os.environ.get("SAARANG_PLANNER_DB"), "Requires Postgres")
class PostgresHaAndAsgiTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from uuid import uuid4

        self.dsn = os.environ.get("TEST_DATABASE_URL") or os.environ["SAARANG_PLANNER_DB"]
        self.schema = f"ent_{uuid4().hex[:12]}"
        with psycopg.connect(self.dsn, autocommit=True) as db:
            db.execute(f"CREATE SCHEMA {self.schema}")
        sep = "&" if "?" in self.dsn else "?"
        self.scoped_dsn = f"{self.dsn}{sep}options=-csearch_path%3D{self.schema}"

    def tearDown(self):
        import psycopg

        governance.set_runtime_policy(governance.DEFAULT_POLICY)
        providers.set_runtime_agent_config({})
        with psycopg.connect(self.dsn, autocommit=True) as db:
            db.execute(f"DROP SCHEMA IF EXISTS {self.schema} CASCADE")

    def test_asgi_tier_policy_is_enforced_on_persisted_job(self):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("Requires FastAPI")
        from saarang.asgi import create_asgi_app
        from saarang.pg_store import PostgresStore

        secret = "enterprise-test-signing-key-for-asgi"
        with patch.dict(os.environ, {"SAARANG_JWT_SECRET": secret, "SAARANG_REQUIRE_FOUR_EYES": "0"}):
            pg = PostgresStore(self.scoped_dsn)
            client = TestClient(create_asgi_app(pg))
            author = {"Authorization": "Bearer " + auth.issue_hs256_jwt("alice", "approver", secret)}
            reviewer = {"Authorization": "Bearer " + auth.issue_hs256_jwt("bob", "approver", secret)}
            body = {"ticket": "HA-T2", "task": "Change a label", "tier": "T2"}
            job_id = client.post("/jobs", json=body, headers=author).json()["job_id"]
            path = f"/jobs/{job_id}/approve"
            self.assertEqual(client.post(path, headers=author).status_code, 403)
            self.assertEqual(pg.list_jobs()[0]["state"], "queued")
            self.assertEqual(client.post(path, headers=reviewer).status_code, 200)
            self.assertEqual(pg.list_jobs()[0]["state"], "approved")

    def test_postgres_skip_locked_concurrent_claims_and_asgi_app(self):
        from saarang.pg_store import PostgresStore

        pg = PostgresStore(self.scoped_dsn)
        j1 = pg.file_job("HA-1", "Task one", repository="org/repo", actor="alice@co.io")
        j2 = pg.file_job("HA-2", "Task two", repository="org/repo", actor="alice@co.io")
        self.assertNotEqual(j1, j2)

        c1 = pg.claim_next("worker-1")
        c2 = pg.claim_next("worker-2")
        c3 = pg.claim_next("worker-3")
        self.assertIsNotNone(c1)
        self.assertIsNotNone(c2)
        self.assertIsNone(c3)
        self.assertNotEqual(c1["id"], c2["id"])

        pg.save_provider_policy({"allowed_providers": ["copilot"], "require_four_eyes": True}, actor="admin@co.io")
        pg.save_agent_config({"planner": {"provider": "copilot", "model": "gemini-4-neon"}}, actor="admin@co.io")
        entries = pg.audit_log()
        self.assertTrue(governance.verify_audit_chain(entries))

        try:
            from fastapi.testclient import TestClient
            from saarang.asgi import create_asgi_app
        except ImportError:
            return

        jwt_secret = "asgi-ha-secret-key-for-testing-123456"
        with patch.dict(os.environ, {"SAARANG_JWT_SECRET": jwt_secret}):
            app = create_asgi_app(pg, token="fallback-token", rate_limit=50)
            client = TestClient(app)
            self.assertEqual(client.get("/livez").status_code, 200)
            self.assertEqual(client.get("/readyz").status_code, 200)

            alice_approver = auth.issue_hs256_jwt("alice@co.io", "approver", jwt_secret)
            bob_approver = auth.issue_hs256_jwt("bob@co.io", "approver", jwt_secret)
            # 4-eyes enforced via ASGI
            self.assertEqual(
                client.post(f"/jobs/{j1}/approve", headers={"Authorization": f"Bearer {alice_approver}"}).status_code,
                403,
            )
            self.assertEqual(
                client.post(f"/jobs/{j1}/approve", headers={"Authorization": f"Bearer {bob_approver}"}).status_code,
                200,
            )
            dash = client.get("/runs/dashboard", headers={"Authorization": f"Bearer {bob_approver}"})
            self.assertEqual(dash.status_code, 200)
            self.assertEqual(dash.json()["summary"]["total"], 2)
            prom = client.get("/metrics", headers={"Authorization": f"Bearer {bob_approver}"})
            self.assertEqual(prom.status_code, 200)
            self.assertIn("saarang_http_requests_total", prom.text)


if __name__ == "__main__":
    unittest.main()
