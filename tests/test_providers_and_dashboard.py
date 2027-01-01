"""Focused tests for multi-provider routing, per-agent settings and the Runs Dashboard."""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from saarang import dashboard, fixture, project, providers
from saarang.server import create_server
from saarang.store import Store


class MultiProviderTests(unittest.TestCase):
    def tearDown(self):
        providers.set_runtime_agent_config({})

    def test_supports_copilot_codex_and_claude_and_rejects_unknown(self):
        with patch.dict(os.environ, {}, clear=False):
            for key in ("SAARANG_CODING_PROVIDER", "SAARANG_PLANNER_PROVIDER", "SAARANG_AGENT_CONFIG"):
                os.environ.pop(key, None)
            self.assertEqual(providers.coding_provider().name, "codex")
            for name in ("copilot", "codex", "claude"):
                os.environ["SAARANG_CODING_PROVIDER"] = name
                self.assertEqual(providers.coding_provider().name, name)
            os.environ["SAARANG_CODING_PROVIDER"] = "bogus"
            with self.assertRaises(ValueError):
                providers.coding_provider()

    def test_per_agent_provider_and_model_resolution(self):
        cfg = {
            "planner": {"provider": "copilot", "model": "gemini-4-neon"},
            "developer": {"provider": "copilot", "model": "gemini-4-hydrogen"},
            "reviewer": {"provider": "claude", "model": "claude-opus-4-6"},
            "tester": {"provider": "codex", "model": "gpt-6.1-terra"},
        }
        providers.set_runtime_agent_config(cfg)
        with patch.dict(os.environ, {}, clear=False):
            for key in (
                "SAARANG_CODING_PROVIDER", "SAARANG_AGENT_CONFIG",
                "SAARANG_PLANNER_PROVIDER", "SAARANG_PLANNER_MODEL",
                "SAARANG_DEVELOPER_PROVIDER", "SAARANG_DEVELOPER_MODEL",
                "SAARANG_REVIEWER_PROVIDER", "SAARANG_REVIEWER_MODEL",
                "SAARANG_TESTER_PROVIDER", "SAARANG_TESTER_MODEL",
            ):
                os.environ.pop(key, None)
            self.assertEqual(providers.role_selection("planner"), {"provider": "copilot", "model": "gemini-4-neon"})
            self.assertEqual(providers.role_selection("implementer"), {"provider": "copilot", "model": "gemini-4-hydrogen"})
            self.assertEqual(providers.role_selection("reviewer"), {"provider": "claude", "model": "claude-opus-4-6"})
            self.assertEqual(providers.role_selection("tester"), {"provider": "codex", "model": "gpt-6.1-terra"})

            os.environ["SAARANG_DEVELOPER_MODEL"] = "claude-sonnet-5.5"
            self.assertEqual(providers.role_selection("developer")["model"], "claude-sonnet-5.5")

        with self.assertRaises(ValueError):
            providers.validate_agent_config({"planner": {"provider": "copilot", "model": "bad model; rm -rf"}})
        with self.assertRaises(ValueError):
            providers.validate_agent_config({"unknown_role": {"provider": "copilot", "model": "auto"}})

    def test_copilot_model_parses_jsonl_and_blocks_tool_requests(self):
        good_stdout = "\n".join([
            json.dumps({"type": "assistant.message", "data": {
                "model": "gemini-4-neon",
                "content": '```json\n{"summary": "plan ok"}\n```',
                "toolRequests": [],
                "outputTokens": 42,
                "inputTokens": 120,
            }}),
            json.dumps({"type": "result", "exitCode": 0, "usage": {"premiumRequests": 1}}),
        ])
        with patch.object(project.shutil, "which", return_value="/opt/homebrew/bin/copilot"), \
                patch.object(project, "run", return_value=subprocess.CompletedProcess([], 0, stdout=good_stdout, stderr="")) as mock_run:
            result, usage = project.copilot_model("prompt", lambda: True, None, model_name="gemini-4-neon", effort="high")
        self.assertEqual(result, {"summary": "plan ok"})
        self.assertEqual(usage, {"input_tokens": 120, "output_tokens": 42})
        cmd = mock_run.call_args.args[0]
        self.assertIn("--model", cmd)
        self.assertIn("gemini-4-neon", cmd)
        self.assertIn("--reasoning-effort", cmd)
        self.assertEqual(cmd[-2:], ["--available-tools", ""])

        bad_stdout = json.dumps({"type": "assistant.message", "data": {
            "content": "{}", "toolRequests": [{"name": "bash"}],
        }})
        with patch.object(project.shutil, "which", return_value="/opt/homebrew/bin/copilot"), \
                patch.object(project, "run", return_value=subprocess.CompletedProcess([], 0, stdout=bad_stdout, stderr="")):
            with self.assertRaisesRegex(project.PlanningError, "tool call"):
                project.copilot_model("prompt", lambda: True, None, model_name="gemini-4-neon")

    def test_claude_model_parses_json_and_rejects_errors(self):
        good = json.dumps({"result": '{"ok": true}', "is_error": False,
                           "usage": {"input_tokens": 50, "output_tokens": 10}})
        with patch.object(project.shutil, "which", return_value="/usr/local/bin/claude"), \
                patch.object(project, "run", return_value=subprocess.CompletedProcess([], 0, stdout=good, stderr="")):
            result, usage = project.claude_model("prompt", lambda: True, None, model_name="claude-sonnet-4-6")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(usage, {"input_tokens": 50, "output_tokens": 10})

        bad = json.dumps({"result": "err", "is_error": True})
        with patch.object(project.shutil, "which", return_value="/usr/local/bin/claude"), \
                patch.object(project, "run", return_value=subprocess.CompletedProcess([], 0, stdout=bad, stderr="")):
            with self.assertRaises(project.PlanningError):
                project.claude_model("prompt", lambda: True, None, model_name="claude-sonnet-4-6")


