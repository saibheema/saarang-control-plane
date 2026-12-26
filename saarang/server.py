"""Single-user desktop bridge. The Mac starts this process and owns its lifetime."""
import fcntl
import json
import secrets
import signal
import socket
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import cloud, fixture
from .store import Store

ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/app.css": ("app.css", "text/css")}


class Runner:
    def __init__(self, path, cloud_enabled=False):
        self.store = Store(path, cloud_enabled)
        self.owner = self.store.path.with_suffix(".runner.lock").open("a")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.owner.close()
            raise RuntimeError("Saarang is already running for this database")
        self.store.power("off")
        self.wait_worker()
        self.generation = None
        self.fault = None
        self.stopping = False
        self.wake = threading.Event()
        self.closed = threading.Event()
        self.idle = threading.Event()
        self.idle.set()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self.work)
        self.thread.start()

    def work(self):
        while not self.closed.is_set():
            self.wake.wait(1)
            self.wake.clear()
            try:
                record = self.store.pending_cloud()
                if record and self.store.cloud_enabled:
                    if cloud.cancel(record):
                        self.store.finish_cloud(record["request"], "confirmed stopped")
                    else:
                        self.closed.wait(2)
                    continue
                with self.lock:
                    generation = self.generation
                    if self.stopping:
                        self.store.power("off")
                        self.wait_worker()
                        self.stopping = False
                    if generation is None or not self.store.heartbeat(generation):
                        continue
                    self.idle.clear()
                self.fault = None
                if fixture.advance(self.store, generation):
                    self.wake.set()
            except (sqlite3.Error, OSError, RuntimeError, ValueError, KeyError) as error:
                self.fault = str(error)
            finally:
                self.idle.set()

    def power(self, mode, expected=None):
        with self.lock:
            if mode == "off":
                self.generation = None
                self.stopping = True
                self.store.stop_requested.set()
            elif self.stopping:
                raise ValueError("Stop is pending")
            self.generation = self.store.power(mode, expected) if expected is not None else self.store.power(mode)
        if mode == "off":
            self.idle.wait()
            self.wait_worker()
            self.stopping = False
        self.wake.set()

    def wait_worker(self):
        path = self.store.path.with_name(self.store.path.name + ".worker.lock")
        deadline = time.monotonic() + 12
        with path.open("a") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise RuntimeError("Previous worker is still running")
                    time.sleep(0.05)

    def close(self):
        try:
            self.power("off")
        finally:
            self.closed.set()
            self.wake.set()
            self.thread.join()
            self.owner.close()

    def request(self, route, payload):
        if route == "/power":
            if payload["mode"] != "off" and type(payload.get("generation")) is not int:
                raise ValueError("Missing power generation")
            self.power(payload["mode"], payload.get("generation"))
        elif route == "/file":
            self.store.file(payload["task"], ticket=payload.get("ticket"),
                            revision=payload.get("revision", 1), delivery=payload.get("delivery"),
                            executor=payload.get("executor", "local"))
        elif route == "/act":
            if self.stopping:
                raise ValueError("Stop is pending")
            current = next((j for j in self.store.snapshot()["jobs"] if j["id"] == payload["id"]), None)
            self.store.act(payload["id"], payload["action"], payload["approval"], payload.get("task"))
            if current and current["state"] in ("planning", "building") and payload["action"] in ("takeover", "interrupt"):
                self.idle.wait()
        else:
            raise ValueError("Unknown action")
        self.wake.set()
        return self.snapshot()

    def snapshot(self):
        data = self.store.snapshot()
        data["sample"] = fixture.TASK
        data["runner"] = self.thread.is_alive()
        data["fault"] = self.fault
        if self.stopping or (data["mode"] == "off" and not self.idle.is_set()):
            data["mode"] = "stopping"
        if data["mode"] == "off" and self.store.pending_cloud():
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

    def send_data(self, data, kind="application/json", status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def reply(self, value, status=200):
        self.send_data(json.dumps(value).encode(), status=status)

    def authorized(self):
        return (self.headers.get("Host") == self.server.host
                and self.headers.get("Origin") in (None, self.server.origin)
                and secrets.compare_digest(self.headers.get("Authorization", "").encode(),
                                           ("Bearer " + self.server.token).encode()))

    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            return self.reply({"error": "Wrong host"}, 403)
        path = urlsplit(self.path).path
        if path in ASSETS:
            file, kind = ASSETS[path]
            data = (Path(__file__).parent / "ui" / file).read_bytes()
            return self.send_data(data, kind)
        if path == "/snapshot" and self.authorized():
            try:
                return self.reply(self.server.runner.snapshot())
            except sqlite3.Error:
                return self.reply({"error": "Database unavailable"}, 503)
        self.reply({"error": "Access denied"}, 403)

    def do_POST(self):
        if not self.authorized() or self.headers.get_content_type() != "application/json":
            return self.reply({"error": "Access denied"}, 403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 32768:
                raise ValueError("Invalid request size")
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("Incomplete request")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            with self.server.controls:
                data = self.server.runner.request(self.path, payload)
        except (OSError, sqlite3.Error, RuntimeError):
            return self.reply({"error": "Local storage unavailable"}, 503)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            return self.reply({"error": str(error)}, 400)
        self.reply(data)


def create_server(path, cloud_enabled=False):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.controls = threading.Lock()
    server.host = f"127.0.0.1:{server.server_port}"
    server.origin = "http://" + server.host
    server.token = secrets.token_urlsafe(32)
    try:
        server.runner = Runner(path, cloud_enabled)
    except Exception:
        server.server_close()
        raise
    return server


def serve(path, desktop=False, cloud_enabled=False):
    ending = threading.Event()

    def terminate(*_):
        ending.set()

    signal.signal(signal.SIGTERM, terminate)
    with create_server(path, cloud_enabled) as server:
        try:
            if desktop:
                def watch_parent():
                    sys.stdin.buffer.read()
                    ending.set()
                threading.Thread(target=watch_parent, daemon=True).start()
            print(server.origin + "/#" + server.token, flush=True)
            server.timeout = 0.25
            while not ending.is_set():
                server.handle_request()
        except KeyboardInterrupt:
            pass
        finally:
            server.runner.close()
