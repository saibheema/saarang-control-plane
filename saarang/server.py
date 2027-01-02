"""Shared factory API and web UI, also available as an offline local demo."""
from . import runtime
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import auth, governance, providers, telemetry
from . import cloud, dashboard, fixture, inbox, kube, linear, project, publish, workspace
from .store import Conflict, Store

ASSETS = {
    "/": ("index.html", "text/html"),
    "/legacy": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/app.css": ("app.css", "text/css"),
    "/astryx/app.js": ("astryx/app.js", "text/javascript"),
    "/astryx/app.css": ("astryx/app.css", "text/css"),
}

FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    b'<rect width="32" height="32" rx="8" fill="#1d4ed8"/>'
    b'<text x="16" y="22" text-anchor="middle" font-family="system-ui,-apple-system,sans-serif"'
    b' font-size="18" font-weight="700" fill="#ffffff">S</text></svg>'
)


class Runner:
    shutdown_timeout = 45
    startup_timeout = 30

    def __init__(self, path, cloud_enabled=False, desktop=False, factory=False):
        self.factory = factory
        self.planner_scope = None if factory else os.getenv("SAARANG_PLANNER_SCOPE")
        self.cleanup_lock = threading.Lock()
        budget = project.recovery_deadline.set(time.monotonic() + self.startup_timeout)
        try:
            self.store = Store(path, cloud_enabled)
            self.owner = self.store.path.with_suffix(".runner.lock").open("a")
            try:
                runtime.lock_exclusive(self.owner)
                self.desktop = desktop
                self.saved_settings = {}
                self.overrides = []
                self.restart_required = False
                self.settings_fault = None
                if desktop:
                    try:
                        saved = self.store.workspace()
                        if saved is not None:
                            self.overrides = workspace.activate(saved)
                            self.saved_settings = saved
                            self.store.cloud_enabled = cloud_enabled or saved["cloud"]
                    except (ValueError, project.PlanningError, TypeError, RecursionError):
                        self.settings_fault = "Review and save the workspace settings before starting."
                        self.restart_required = True
                    if not self.saved_settings:
                        self.overrides = [name for name in workspace.FIELDS.values() if name in os.environ]
                    if cloud_enabled and not self.saved_settings.get("cloud"):
                        self.overrides.append("--cloud")
                self.store.power("off")
                try:
                    governance.set_runtime_policy(self.store.provider_policy())
                    providers.set_runtime_agent_config(self.store.agent_config())
                except ValueError:
                    providers.set_runtime_agent_config({})
                self.off_generation = self.store.snapshot()["generation"]
                # An attached Docker CLI can hold the lock until its container is removed.
                for name in self.store.pending_workers():
                    target = self.store.worker_target(name)
                    if target and target.get("container"):
                        project.cleanup(name, target, self.store.track_worker)
                self.wait_worker()
                try:
                    self.cleanup_workers()
                except kube.PendingCreation:
                    # Remain Off and admit recovery controls even when Job creation is ambiguous.
                    pass
                project.docker_timeout(1)
            except BlockingIOError:
                self.owner.close()
                raise RuntimeError("Saarang is already running for this database")
            except Exception:
                self.owner.close()
                raise
        finally:
            project.recovery_deadline.reset(budget)
        self.generation = None
        self.fault = None
        self.stopping = False
        self.stop_in_progress = False
        self.wake = threading.Event()
        self.closed = threading.Event()
        self.native_operator = None
        self.idle = threading.Event()
        self.idle.set()
        self.lock = threading.Lock()
        self.settings_lock = threading.RLock()
        self.linear_lock = threading.Lock()
        self.sync_wake = threading.Event()
        self.sync_fault = None
        if os.environ.get("SAARANG_INTAKE_URL"):
            threading.Thread(target=self.poll_inbox, daemon=True).start()
        self.thread = threading.Thread(target=self.work, daemon=True)
        self.thread.start()

    def sync_inbox(self, automatic, deadline, epoch):
        guard = (epoch, deadline, automatic)
        def active():
            if self.closed.is_set():
                return False
            with self.store.transaction() as db:
                self.store.check_sync(db, guard)
            return True
        count = inbox.sync(self.store, active, guard)
        self.sync_fault = None
        self.wake.set()
        return count

    def poll_inbox(self):
        while not self.closed.is_set():
            self.sync_wake.wait(60)
            self.sync_wake.clear()
            with self.lock:
                generation = self.generation
                epoch = self.store.sync_epoch
            if generation is None or self.closed.is_set() or not self.linear_lock.acquire(blocking=False):
                continue
            try:
                self.sync_inbox(True, time.monotonic() + 50, epoch)
            except (ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error, RuntimeError,
                    subprocess.SubprocessError) as error:
                if not self.closed.is_set() and not self.store.stop_requested.is_set():
                    self.sync_fault = str(error)
            finally:
                self.linear_lock.release()

    def work(self):
        while not self.closed.is_set():
            self.wake.wait(1)
            self.wake.clear()
            try:
                with self.lock:
                    if self.stopping and not self.stop_in_progress:
                        self.store.power("off")
                        self.wait_worker()
                        self.cleanup_workers()
                        self.off_generation = self.store.snapshot()["generation"]
                        self.stopping = False
                record = self.store.pending_cloud()
                with self.lock:
                    recover = not self.stopping and bool(self.store.pending_workers())
                    if recover:
                        self.idle.clear()
                if recover:
                    self.cleanup_workers()
                if record and self.store.cloud_enabled:
                    conclusion = cloud.cancel(record, self.store)
                    if conclusion:
                        self.store.finish_cloud(record["request"], conclusion)
                    else:
                        self.closed.wait(2)
                    continue
                with self.lock:
                    generation = self.generation
                    if generation is None or not self.store.heartbeat(generation):
                        continue
                    self.idle.clear()
                self.fault = None
                if fixture.advance(self.store, generation):
                    self.wake.set()
                elif not self.planner_scope:
                    token = self.store.claim(generation, "repository")
                    if token and self.store.run_claim(token):
                        self.wake.set()
            except (sqlite3.Error, OSError, RuntimeError, ValueError, KeyError, TypeError,
                    AttributeError, subprocess.SubprocessError) as error:
                self.fault = str(error)
            finally:
                self.idle.set()

    def power(self, mode, expected=None):
        with self.lock:
            if self.restart_required and mode != "off":
                raise Conflict("Reopen Saarang to activate the saved workspace")
            if self.closed.is_set() and mode != "off":
                raise ValueError("Runner is shutting down")
            if mode == "off":
                self.generation = None
                self.stopping = True
                self.store.stop_requested.set()
            elif self.stopping:
                raise ValueError("Stop is pending")
            if mode == "off":
                if self.stop_in_progress:
                    raise Conflict("Worker stop is already in progress")
            self.generation = self.store.power(mode, expected) if expected is not None else self.store.power(mode)
            self.stop_in_progress = mode == "off"
            if mode == "on":
                self.sync_wake.set()
        if mode == "off":
            deadline = cloud.shutdown_deadline.get()
            remaining = 45 if deadline is None else max(0, deadline-time.monotonic())
            try:
                if not self.idle.wait(remaining):
                    raise RuntimeError("Worker stop unconfirmed")
                self.wait_worker()
                self.cleanup_workers()
            except Exception:
                with self.lock:
                    self.stop_in_progress = False
                raise
            with self.lock:
                self.stop_in_progress = False
                self.off_generation = self.store.snapshot()["generation"]
                self.stopping = False
        self.wake.set()

    def cleanup_workers(self):
        if not self.cleanup_lock.acquire(timeout=project.docker_timeout(30)):
            raise RuntimeError("Worker cleanup is still in progress")
        try:
            pending = None
            for name in self.store.pending_workers():
                try:
                    project.cleanup(name, self.store.worker_target(name), self.store.track_worker)
                except kube.PendingCreation as error:
                    pending = error
                    continue
                self.store.track_worker(name, False)
            if pending:
                raise pending
        finally:
            self.cleanup_lock.release()

    def wait_worker(self):
        path = self.store.path.with_name(self.store.path.name + ".worker.lock")
        deadline = time.monotonic() + project.docker_timeout(20)
        stop = cloud.shutdown_deadline.get()
        if stop is not None:
            deadline = min(deadline, stop)
        with path.open("a") as lock:
            while True:
                try:
                    runtime.lock_exclusive(lock)
                    return
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise RuntimeError("Previous worker is still running")
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))

    def close(self):
        # The full shutdown has a single deadline, including any outstanding CLI calls.
        error = []
        deadline = time.monotonic() + self.shutdown_timeout
        def shutdown():
            budget = cloud.shutdown_deadline.set(deadline)
            recovery = project.recovery_deadline.set(deadline)
            try:
                self._shutdown(deadline)
            except Exception as failure:
                error.append(failure)
            finally:
                project.recovery_deadline.reset(recovery)
                cloud.shutdown_deadline.reset(budget)

        self.store.stop_requested.set()
        self.closed.set()
        self.wake.set()
        self.sync_wake.set()
        task = threading.Thread(target=shutdown, daemon=True)
        task.start()
        task.join(max(0, deadline-time.monotonic()) + 0.1)
        if task.is_alive():
            raise RuntimeError("Stop unconfirmed. Restart in cloud mode to reconcile pending work.")
        if self.native_operator:
            self.native_operator.close(deadline)
        if error:
            raise error[0]

    def _shutdown(self, deadline):
        local_deadline = min(deadline, time.monotonic()+self.shutdown_timeout/3) if self.store.cloud_enabled else deadline
        try:
            try:
                while True:
                    try:
                        self.power("off")
                        break
                    except sqlite3.Error:
                        if time.monotonic() >= local_deadline:
                            raise
                        time.sleep(min(0.2, max(0, local_deadline-time.monotonic())))
            finally:
                self.thread.join(max(0, deadline-time.monotonic()))
                if self.thread.is_alive():
                    raise RuntimeError("Worker stop unconfirmed")
                if self.store.cloud_enabled:
                    self.reconcile_shutdown(deadline)
                elif self.store.pending_cloud():
                    raise RuntimeError("Cloud stop unconfirmed. Reopen in cloud mode to reconcile.")
        finally:
            if not self.thread.is_alive() and self.linear_lock.acquire(timeout=max(0, deadline-time.monotonic())):
                self.owner.close()
                self.linear_lock.release()
            else:
                def release():
                    self.thread.join()
                    with self.linear_lock:
                        self.owner.close()
                threading.Thread(target=release, daemon=True).start()
                raise RuntimeError("Worker or Linear request still running")

    def reconcile_shutdown(self, deadline):
        while time.monotonic() < deadline:
            try:
                record = self.store.pending_cloud()
                if not record:
                    return
                conclusion = cloud.cancel(record, self.store)
                if time.monotonic() >= deadline:
                    break
                if conclusion:
                    self.store.finish_cloud(record["request"], conclusion)
                    return
            except (sqlite3.Error, OSError, RuntimeError, ValueError, KeyError, TypeError,
                    AttributeError, subprocess.SubprocessError) as error:
                self.fault = str(error)
            time.sleep(max(0, min(2, deadline-time.monotonic())))
        raise RuntimeError("Cloud stop unconfirmed. Restart in cloud mode to reconcile.")

    def request(self, route, payload, principal=None):
        if self.closed.is_set():
            raise ValueError("Runner is shutting down")
        if route == "/power":
            if payload["mode"] != "off" and type(payload.get("generation")) is not int:
                raise ValueError("Missing power generation")
            self.power(payload["mode"], payload.get("generation"))
        elif route == "/worker/acknowledge" and self.factory:
            with self.lock, self.cleanup_lock:
                name = payload["name"]
                target = self.store.worker_target(name)
                if (self.generation is not None or self.stop_in_progress or not self.idle.is_set()
                        or not target or target.get("kind") != "kubernetes" or target.get("uid")):
                    raise Conflict("Check the unresolved Job with the factory Off")
                try:
                    kube.cleanup(name, target, confirm_absent=True)
                except kube.WorkerError as error:
                    raise Conflict(str(error)) from error
                self.store.track_worker(name, False)
                self.fault = None
        elif route == "/story" and (self.factory or self.planner_scope):
            job_id = self.store.file_story(payload["delivery"], payload["repository"], payload["title"], payload["description"])
            if principal is not None:
                self.store.record_job_author(job_id, principal.subject)
        elif route == "/file":
            job_id = self.store.file(payload["task"], ticket=payload.get("ticket"),
                                     revision=payload.get("revision", 1), delivery=payload.get("delivery"),
                                     executor=payload.get("executor", "local"))
            if principal is not None:
                self.store.record_job_author(job_id, principal.subject)
        elif route == "/settings":
            if not self.desktop:
                raise Conflict("Update the factory deployment to change its settings" if self.factory
                               else "Open the local development workspace to save settings")
            values = workspace.validate(payload["settings"])
            if not self.linear_lock.acquire(blocking=False):
                raise Conflict("Wait for the Linear request to finish")
            try:
                with self.lock, self.settings_lock:
                    if self.closed.is_set() or self.stopping or not self.idle.is_set():
                        raise Conflict("Wait until the runner is idle")
                    if self.off_generation != payload["generation"]:
                        raise Conflict("Select Off before saving the workspace")
                    self.off_generation = self.store.save_workspace(values, payload["generation"])
                    self.restart_required = True
                    self.saved_settings = values
                    self.settings_fault = None
                    return self.snapshot(principal=principal)
            finally:
                self.linear_lock.release()
        elif route == "/act":
            if self.stopping:
                raise ValueError("Stop is pending")
            action = payload["action"]
            if action in ("approve", "publish", "continue_draft", "accept_story"):
                policy = self.store.provider_policy()
                auth.enforce_four_eyes(principal, self.store.job_author(payload["id"]), policy["require_four_eyes"])
            current = next((j for j in self.store.snapshot()["jobs"] if j["id"] == payload["id"]), None)
            self.store.act(payload["id"], action, payload["approval"], payload.get("task"))
            if current and current["state"] in ("planning", "building") and action in ("takeover", "interrupt"):
                if not self.idle.wait(15):
                    raise Conflict("Worker shutdown is still pending")
        else:
            raise ValueError("Unknown action")
        self.wake.set()
        return self.snapshot(principal=principal)

    def read_graphify_metadata(self, job_id, revision, run_id):
        unavailable = {"availability": "unavailable"}
        if self.factory or not self.planner_scope:
            return unavailable
        try:
            from planner import graphify_view, timeline, trace
            from planner.__main__ import intake

            job = intake(self.store.path, job_id)
            if job["revision"] != revision or timeline.current_run(self.planner_scope, job) != run_id:
                return unavailable
            with trace.read_connection() as db:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                projection = graphify_view.read(db, self.planner_scope, job, run_id)
            if (projection.get("availability") == "available"
                    and timeline.current_run(self.planner_scope, job) == run_id
                    and intake(self.store.path, job_id) == job):
                return projection
        except Exception:
            # Planner and storage errors can contain private details.
            return unavailable
        return unavailable

    def runs_dashboard(self, jobs=None, events=None, resolved_agents=None):
        if jobs is None or events is None:
            snap = self.store.snapshot()
            jobs, events = snap["jobs"], snap["events"]
        if resolved_agents is None:
            resolved_agents = providers.agent_config(saved=self.store.agent_config())
        planner_runs = []
        if self.planner_scope:
            try:
                planner_runs = dashboard.read_planner_runs(self.planner_scope, jobs)
            except Exception:
                planner_runs = []
        return dashboard.project(jobs, events, planner_runs=planner_runs, agent_config=resolved_agents)

    def readiness(self):
        db_ok = True
        try:
            self.store.snapshot()
        except sqlite3.Error:
            db_ok = False
        saved_agents = self.store.agent_config() if db_ok else {}
        policy = self.store.provider_policy() if db_ok else governance.effective_policy()
        preflight = providers.preflight(saved=saved_agents, policy=policy)
        runner_ok = self.thread.is_alive() and not self.closed.is_set()
        return {
            "ready": db_ok and runner_ok,
            "database": "ok" if db_ok else "unavailable",
            "runner": "ok" if runner_ok else "stopped",
            "providers": preflight,
        }

    def snapshot(self, cursor=None, principal=None):
        with self.settings_lock:
            data = self.store.snapshot(cursor)
            data["settings"] = self.saved_settings
            data["restart_required"] = self.restart_required
            data["overrides"] = self.overrides
            data["fault"] = self.settings_fault or self.fault or self.sync_fault
        saved_agents = self.store.agent_config()
        policy = self.store.provider_policy()
        data["coding_provider"] = providers.coding_provider(saved=saved_agents).name
        data["provider_catalog"] = providers.PROVIDER_CATALOG
        data["agent_config"] = providers.agent_config(saved=saved_agents)
        data["provider_policy"] = policy
        data["provider_preflight"] = providers.preflight(saved=saved_agents, policy=policy)
        if principal is not None:
            data["principal"] = principal.to_dict()
        scope = self.planner_scope
        data["planner_scope"] = scope
        if scope and any(job["executor"] == "repository" for job in data["jobs"]):
            try:
                from planner import timeline

                data["planner_timelines"], data["planner_metrics"], data["planner_current_runs"] = (
                    timeline.snapshot(scope, data["jobs"]))
            except Exception:
                # Keep the local queue usable without exposing database connection details.
                data["planner_error"] = "Planner history unavailable. Check the local database and scope."
        data["runs_dashboard"] = self.runs_dashboard(
            data["jobs"], data["events"] if cursor is None else None, data["agent_config"]
        )
        data["sample"] = fixture.TASK
        data["linear_configured"] = bool(linear.configured_team())
        data["intake_enabled"] = bool(os.environ.get("SAARANG_INTAKE_URL"))
        data["linear_writer"] = bool(linear.writer_mapping())
        data["linear_comments"] = linear.comments_enabled()
        data["repository"] = linear.configured_repository()
        data["publishing_enabled"] = publish.enabled()
        data["runner"] = self.thread.is_alive()
        data["desktop"] = self.desktop
        data["factory"] = self.factory
        if self.factory:
            data["pending_workers"] = self.store.pending_workers()
            data["acknowledge_workers"] = []
            if data["mode"] == "off" and self.idle.is_set() and not self.stop_in_progress:
                for name in data["pending_workers"]:
                    target = self.store.worker_target(name)
                    if target and kube.can_acknowledge(target):
                        data["acknowledge_workers"].append(name)
        if self.stopping or (data["mode"] == "off" and not self.idle.is_set()):
            data["mode"] = "stopping"
        if data["mode"] == "off" and (self.store.pending_cloud() or self.store.pending_workers()):
            data["mode"] = "stopping"
        return data