class RunsDashboardAndAgentApiTests(unittest.TestCase):
    def tearDown(self):
        providers.set_runtime_agent_config({})

    def test_agent_config_persistence_and_runs_dashboard_endpoints(self):
        directory = tempfile.TemporaryDirectory(prefix="saarang-dashboard-")
        self.addCleanup(directory.cleanup)
        db_path = Path(directory.name) / "journal.sqlite"
        store = Store(db_path)
        job_id = store.file(fixture.TASK, ticket="DASH-1")
        self.assertEqual(job_id, 1)

        server = create_server(db_path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.runner.close)
        self.addCleanup(server.shutdown)

        auth = {"Authorization": "Bearer " + server.token, "Content-Type": "application/json"}
        agents_payload = {
            "agents": {
                "planner": {"provider": "copilot", "model": "gemini-4-neon"},
                "developer": {"provider": "copilot", "model": "gemini-4-hydrogen"},
                "reviewer": {"provider": "copilot", "model": "gemini-4-neon"},
                "tester": {"provider": "claude", "model": "claude-sonnet-4-6"},
            }
        }
        req = Request(server.origin + "/agents/config", data=json.dumps(agents_payload).encode(), headers=auth, method="POST")
        with urlopen(req, timeout=5) as resp:
            snapshot = json.loads(resp.read())

        self.assertEqual(snapshot["agent_config"]["planner"], {"provider": "copilot", "model": "gemini-4-neon"})
        self.assertEqual(snapshot["agent_config"]["developer"], {"provider": "copilot", "model": "gemini-4-hydrogen"})
        self.assertEqual(snapshot["agent_config"]["tester"], {"provider": "claude", "model": "claude-sonnet-4-6"})
        self.assertEqual(snapshot["coding_provider"], "copilot")
        self.assertIn("copilot", snapshot["provider_catalog"])
        self.assertIn("codex", snapshot["provider_catalog"])
        self.assertIn("claude", snapshot["provider_catalog"])

        dash_req = Request(server.origin + "/runs/dashboard", headers={"Authorization": "Bearer " + server.token})
        with urlopen(dash_req, timeout=5) as resp:
            dash = json.loads(resp.read())
        self.assertEqual(dash["summary"]["total"], 1)
        self.assertEqual(dash["summary"]["waiting"], 1)
        run = dash["runs"][0]
        self.assertEqual(run["job_id"], 1)
        self.assertEqual(run["ticket"], "demo:DASH-1")
        self.assertEqual([s["name"] for s in run["stages"]], list(dashboard.STAGES))
        self.assertGreaterEqual(len(run["checklist"]), 3)
        self.assertEqual(run["checklist_summary"]["total"], len(run["checklist"]))
        self.assertIn("gemini-4-neon", run["models"])
        self.assertIn("gemini-4-hydrogen", run["models"])

    def test_dashboard_marks_positional_demo_checks_and_gates_passed(self):
        directory = tempfile.TemporaryDirectory(prefix="saarang-demo-dash-")
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "journal.sqlite")
        j1 = store.file(fixture.TASK, ticket="DEMO-PASS")
        store.power("on")
        gen = store.snapshot()["generation"]
        store.run_claim(store.claim(gen))
        store.act(j1, "approve", store.snapshot()["jobs"][0]["approval"])
        store.run_claim(store.claim(gen))
        store.act(j1, "approve", store.snapshot()["jobs"][0]["approval"])
        store.power("off")
        snap = store.snapshot()
        dash = dashboard.project(snap["jobs"], snap["events"])
        self.assertEqual(dash["summary"]["passed"], 1)
        run = dash["runs"][0]
        self.assertEqual(run["checklist_summary"]["failed"], 0)
        self.assertEqual(run["checklist_summary"]["pending"], 0)
        self.assertEqual(run["checklist_summary"]["passed"], run["checklist_summary"]["total"])
        self.assertGreaterEqual(run["checklist_summary"]["total"], 6)


if __name__ == "__main__":
    unittest.main()
