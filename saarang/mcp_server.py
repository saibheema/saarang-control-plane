"""Zero-dependency stdio MCP (Model Context Protocol) server for Saarang ADLC Control Plane."""
import json
from pathlib import Path
import sys

from . import __version__, adlc_policy, dashboard, parallel, providers
from .store import Store

MCP_TOOLS = [
    {
        "name": "saarang_list_runs",
        "description": "List ADLC pipeline runs with 6-agent stage statuses and deterministic check summaries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Optional status filter (all|running|waiting|passed|failed|paused)."},
                "limit": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "saarang_get_run",
        "description": "Get full 6-agent sign-off checklist matrix, diff, and branch conflict report for a run ID.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "integer"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "saarang_create_run",
        "description": "Launch a new ADLC pipeline run with automatic T0-T3 risk classification and skill declaration.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "tier": {"type": "string", "enum": ["T0", "T1", "T2", "T3"]},
                "repository": {"type": "string"},
            },
            "required": ["task"],
        },
    },
    {
        "name": "saarang_approve_plan",
        "description": "Approve the Plan Gate for a run waiting in design state.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "integer"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "saarang_steer_run",
        "description": "Inject live operator steering guidance into a run without restarting it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "integer"},
                "guidance": {"type": "string"},
            },
            "required": ["job_id", "guidance"],
        },
    },
    {
        "name": "saarang_check_conflicts",
        "description": "Check same-repo branch dependencies & overlapping files against parallel runs and produce a clean-merge guide.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "integer"}},
            "required": ["job_id"],
        },
    },
]


class SaarangMCPServer:
    """JSON-RPC 2.0 MCP handler over stdio backed directly by Saarang Store."""

    def __init__(self, db_path):
        self.store = Store(Path(db_path))

    def handle_message(self, msg):
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "saarang-control-plane", "version": __version__},
                },
            }
        if method == "notifications/initialized":
            return None
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                result = self._call_tool(name, args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]},
                }
            except Exception as error:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": str(error)}]},
                }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _call_tool(self, name, args):
        if name == "saarang_list_runs":
            snap = self.store.snapshot()
            resolved = providers.agent_config(saved=self.store.agent_config())
            return dashboard.project(
                snap["jobs"], snap["events"], agent_config=resolved,
                status=args.get("status"), limit=int(args.get("limit") or 20),
            )
        if name == "saarang_get_run":
            jid = int(args["job_id"])
            snap = self.store.snapshot()
            job = next((j for j in snap["jobs"] if j["id"] == jid), None)
            if not job:
                raise ValueError(f"Run #{jid} not found")
            resolved = providers.agent_config(saved=self.store.agent_config())
            proj = dashboard.project(snap["jobs"], snap["events"], agent_config=resolved, limit=200)
            run = next((r for r in proj["runs"] if r.get("job_id") == jid), None)
            conflicts = parallel.analyze_branch_conflicts(job, snap["jobs"])
            return {"job": job, "run": run, "conflicts": conflicts}
        if name == "saarang_create_run":
            task = str(args.get("task") or "").strip()
            if not task:
                raise ValueError("task is required")
            classification = adlc_policy.classify_story(task, explicit_tier=args.get("tier"))
            jid = self.store.file(task, target={"tier": classification["tier"]})
            job = next(j for j in self.store.snapshot()["jobs"] if j["id"] == jid)
            return {"job_id": job["id"], "state": job["state"], "classification": classification}
        if name == "saarang_approve_plan":
            jid = int(args["job_id"])
            snap = self.store.snapshot()
            job = next((j for j in snap["jobs"] if j["id"] == jid), None)
            if not job:
                raise ValueError(f"Run #{jid} not found")
            self.store.act_as(None, jid, "approve", job.get("approval") or "")
            updated = self.store.snapshot()
            return {"job_id": jid, "state": next(j["state"] for j in updated["jobs"] if j["id"] == jid)}
        if name == "saarang_steer_run":
            jid = int(args["job_id"])
            guidance = str(args.get("guidance") or "").strip()
            if not guidance:
                raise ValueError("guidance is required")
            self.store.record_run_note(jid, "steered", "operator", "accepted", {"guidance": guidance})
            return {"job_id": jid, "steered": True, "guidance": guidance}
        if name == "saarang_check_conflicts":
            jid = int(args["job_id"])
            snap = self.store.snapshot()
            job = next((j for j in snap["jobs"] if j["id"] == jid), None)
            if not job:
                raise ValueError(f"Run #{jid} not found")
            return parallel.analyze_branch_conflicts(job, snap["jobs"])
        raise ValueError(f"Unknown tool: {name}")

    def serve_stdio(self, stdin=None, stdout=None):
        reader = stdin or sys.stdin
        writer = stdout or sys.stdout
        for line in reader:
            raw = line.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            resp = self.handle_message(msg)
            if resp is not None:
                writer.write(json.dumps(resp) + "\n")
                writer.flush()
