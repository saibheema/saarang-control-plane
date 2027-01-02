"""Stateless FastAPI ASGI control plane for horizontally scalable HA deployments."""
import os
import time

from . import adlc_policy, auth, dashboard, governance, providers, telemetry
from .store_common import Conflict


def create_asgi_app(store=None, *, token=None, rate_limit=None, planner_scope=None):
    """Build a stateless FastAPI app backed by PostgresStore or SQLite Store."""
    from fastapi import FastAPI, HTTPException, Request, Response
    from fastapi.responses import JSONResponse, PlainTextResponse

    if store is None:
        if os.getenv("SAARANG_STORE_BACKEND") == "postgres" and os.getenv("SAARANG_DATABASE_URL"):
            from .pg_store import PostgresStore

            store = PostgresStore(os.environ["SAARANG_DATABASE_URL"])
        else:
            from pathlib import Path
            from .store import Store

            store = Store(Path(os.getenv("SAARANG_DATA_DIR", "/tmp")) / "journal.sqlite")
    if rate_limit is None:
        rate_limit = int(os.getenv("SAARANG_RATE_LIMIT", "120") or "0")
    if planner_scope is None:
        planner_scope = os.getenv("SAARANG_PLANNER_SCOPE")

    app = FastAPI(title="Saarang Enterprise Control Plane", docs_url=None, redoc_url=None, openapi_url=None)
    limiter = governance.RateLimiter(limit=rate_limit, window_seconds=60.0) if rate_limit > 0 else None
    server_token = token if token is not None else os.getenv("SAARANG_ACCESS_TOKEN", "")

    @app.middleware("http")
    async def security_and_telemetry(request: Request, call_next):
        started = time.monotonic()
        path = request.url.path
        if limiter is not None and path not in ("/livez", "/readyz"):
            client = request.client.host if request.client else "unknown"
            allowed, _, retry_after = limiter.allow(client)
            if not allowed:
                telemetry.metrics.inc_rate_limited()
                return JSONResponse(
                    {"error": "Rate limit exceeded"},
                    status_code=429,
                    headers={"Retry-After": str(int(retry_after) + 1)},
                )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        )
        elapsed_ms = (time.monotonic() - started) * 1000.0
        telemetry.metrics.observe_http(request.method, path, response.status_code, elapsed_ms)
        telemetry.log_event(
            "info" if response.status_code < 400 else "warn",
            "asgi_request",
            method=request.method,
            path=path,
            status=response.status_code,
            latency_ms=round(elapsed_ms, 2),
        )
        return response

    def _principal(request: Request, permission="read"):
        principal = auth.authenticate(request.headers, server_token)
        if principal is None:
            telemetry.metrics.inc_auth_failure()
            raise HTTPException(status_code=401, detail="Authentication required")
        try:
            auth.require_permission(principal, permission)
        except PermissionError as error:
            telemetry.metrics.inc_auth_failure()
            raise HTTPException(status_code=403, detail=str(error)) from error
        return principal

    def _project_dashboard():
        saved = store.agent_config()
        resolved = providers.agent_config(saved=saved)
        if hasattr(store, "list_jobs"):
            jobs = store.list_jobs()
            events = []
        else:
            snap = store.snapshot()
            jobs, events = snap["jobs"], snap["events"]
        planner_runs = []
        if planner_scope:
            try:
                planner_runs = dashboard.read_planner_runs(planner_scope, jobs)
            except Exception:
                planner_runs = []
        return dashboard.project(jobs, events, planner_runs=planner_runs, agent_config=resolved)

    @app.get("/livez")
    def livez():
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(response: Response):
        db_ok = True
        try:
            if hasattr(store, "ping"):
                store.ping()
            else:
                store.snapshot()
        except Exception:
            db_ok = False
        preflight = providers.preflight(
            saved=store.agent_config() if db_ok else {},
            policy=store.provider_policy() if db_ok else governance.effective_policy(),
        )
        if not db_ok:
            response.status_code = 503
        return {"ready": db_ok, "database": "ok" if db_ok else "unavailable", "providers": preflight}

    @app.get("/metrics")
    def metrics_endpoint(request: Request):
        _principal(request, "read")
        projected = _project_dashboard()
        return PlainTextResponse(
            telemetry.metrics.render_prometheus(projected.get("summary")),
            media_type="text/plain; version=0.0.4",
        )

    @app.get("/runs/dashboard")
    def runs_dashboard(
        request: Request,
        status: str | None = None,
        repo: str | None = None,
        provider: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ):
        _principal(request, "read")
        projected = _project_dashboard()
        return dashboard.filter_and_paginate(
            projected, status=status, repo=repo, provider=provider, query=q, limit=limit, offset=offset
        )

    @app.get("/audit/export")
    def audit_export(request: Request, format: str = "json", limit: int = 500):
        _principal(request, "read")
        entries = store.audit_log(limit=limit)
        if format.lower() == "csv":
            return PlainTextResponse(
                governance.format_audit_csv(entries),
                media_type="text/csv",
                headers={"Content-Disposition": 'attachment; filename="saarang-audit.csv"'},
            )
        return {"entries": entries, "verified": governance.verify_audit_chain(entries)}

    @app.post("/agents/config")
    async def save_agents(request: Request):
        principal = _principal(request, "manage_agents")
        body = await request.json()
        agents = body.get("agents") if isinstance(body, dict) else None
        if not isinstance(agents, dict):
            raise HTTPException(status_code=400, detail="Provide an agents object")
        try:
            saved = store.save_agent_config(agents, actor=principal.subject)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"agent_config": providers.agent_config(saved=saved)}

    @app.post("/policy/providers")
    async def save_policy(request: Request):
        principal = _principal(request, "manage_policy")
        body = await request.json()
        policy_in = body.get("policy") if isinstance(body, dict) else None
        if not isinstance(policy_in, dict):
            raise HTTPException(status_code=400, detail="Provide a policy object")
        try:
            saved = store.save_provider_policy(policy_in, actor=principal.subject)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"provider_policy": saved}

    @app.post("/jobs")
    async def create_job(request: Request):
        principal = _principal(request, "file_job")
        body = await request.json()
        if not isinstance(body, dict) or not body.get("task"):
            raise HTTPException(status_code=400, detail="Provide task")
        ticket = body.get("ticket") or f"api:{int(time.time() * 1000)}"
        tier = body.get("tier")
        if tier is not None and tier not in adlc_policy.TIERS:
            raise HTTPException(status_code=400, detail="Invalid risk tier")
        if hasattr(store, "transition"):
            job_id = store.file_job(ticket, body["task"], repository=body.get("repository", ""),
                                    actor=principal.subject, tier=tier)
        else:
            job_id = store.file(body["task"], ticket=ticket, author=principal.subject,
                                target={"repository": body.get("repository"), "tier": tier})
        return {"job_id": job_id, "filed_by": principal.subject}

    @app.post("/jobs/{job_id}/approve")
    def approve_job(job_id: int, request: Request):
        principal = _principal(request, "approve_job")
        try:
            if hasattr(store, "transition"):
                if not store.transition(job_id, next_state="approved", actor=principal.subject, principal=principal):
                    raise HTTPException(status_code=404, detail="Job not found")
            else:
                job = next((j for j in store.snapshot()["jobs"] if j["id"] == job_id), None)
                if not job:
                    raise HTTPException(status_code=404, detail="Job not found")
                if job["state"] != "design":
                    raise HTTPException(status_code=409, detail="Job is not awaiting plan approval")
                store.act_as(principal, job_id, "approve", job["approval"])
        except PermissionError as error:
            telemetry.metrics.inc_auth_failure()
            raise HTTPException(status_code=403, detail=str(error)) from error
        except Conflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {"job_id": job_id, "status": "approved", "approved_by": principal.subject}

    return app