class Handler(BaseHTTPRequestHandler):
    timeout = 2

    def handle(self):
        # Bound the time spent reading a request even if bytes trickle in.
        def expire():
            try:
                self.connection.shutdown(socket.SHUT_RD)
            except OSError:
                pass
        deadline = threading.Timer(2, expire)
        deadline.start()
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            deadline.cancel()

    def log_message(self, *args):
        pass

    def send_data(self, data, kind="application/json", status=200, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "font-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        for header_name, header_val in (extra_headers or {}).items():
            self.send_header(header_name, header_val)
        self.end_headers()
        self.wfile.write(data)
        started = getattr(self, "_started", None)
        if started is not None:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            telemetry.metrics.observe_http(self.command, self.path, status, elapsed_ms)
            principal = getattr(self, "_principal", None)
            telemetry.log_event(
                "info" if status < 400 else "warn",
                "http_request",
                method=self.command,
                path=urlsplit(self.path).path,
                status=status,
                latency_ms=round(elapsed_ms, 2),
                actor=principal.subject if principal else None,
            )

    def reply(self, value, status=200, extra_headers=None):
        self.send_data(json.dumps(value).encode(), status=status, extra_headers=extra_headers)

    def authenticate(self):
        if self.headers.get("Host") != self.server.host or self.headers.get("Origin") not in (None, self.server.origin):
            telemetry.metrics.inc_auth_failure()
            return None
        principal = auth.authenticate(self.headers, self.server.token)
        if principal is None:
            telemetry.metrics.inc_auth_failure()
        self._principal = principal
        return principal

    def authorized(self):
        return self.authenticate() is not None

    def _check_rate_limit(self):
        limiter = getattr(self.server, "rate_limiter", None)
        if limiter is None:
            return True
        client = self.client_address[0] if self.client_address else "local"
        allowed, _, retry_after = limiter.allow(client)
        if not allowed:
            telemetry.metrics.inc_rate_limited()
            self.reply({"error": "Rate limit exceeded"}, 429, extra_headers={"Retry-After": str(int(retry_after) + 1)})
            return False
        return True

    def do_GET(self):
        self._started = time.monotonic()
        self._principal = None
        path = urlsplit(self.path).path
        if path == "/livez":
            return self.reply({"status": "ok"})
        if path == "/readyz":
            status = self.server.runner.readiness()
            return self.reply(status, status=200 if status["ready"] else 503)
        if self.headers.get("Host") != self.server.host:
            return self.reply({"error": "Wrong host"}, 403)
        if path in ("/favicon.ico", "/favicon.svg"):
            return self.send_data(FAVICON_SVG, "image/svg+xml")
        if path in ASSETS:
            file, kind = ASSETS[path]
            ui_root = Path(__file__).parent / "ui"
            if path == "/" and (ui_root / "astryx" / "index.html").is_file():
                file = "astryx/index.html"
            target = ui_root / file
            if not target.is_file():
                return self.reply({"error": "Not found"}, 404)
            return self.send_data(target.read_bytes(), kind)
        if not self._check_rate_limit():
            return
        principal = self.authenticate()
        if principal is None:
            return self.reply({"error": "Access denied"}, 403)
        if path == "/planner/graph":
            return self.planner_graph()
        if path == "/planner/events" and self.server.runner.planner_scope:
            return self.planner_events()
        if path == "/metrics":
            try:
                dash = self.server.runner.runs_dashboard()
                body = telemetry.metrics.render_prometheus(dash.get("summary")).encode("utf-8")
                return self.send_data(body, kind="text/plain; version=0.0.4")
            except sqlite3.Error:
                return self.reply({"error": "Database unavailable"}, 503)
        if path == "/audit/export":
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            fmt = (params.get("format") or ["json"])[0].lower()
            try:
                limit = int((params.get("limit") or ["500"])[0])
            except ValueError:
                return self.reply({"error": "Invalid limit"}, 400)
            try:
                entries = self.server.runner.store.audit_log(limit=limit)
            except sqlite3.Error:
                return self.reply({"error": "Database unavailable"}, 503)
            if fmt == "csv":
                return self.send_data(
                    governance.format_audit_csv(entries).encode("utf-8"),
                    kind="text/csv",
                    extra_headers={"Content-Disposition": 'attachment; filename="saarang-audit.csv"'},
                )
            return self.reply({"entries": entries, "verified": governance.verify_audit_chain(entries)})
        if path == "/runs/dashboard":
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            try:
                limit = int((params.get("limit") or ["50"])[0])
                offset = int((params.get("offset") or ["0"])[0])
            except ValueError:
                return self.reply({"error": "Invalid pagination parameters"}, 400)
            try:
                projected = self.server.runner.runs_dashboard()
                result = dashboard.filter_and_paginate(
                    projected,
                    status=(params.get("status") or [None])[0],
                    repo=(params.get("repo") or [None])[0],
                    provider=(params.get("provider") or [None])[0],
                    query=(params.get("q") or [None])[0],
                    limit=limit,
                    offset=offset,
                )
                return self.reply(result)
            except sqlite3.Error:
                return self.reply({"error": "Database unavailable"}, 503)
        if path == "/snapshot":
            try:
                return self.reply(self.server.runner.snapshot(self.headers.get("X-Saarang-Cursor"), principal=principal))
            except sqlite3.Error:
                return self.reply({"error": "Database unavailable"}, 503)
        self.reply({"error": "Access denied"}, 403)

    def planner_graph(self):
        unavailable = {"availability": "unavailable"}
        try:
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True,
                              strict_parsing=True, max_num_fields=3)
        except ValueError:
            return self.reply(unavailable)
        if (set(params) != {"job", "revision", "run"} or any(len(v) != 1 for v in params.values())
                or not re.fullmatch(r"[a-f0-9]{64}", params["run"][0])):
            return self.reply(unavailable)
        for key in ("job", "revision"):
            value = params[key][0]
            if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
                return self.reply(unavailable)
        return self.reply(self.server.runner.read_graphify_metadata(
            int(params["job"][0]), int(params["revision"][0]), params["run"][0]))

    def planner_events(self):
        """Authenticated SSE with a reconnect cursor. Never put credentials in the URL."""
        from planner import trace
        from planner.__main__ import intake
        import psycopg

        runner = self.server.runner
        params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        cursor = self.headers.get("Last-Event-ID", "0")
        if (set(params) != {"job", "run"} or any(len(v) != 1 for v in params.values())
                or not re.fullmatch(r"[1-9][0-9]{0,18}", params["job"][0])
                or not re.fullmatch(r"[a-f0-9]{64}", params["run"][0])
                or not re.fullmatch(r"[0-9]{1,19}", cursor) or int(cursor) >= 2**63):
            return self.reply({"error": "Invalid event request"}, 400)
        job_id, run_id, after = int(params["job"][0]), params["run"][0], int(cursor)
        started = False
        try:
            with trace.event_hub.subscribe(run_id, runner.closed) as wait_for_event:
                while not runner.closed.is_set():
                    job = intake(runner.store.path, job_id)
                    with trace.read_connection() as db:
                        db.autocommit = True
                        rows = trace.event_page(db, runner.planner_scope, job, run_id, after)
                    if not started:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        started = True
                        self.wfile.write(b"retry: 1000\n\n")
                    for row in rows:
                        after = row["id"]
                        message = json.dumps(row, separators=(",", ":"))
                        self.wfile.write(f"id: {after}\nevent: {row['phase']}\ndata: {message}\n\n".encode())
                    if not rows:
                        self.wfile.write(b": idle\n\n")
                        self.wfile.flush()
                        wait_for_event(timeout=15.0)
                    else:
                        self.wfile.flush()
        except (PermissionError, ValueError, Conflict):
            if not started:
                self.reply({"error": "Run unavailable"}, 403)
        except (psycopg.Error, sqlite3.Error, KeyError, OSError):
            if not started:
                self.reply({"error": "Event stream unavailable"}, 503)

    def do_POST(self):
        started = time.monotonic()
        self._started = started
        self._principal = None
        sync_epoch = self.server.runner.store.sync_epoch
        if not self._check_rate_limit():
            return
        principal = self.authenticate()
        if principal is None or self.headers.get_content_type() != "application/json":
            return self.reply({"error": "Access denied"}, 403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 32768:
                raise ValueError("Invalid request size")
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("Incomplete request")
            try:
                payload = project.read_json(raw)
            except project.PlanningError as error:
                raise ValueError("Duplicate request fields") from error
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            if self.path == "/planner/control":
                auth.require_permission(principal, "operate_job")
                operator = self.server.runner.native_operator
                if not operator or self.headers.get("Origin") != self.server.origin:
                    return self.reply({"error": "Local operator binding required"}, 403)
                try:
                    return self.reply(operator.action(payload))
                except PermissionError:
                    return self.reply({"error": "Native operator action unavailable"}, 403)
                except ValueError:
                    return self.reply({"error": "Invalid or stale native operator action"}, 409)
                except operator.storage_error:
                    return self.reply({"error": "Native operator storage unavailable"}, 503)
            if self.path == "/agents/config":
                auth.require_permission(principal, "manage_agents")
                runner = self.server.runner
                agents = payload.get("agents")
                if not isinstance(agents, dict):
                    raise ValueError("Provide an agents object")
                runner.store.save_agent_config(agents, actor=principal.subject)
                return self.reply(runner.snapshot(principal=principal))
            if self.path == "/policy/providers":
                auth.require_permission(principal, "manage_policy")
                runner = self.server.runner
                policy_input = payload.get("policy")
                if not isinstance(policy_input, dict):
                    raise ValueError("Provide a policy object")
                runner.store.save_provider_policy(policy_input, actor=principal.subject)
                return self.reply(runner.snapshot(principal=principal))
            if self.path == "/story/patch" and self.server.runner.factory:
                auth.require_permission(principal, "read")
                patch = self.server.runner.store.story_patch(payload["id"], payload["approval"])
                return self.reply({"patch": patch})
            if self.path.startswith("/linear/") and self.server.runner.restart_required:
                raise Conflict("Reopen Saarang to activate the saved workspace")
            if self.path == "/linear/sync":
                auth.require_permission(principal, "linear_write")
                runner = self.server.runner
                if not runner.linear_lock.acquire(blocking=False):
                    raise Conflict("Wait for the current Linear request to finish")
                try:
                    if runner.closed.is_set() or runner.restart_required:
                        raise Conflict("Reopen Saarang before syncing")
                    count = runner.sync_inbox(False, started + 50, sync_epoch)
                finally:
                    runner.linear_lock.release()
                return self.reply({"synced": count, "snapshot": runner.snapshot(principal=principal)})
            if self.path == "/linear/preview":
                auth.require_permission(principal, "read")
                # Keep provider I/O outside the runner lock so Off stays responsive.
                team = linear.configured_team()
                if not team:
                    raise ValueError("Set LINEAR_TEAM_ID before starting Saarang")
                tickets = linear.preview(team)
                return self.reply({"tickets": [{**vars(ticket), "fingerprint": ticket.fingerprint()}
                                               for ticket in tickets]})
            if self.path in ("/linear/comment", "/linear/comment/check", "/linear/comment/absent"):
                auth.require_permission(principal, "linear_write")
                runner = self.server.runner
                if not runner.linear_lock.acquire(blocking=False):
                    raise Conflict("Wait for the current Linear request to finish")
                try:
                    if runner.closed.is_set() or runner.restart_required:
                        raise Conflict("Reopen Saarang before checking the comment")
                    runner.store.linear_comment(payload["id"], payload["approval"],
                                                reconcile=self.path != "/linear/comment",
                                                acknowledge=self.path == "/linear/comment/absent")
                finally:
                    runner.linear_lock.release()
                return self.reply(runner.snapshot(principal=principal))
            if self.path == "/repository/check":
                auth.require_permission(principal, "read")
                runner = self.server.runner
                return self.reply(workspace.check_repository(payload["repository"], lambda: not runner.closed.is_set()))
            if self.path in ("/linear/create", "/linear/recover", "/linear/acknowledge"):
                auth.require_permission(principal, "linear_write")
                runner = self.server.runner
                with runner.linear_lock:
                    if runner.closed.is_set():
                        raise Conflict("Runner is shutting down")
                    if runner.restart_required:
                        raise Conflict("Reopen Saarang to activate the saved workspace")
                    if self.path == "/linear/acknowledge":
                        runner.store.acknowledge_creation(payload["id"])
                        return self.reply({"snapshot": runner.snapshot(principal=principal)})
                    if self.path == "/linear/create":
                        job_id = runner.store.create_linear(payload["id"], payload["title"], payload["description"],
                                                            active=lambda: not runner.closed.is_set() and
                                                            time.monotonic() - started < 45,
                                                            retries=payload.get("retries"))
                        runner.store.record_job_author(job_id, principal.subject)
                    else:
                        job_id = runner.store.recover_creation(payload["id"])
                runner.wake.set()
                return self.reply({"job": job_id, "snapshot": runner.snapshot(principal=principal)})
            if self.path == "/linear/import":
                auth.require_permission(principal, "linear_write")
                repository = linear.configured_repository()
                if not repository or payload.get("repository") != repository:
                    raise Conflict("Check the team repository mapping before importing")
                ticket = linear.read_current(payload.get("id"))
                if not ticket or ticket.fingerprint() != payload.get("fingerprint"):
                    raise Conflict("The issue changed or is no longer eligible. Preview it again.")
                with self.server.runner.linear_lock:
                    runner = self.server.runner
                    if runner.closed.is_set():
                        raise Conflict("Runner is shutting down")
                    if runner.restart_required:
                        raise Conflict("Reopen Saarang to activate the saved workspace")
                    job_id = runner.store.import_linear(ticket, repository)
                    runner.store.record_job_author(job_id, principal.subject)
                    runner.wake.set()
                    return self.reply({"job": job_id, "snapshot": runner.snapshot(principal=principal)})
            if self.path == "/power":
                auth.require_permission(principal, "manage_power")
                if payload.get("mode") == "off":
                    self.server.runner.store.stop_requested.set()
            elif self.path == "/settings":
                auth.require_permission(principal, "manage_settings")
            elif self.path == "/worker/acknowledge":
                auth.require_permission(principal, "manage_settings")
            elif self.path in ("/file", "/story"):
                auth.require_permission(principal, "file_job")
            elif self.path == "/act":
                action = payload.get("action")
                auth.require_permission(principal, auth.ACTION_PERMISSIONS.get(action, "operate_job"))
            if self.path == "/settings":
                # Validation can read a slow cases file. Power controls must remain independent.
                data = self.server.runner.request(self.path, payload, principal=principal)
            elif self.path == "/act" and payload.get("action") in (
                    "approve", "publish", "continue_draft", "confirm_missing", "retire_branch", "refresh_pr", "refresh_ci",
                    "takeover", "interrupt", "accept_story"):
                # Approval may refresh a tracker issue. The store rechecks the digest under its lock.
                data = self.server.runner.request(self.path, payload, principal=principal)
            else:
                with self.server.controls:
                    data = self.server.runner.request(self.path, payload, principal=principal)
        except PermissionError as error:
            telemetry.metrics.inc_auth_failure()
            return self.reply({"error": str(error)}, 403)
        except Conflict as error:
            return self.reply({"error": str(error)}, 409)
        except linear.IntakeError as error:
            return self.reply({"error": str(error)}, 502)
        except (project.PlanningError, publish.PublicationError) as error:
            return self.reply({"error": str(error)}, 409)
        except (OSError, sqlite3.Error, RuntimeError):
            return self.reply({"error": "Local storage unavailable"}, 503)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            return self.reply({"error": str(error)}, 400)
        self.reply(data)


class LoopbackServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer normally performs a reverse DNS lookup, unnecessary for loopback.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


def create_server(path, cloud_enabled=False, desktop=False, *, planner_operator=None):
    server = LoopbackServer(("127.0.0.1", 0), Handler)
    server.controls = threading.Lock()
    server.host = f"127.0.0.1:{server.server_port}"
    server.origin = "http://" + server.host
    server.token = secrets.token_urlsafe(32)
    rate_limit = int(os.getenv("SAARANG_RATE_LIMIT", "0") or "0")
    server.rate_limiter = governance.RateLimiter(limit=rate_limit, window_seconds=60.0) if rate_limit > 0 else None
    try:
        server.runner = Runner(path, cloud_enabled, desktop)
        if planner_operator is not None:
            from planner.local_operator import load_binding

            try:
                server.runner.native_operator = load_binding(planner_operator, server.runner)
                server.runner.native_operator.start()
            except Exception:
                server.runner.close()
                raise ValueError("Cannot load the local native operator binding") from None
    except Exception:
        server.server_close()
        raise
    return server


def serve(path, desktop=False, cloud_enabled=False, open_browser=False, *, planner_operator=None):
    ending = threading.Event()

    def terminate(*_):
        ending.set()

    signal.signal(signal.SIGTERM, terminate)
    options = {"planner_operator": planner_operator} if planner_operator is not None else {}
    with create_server(path, cloud_enabled, desktop, **options) as server:
        try:
            if desktop:
                def watch_parent():
                    sys.stdin.buffer.read()
                    ending.set()
                threading.Thread(target=watch_parent, daemon=True).start()
            url = server.origin + "/#" + server.token
            print(url, flush=True)
            if open_browser:
                import webbrowser
                webbrowser.open(url)
            server.timeout = 0.25
            while not ending.is_set():
                server.handle_request()
        except KeyboardInterrupt:
            pass
        finally:
            server.runner.close()
