"""Shared factory API and web UI, also available as an offline local demo."""
from . import runtime
import hashlib
import hmac
import json
import os
import queue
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
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import (
    __version__, adlc_policy, auth, digital_twin, governance, parallel,
    providers, refinery, skill_packs, telemetry, workspaces,
)
from . import cloud, configurables, dashboard, fixture, inbox, kube, linear, project, publish, workspace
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


class LiveEventHub:
    """Thread-safe zero-dependency SSE broadcaster for live ADLC stage logs & updates."""

    def __init__(self, max_queue=64):
        self._lock = threading.Lock()
        self._subscribers = set()
        self._max_queue = max_queue

    def subscribe(self):
        q = queue.Queue(maxsize=self._max_queue)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_name, payload):
        frame = (event_name, json.dumps(payload, separators=(",", ":"), default=str))
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(frame)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(frame)
                except queue.Empty:
                    pass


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
        self.live_hub = LiveEventHub()
        self.adlc_policy = adlc_policy.load_policy()
        self.run_pool = parallel.ParallelRunPool(max_workers=self.adlc_policy.get("max_parallel_runs", 3))
        if os.environ.get("SAARANG_INTAKE_URL"):
            threading.Thread(target=self.poll_inbox, daemon=True).start()
        self.thread = threading.Thread(target=self.work, daemon=True)
        self.thread.start()

    def _post_run_conflict_check(self, job_id=None):
        """After a run advances, scan same-repo parallel runs for branch overlaps."""
        try:
            snap = self.store.snapshot()
            jobs = snap.get("jobs") or []
            targets = [j for j in jobs if job_id is None or j["id"] == job_id][:3]
            for job in targets:
                report = parallel.analyze_branch_conflicts(job, jobs)
                if report["has_conflicts"]:
                    self.live_hub.publish("branch_conflict", report)
        except Exception:
            pass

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
                    # A live repository build journals its own Docker workers. Only
                    # recover abandoned workers after the repository pool is idle.
                    recover = (not self.stopping and not self.run_pool.status()["active_count"]
                               and bool(self.store.pending_workers()))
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
                    self.live_hub.publish("stage_log", {"stage": "pipeline", "message": "Advanced local run"})
                    self._post_run_conflict_check()
                    self.wake.set()
                elif not self.planner_scope:
                    pool_status = self.run_pool.status()
                    if pool_status["available_slots"] > 0:
                        token = self.store.claim(generation, "repository")
                        if token:
                            def _run_parallel(tok):
                                with telemetry.tracer.start_span("adlc.parallel_claim", token=tok[:8]):
                                    self.live_hub.publish("stage_log", {"stage": "worker", "message": f"Claimed worker {tok[:8]}"})
                                    ok = self.store.run_claim(tok)
                                    self._post_run_conflict_check()
                                    self.live_hub.publish("stage_log", {"stage": "worker", "message": f"Completed worker {tok[:8]}"})
                                    if ok:
                                        self.wake.set()
                            if self.run_pool.submit(token, _run_parallel, token) is not None:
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
        self.run_pool.shutdown(wait=False)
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
            self.store.file_story(payload["delivery"], payload["repository"], payload["title"], payload["description"],
                                  author=principal.subject if principal else None)
        elif route == "/file":
            target = {key: payload.get(key) for key in ("repository", "branch", "tier", "directions")}
            repository = linear.configured_repository(payload.get("repository") or "")
            author = principal.subject if principal else None
            indexed = repository and any(
                entry.get("graphify") and entry["repository"].lower() == repository
                for entry in self.store.list_workspaces()
            )
            if indexed:
                if payload.get("executor", "local") != "local":
                    raise Conflict("Indexed repositories require a local repository worker")
                if payload.get("ticket") is not None or payload.get("revision", 1) != 1:
                    raise Conflict("Use a new story for an indexed repository or revise the existing story")
                task = payload["task"].strip()
                title, _, criteria = task.partition("\n")
                title = title.strip()
                description = criteria.strip() if criteria.strip() and len(title) <= 250 else task
                if target["directions"]:
                    description += "\n\nDirections\n" + target["directions"].strip()
                job_id = self.store.file_story(
                    payload.get("delivery", str(uuid.uuid4())), repository, title[:250], description,
                    author=author, target=target,
                )
            else:
                job_id = self.store.file(payload["task"], ticket=payload.get("ticket"),
                                         revision=payload.get("revision", 1), delivery=payload.get("delivery"),
                                         executor=payload.get("executor", "local"), author=author, target=target)
            self.live_hub.publish("stage_log", {
                "job_id": job_id,
                "stage": "intake",
                "message": f"Created Run #{job_id} ({payload.get('repository') or 'Local Sandbox'})",
            })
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
            current = next((j for j in self.store.snapshot()["jobs"] if j["id"] == payload["id"]), None)
            self.store.act_as(principal, payload["id"], action, payload["approval"], payload.get("task"),
                              directions=payload.get("directions"))
            self.live_hub.publish("stage_log", {
                "job_id": payload["id"],
                "stage": "gate",
                "message": f"Action '{action}' applied to Run #{payload['id']}",
            })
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
        data["version"] = __version__
        data["parallel_pool"] = self.run_pool.status()
        data["workspaces"] = self.store.list_workspaces()
        data["playbooks"] = self.store.list_playbooks()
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
        if path == "/configurables":
            runner = self.server.runner
            try:
                return self.reply(configurables.configure(runner.store, runner.planner_scope, principal))
            except PermissionError:
                return self.reply({"error": "Configuration unavailable for this scope"}, 403)
            except (sqlite3.Error, RuntimeError, ImportError, project.PlanningError):
                return self.reply({"error": "Configuration storage unavailable"}, 503)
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
        if path == "/events/stream":
            return self.live_events_stream()
        if path == "/policy/adlc":
            pol = adlc_policy.load_policy()
            return self.reply({
                "version": __version__,
                "policy": pol,
                "tiers": adlc_policy.TIER_PROFILES,
                "available_skills": list(adlc_policy.AVAILABLE_SKILLS),
                "parallel_pool": self.server.runner.run_pool.status(),
            })
        if path == "/analytics":
            snap = self.server.runner.store.snapshot()
            return self.reply({
                "version": __version__,
                "parallel_pool": self.server.runner.run_pool.status(),
                **telemetry.compute_analytics(snap["jobs"], snap["events"]),
            })
        if path == "/workspaces":
            return self.reply({"workspaces": self.server.runner.store.list_workspaces()})
        if path == "/playbooks":
            return self.reply({"playbooks": self.server.runner.store.list_playbooks()})
        if path == "/twins":
            pol = adlc_policy.load_policy()
            return self.reply(digital_twin.validate_twins(pol.get("services") or []))
        if path == "/github/issues":
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            repo = (params.get("repo") or [linear.configured_repository() or ""])[0]
            label = (params.get("label") or [None])[0]
            try:
                issues = workspaces.fetch_github_issues(repo, label=label)
                return self.reply({"repository": repo, "issues": issues})
            except Exception as error:
                return self.reply({"error": str(error)}, 400)
        if path == "/runs/conflicts":
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            snap = self.server.runner.store.snapshot()
            jobs = snap["jobs"]
            raw_id = (params.get("job") or [None])[0]
            if raw_id:
                target = next((j for j in jobs if j["id"] == int(raw_id)), None)
                if not target:
                    return self.reply({"error": "Run not found"}, 404)
                return self.reply(parallel.analyze_branch_conflicts(target, jobs))
            reports = [parallel.analyze_branch_conflicts(j, jobs) for j in jobs]
            return self.reply({"reports": [r for r in reports if r["has_conflicts"]]})
        if path == "/snapshot":
            try:
                return self.reply(self.server.runner.snapshot(self.headers.get("X-Saarang-Cursor"), principal=principal))
            except sqlite3.Error:
                return self.reply({"error": "Database unavailable"}, 503)
        self.reply({"error": "Access denied"}, 403)

    def live_events_stream(self):
        """Authenticated SSE stream emitting live ADLC stage logs, conflicts, and steering events."""
        runner = self.server.runner
        q = runner.live_hub.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"retry: 2000\nevent: ready\ndata: {\"status\":\"connected\"}\n\n")
            self.wfile.flush()
            while not runner.closed.is_set():
                try:
                    event_name, payload = q.get(timeout=15.0)
                    self.wfile.write(f"event: {event_name}\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except OSError:
            pass
        finally:
            runner.live_hub.unsubscribe(q)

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

    def handle_github_webhook(self):
        """Zero-touch GitHub webhook receiver (issues labeled saarang:run, CI failures, PR review comments)."""
        if self.headers.get_content_type() != "application/json":
            return self.reply({"error": "Expected application/json"}, 400)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536:
                raise ValueError("Invalid webhook payload size")
            raw = self.rfile.read(size)
            secret = os.getenv("SAARANG_GITHUB_WEBHOOK_SECRET", "").strip()
            if secret:
                sig = self.headers.get("X-Hub-Signature-256", "")
                expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(sig, expected):
                    telemetry.metrics.inc_auth_failure()
                    return self.reply({"error": "Invalid webhook signature"}, 403)
            else:
                if self.authenticate() is None:
                    return self.reply({"error": "Access denied"}, 403)
            payload = json.loads(raw.decode("utf-8"))
        except Exception as error:
            return self.reply({"error": str(error)}, 400)

        event_type = (self.headers.get("X-GitHub-Event") or payload.get("event") or "").strip().lower()
        runner = self.server.runner
        repo_name = ((payload.get("repository") or {}).get("full_name") or "").strip()

        with telemetry.tracer.start_span("webhook.github", event=event_type, repository=repo_name):
            if event_type == "issues" and payload.get("action") in ("labeled", "opened"):
                issue = payload.get("issue") or {}
                labels = {lbl.get("name", "").lower() for lbl in (issue.get("labels") or [])}
                if not (labels & {"saarang:run", "adlc:run", "saarang"}):
                    return self.reply({"accepted": False, "reason": "No saarang:run label"})
                title = str(issue.get("title") or "").strip()
                body = str(issue.get("body") or "").strip()
                number = issue.get("number")
                task = f"{title}\n\n{body}".strip() if body else title
                ticket = f"GH-{number}" if number else None
                tier = adlc_policy.classify_story(task)["tier"]
                job_id = runner.store.file(task, ticket=ticket, source="github",
                                           target={"repository": repo_name, "tier": tier})
                runner.live_hub.publish("stage_log", {
                    "job_id": job_id, "stage": "webhook",
                    "message": f"Webhook created Run #{job_id} ({ticket}) on {repo_name} [{tier}]",
                })
                runner.wake.set()
                return self.reply({"accepted": True, "action": "created_run", "job_id": job_id, "tier": tier})

            if event_type in ("check_run", "workflow_run"):
                obj = payload.get(event_type) or {}
                conclusion = (obj.get("conclusion") or "").lower()
                if conclusion != "failure":
                    return self.reply({"accepted": False, "reason": f"Ignored conclusion: {conclusion}"})
                job_id = payload.get("job_id")
                if not job_id:
                    snap = runner.store.snapshot()
                    match = next((j for j in snap["jobs"] if j.get("repository") == repo_name and j["state"] in ("draft", "failed")), None)
                    job_id = match["id"] if match else None
                if not job_id:
                    return self.reply({"accepted": False, "reason": "No matching run for CI failure"})
                pol = adlc_policy.load_policy()
                cap = int((pol.get("budgets") or {}).get("max_ci_heal_attempts", 2))
                log_excerpt = f"GitHub {event_type} '{obj.get('name', 'ci')}' failed: {obj.get('html_url', '')}"
                try:
                    runner.store.ci_heal_job(int(job_id), None, log_excerpt, max_attempts=cap)
                    runner.wake.set()
                    return self.reply({"accepted": True, "action": "ci_heal_triggered", "job_id": int(job_id)})
                except Conflict as err:
                    return self.reply({"accepted": False, "reason": str(err)}, 409)

            if event_type == "pull_request_review_comment" and payload.get("action") == "created":
                comment = payload.get("comment") or {}
                body = str(comment.get("body") or "").strip()
                path = str(comment.get("path") or "").strip()
                actor = ((comment.get("user") or {}).get("login") or "reviewer")
                if body:
                    _, saved = runner.store.add_playbook_rule(
                        "pr_review_comment", body, repository=repo_name, scope="repo", file_hint=path, actor=actor,
                    )
                    runner.live_hub.publish("stage_log", {
                        "stage": "playbook", "message": f"Learned PR playbook rule for {repo_name}: {saved['rule'][:80]}",
                    })
                    return self.reply({"accepted": True, "action": "playbook_learned", "rule": saved})

        return self.reply({"accepted": False, "reason": f"Unhandled GitHub event: {event_type}"})

    def do_POST(self):
        started = time.monotonic()
        self._started = started
        self._principal = None
        sync_epoch = self.server.runner.store.sync_epoch
        if not self._check_rate_limit():
            return
        if self.path == "/webhooks/github":
            return self.handle_github_webhook()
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
            if self.path == "/configurables":
                auth.require_permission(principal, "manage_policy")
                runner = self.server.runner
                return self.reply(configurables.configure(runner.store, runner.planner_scope, principal, payload))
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
            if self.path == "/workspaces":
                auth.require_permission(principal, "manage_settings")
                runner = self.server.runner
                with telemetry.tracer.start_span("workspace.save", actor=principal.subject):
                    items = runner.store.save_workspace_entry(payload)
                runner.live_hub.publish("stage_log", {"stage": "platform", "message": f"Registered workspace {payload.get('repository')}"})
                return self.reply({"workspaces": items, "snapshot": runner.snapshot(principal=principal)})
            if self.path == "/workspaces/delete":
                auth.require_permission(principal, "manage_settings")
                runner = self.server.runner
                items = runner.store.delete_workspace_entry(str(payload.get("id") or ""))
                return self.reply({"workspaces": items, "snapshot": runner.snapshot(principal=principal)})
            if self.path == "/github/issues/import":
                auth.require_permission(principal, "file_job")
                runner = self.server.runner
                title = str(payload.get("title") or "").strip()
                body = str(payload.get("body") or "").strip()
                number = payload.get("number")
                task = f"{title}\n\n{body}".strip() if body else title
                ticket = f"GH-{number}" if number else None
                with telemetry.tracer.start_span("github.import_issue", ticket=ticket):
                    runner.store.file(task, ticket=ticket, source="github")
                runner.live_hub.publish("stage_log", {"stage": "intake", "message": f"Imported GitHub issue {ticket or title[:40]}"})
                runner.wake.set()
                return self.reply(runner.snapshot(principal=principal))
            if self.path == "/steer":
                auth.require_permission(principal, "operate_job")
                runner = self.server.runner
                jid = int(payload["id"])
                guidance = str(payload.get("guidance") or "").strip()
                if not guidance:
                    raise ValueError("Provide steering guidance")
                with telemetry.tracer.start_span("adlc.steer", job_id=jid, actor=principal.subject):
                    runner.store.record_run_note(
                        jid, "steered", "operator", "accepted",
                        {"actor": principal.subject, "guidance": guidance[:2000]},
                    )
                runner.live_hub.publish("stage_log", {"job_id": jid, "stage": "steer", "message": f"Operator steered Run #{jid}: {guidance[:120]}"})
                return self.reply(runner.snapshot(principal=principal))
            if self.path == "/consult":
                auth.require_permission(principal, "operate_job")
                runner = self.server.runner
                jid = int(payload["id"])
                question = str(payload.get("question") or "").strip()
                if not question:
                    raise ValueError("Provide a consultation question")
                runtime_check = skill_packs.run_runtime_inspection()
                answer = f"Architect guidance for Run #{jid}: inspect scoped files and verify runtime ({runtime_check['summary']})."
                with telemetry.tracer.start_span("adlc.consult", job_id=jid):
                    runner.store.record_run_note(
                        jid, "consult", "planner", "answered",
                        {"question": question[:1000], "answer": answer, "runtime": runtime_check["details"]},
                    )
                runner.live_hub.publish("stage_log", {"job_id": jid, "stage": "architect", "message": f"Consult answered for Run #{jid}"})
                return self.reply({"answer": answer, "runtime": runtime_check, "snapshot": runner.snapshot(principal=principal)})
            if self.path == "/plan/edit":
                auth.require_permission(principal, "operate_job")
                runner = self.server.runner
                jid = int(payload["id"])
                with telemetry.tracer.start_span("adlc.plan_edit", job_id=jid, actor=principal.subject):
                    runner.store.edit_plan(jid, payload.get("approval"), payload.get("updates") or {})
                runner.live_hub.publish("stage_log", {"job_id": jid, "stage": "plan_gate", "message": f"Plan updated for Run #{jid}"})
                return self.reply(runner.snapshot(principal=principal))
            if self.path == "/diff/comment":
                auth.require_permission(principal, "operate_job")
                runner = self.server.runner
                jid = int(payload["id"])
                file_path = str(payload.get("file") or "").strip()
                line_num = int(payload.get("line") or 0)
                comment_body = str(payload.get("body") or "").strip()
                if not comment_body:
                    raise ValueError("Provide a review comment")
                with telemetry.tracer.start_span("adlc.diff_comment", job_id=jid, file=file_path, line=line_num):
                    runner.store.record_run_note(
                        jid, "diff_comment", "reviewer", "noted",
                        {"actor": principal.subject, "file": file_path, "line": line_num, "body": comment_body[:2000]},
                    )
                    snap = runner.store.snapshot()
                    job_obj = next((j for j in snap["jobs"] if j["id"] == jid), None)
                    if payload.get("learn", True):
                        runner.store.add_playbook_rule(
                            "diff_comment",
                            comment_body,
                            repository=(job_obj or {}).get("repository") or "",
                            scope="repo",
                            file_hint=file_path,
                            actor=principal.subject,
                        )
                runner.live_hub.publish("stage_log", {"job_id": jid, "stage": "code_reviewer", "message": f"Diff comment on {file_path}:{line_num}"})
                return self.reply(runner.snapshot(principal=principal))
            if self.path == "/refinery/run":
                auth.require_permission(principal, "operate_job")
                runner = self.server.runner
                jid = int(payload["id"])
                snap = runner.store.snapshot()
                job = next((j for j in snap["jobs"] if j["id"] == jid), None)
                if not job:
                    raise ValueError(f"Run #{jid} not found")
                with telemetry.tracer.start_span("adlc.refinery", job_id=jid):
                    result = refinery.run_refinery(job, snap["jobs"])
                runner.store.record_run_note(
                    jid, "refinery", "delivery", "passed" if result["clean_merge"] else "waiting",
                    {"status": result["status"], "combined_branch": result.get("combined_branch"), "summary": result["summary"]},
                )
                runner.live_hub.publish("stage_log", {"job_id": jid, "stage": "refinery", "message": result["summary"]})
                return self.reply({**result, "snapshot": runner.snapshot(principal=principal)})
            if self.path == "/twins/validate":
                auth.require_permission(principal, "read")
                services = payload.get("services")
                if services is None:
                    services = adlc_policy.load_policy().get("services") or []
                return self.reply(digital_twin.validate_twins(services, run_id=str(payload.get("run_id") or "preview")))
            if self.path == "/playbooks":
                auth.require_permission(principal, "operate_job")
                runner = self.server.runner
                action = str(payload.get("action") or "add").strip().lower()
                if action == "toggle":
                    items = runner.store.toggle_playbook_rule(str(payload["id"]), bool(payload.get("enabled", True)))
                    return self.reply({"playbooks": items, "snapshot": runner.snapshot(principal=principal)})
                if action == "delete":
                    items = runner.store.delete_playbook_rule(str(payload["id"]))
                    return self.reply({"playbooks": items, "snapshot": runner.snapshot(principal=principal)})
                items, saved = runner.store.add_playbook_rule(
                    str(payload.get("source_kind") or "manual"),
                    str(payload.get("rule") or ""),
                    repository=str(payload.get("repository") or ""),
                    scope=str(payload.get("scope") or "repo"),
                    file_hint=str(payload.get("file_hint") or ""),
                    actor=principal.subject,
                )
                runner.live_hub.publish("stage_log", {"stage": "playbook", "message": f"Saved playbook rule ({saved['scope']})"})
                return self.reply({"rule": saved, "playbooks": items, "snapshot": runner.snapshot(principal=principal)})
            if self.path == "/ci/heal":
                auth.require_permission(principal, "operate_job")
                runner = self.server.runner
                jid = int(payload["id"])
                pol = adlc_policy.load_policy()
                cap = int((pol.get("budgets") or {}).get("max_ci_heal_attempts", 2))
                with telemetry.tracer.start_span("adlc.ci_heal", job_id=jid, max_attempts=cap):
                    runner.store.ci_heal_job(jid, payload.get("approval"), payload.get("failure_log"), max_attempts=cap)
                runner.live_hub.publish("stage_log", {"job_id": jid, "stage": "release", "message": f"Triggered bounded CI self-heal for Run #{jid}"})
                runner.wake.set()
                return self.reply(runner.snapshot(principal=principal))
            if self.path == "/pr/signoff-comment":
                auth.require_permission(principal, "operate_job")
                runner = self.server.runner
                jid = int(payload["id"])
                snap = runner.store.snapshot()
                job = next((j for j in snap["jobs"] if j["id"] == jid), None)
                if not job:
                    raise ValueError(f"Run #{jid} not found")
                proj = runner.runs_dashboard(snap["jobs"], snap["events"])
                run_proj = next((r for r in proj["runs"]
                                 if r.get("job_id") == jid and r.get("revision") == job["revision"]), None)
                if not run_proj:
                    raise Conflict("No sign-off evidence for the current revision")
                conflicts = parallel.analyze_branch_conflicts(job, snap["jobs"])
                markdown = workspaces.format_pr_signoff_markdown(job, run_proj, conflicts)
                posted = False
                if payload.get("post") and job.get("pr"):
                    if run_proj["status"] != "passed":
                        raise Conflict("Cannot post a sign-off without verified checks and approvals")
                    proc = subprocess.run(
                        ["gh", "pr", "comment", str(job["pr"]), "--body", markdown],
                        capture_output=True, text=True, timeout=20,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError((proc.stderr or proc.stdout or "gh pr comment failed").strip())
                    posted = True
                    runner.store.record_run_note(jid, "pr_signoff_posted", "delivery", "passed", {"pr": job["pr"]})
                return self.reply({"job_id": jid, "posted": posted, "has_conflicts": conflicts["has_conflicts"], "markdown": markdown})
            if self.path == "/runs/compare":
                auth.require_permission(principal, "read")
                runner = self.server.runner
                jid = int(payload["id"])
                baseline_spec = payload.get("baseline") or {"provider": "copilot", "model": "gemini-4-neon"}
                challenger_spec = payload.get("challenger") or {"provider": "codex", "model": "gpt-6.1-terra"}
                snap = runner.store.snapshot()
                job = next((j for j in snap["jobs"] if j["id"] == jid), None)
                if not job:
                    raise ValueError(f"Run #{jid} not found")
                proj = runner.runs_dashboard(snap["jobs"], snap["events"])
                run_proj = next((r for r in proj["runs"] if r.get("job_id") == jid), None)
                checks = (run_proj or {}).get("check_summary") or {"passed": 0, "total": 0, "failed": 0}
                tier = adlc_policy.classify_job(job)
                comparison = {
                    "job_id": jid,
                    "ticket": job.get("ticket"),
                    "task": job.get("task"),
                    "tier": tier["tier"],
                    "deterministic_checks": checks,
                    "baseline": {
                        **baseline_spec,
                        "fallback_chain": adlc_policy.fallback_chain(
                            baseline_spec.get("provider", "copilot"), tier["model_size"], baseline_spec.get("model")
                        ),
                        "checks_passed": checks["passed"],
                        "checks_total": checks["total"],
                    },
                    "challenger": {
                        **challenger_spec,
                        "fallback_chain": adlc_policy.fallback_chain(
                            challenger_spec.get("provider", "codex"), tier["model_size"], challenger_spec.get("model")
                        ),
                        "status": "ready_for_replay",
                    },
                }
                runner.store.record_run_note(jid, "compare_run", "benchmark", "recorded", {
                    "baseline": baseline_spec, "challenger": challenger_spec,
                })
                return self.reply(comparison)
            if self.path == "/skills/run":
                auth.require_permission(principal, "operate_job")
                runner = self.server.runner
                skills_list = payload.get("skills") or ["runtime_inspection", "cve_security"]
                jid = payload.get("id")
                diff_text = ""
                if jid is not None:
                    snap = runner.store.snapshot()
                    job = next((j for j in snap["jobs"] if j["id"] == int(jid)), None)
                    if job and not payload.get("skills"):
                        skills_list = list(dict.fromkeys([*skills_list, *job.get("assigned_skills", [])]))
                    diff_text = ((job or {}).get("evidence") or {}).get("diff") or ""
                with telemetry.tracer.start_span("adlc.skills_run", skills=",".join(skills_list)):
                    results = skill_packs.run_declared_skills(skills_list, root=Path.cwd(), diff_text=diff_text)
                return self.reply({"results": results, "all_passed": all(r["passed"] for r in results)})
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
                    "takeover", "interrupt", "accept_story", "release_story"):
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
