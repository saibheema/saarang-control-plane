"""Container entry point. Browser connections never own the runner lifetime."""
import os
import re
import signal
import threading
from pathlib import Path
from urllib.parse import urlsplit

from .server import Handler, LoopbackServer, Runner


class FactoryHandler(Handler):
    def do_GET(self):
        if self.path == "/healthz":
            return self.send_data(b"ready" if self.server.runner.thread.is_alive() else b"stopped",
                                  "text/plain", 200 if self.server.runner.thread.is_alive() else 503)
        super().do_GET()


def create_factory(env):
    origin = env["SAARANG_ORIGIN"].rstrip("/")
    parsed = urlsplit(origin)
    if (not parsed.hostname or parsed.path or parsed.username is not None or parsed.password is not None
            or "?" in origin or "#" in origin or parsed.netloc.endswith(":") or parsed.port == 0
            or (parsed.scheme != "https" and (parsed.scheme, parsed.hostname) != ("http", "127.0.0.1"))):
        raise ValueError("Set an HTTPS factory origin or a loopback port-forward")
    port = parsed.port
    authority = parsed.hostname.lower()
    if ":" in authority:
        authority = "[" + authority + "]"
    if port and port != (443 if parsed.scheme == "https" else 80):
        authority += ":" + str(port)
    origin = parsed.scheme + "://" + authority
    token = Path(env["SAARANG_TOKEN_FILE"]).read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("Set a random factory access token")
    server = LoopbackServer(("0.0.0.0", int(env.get("PORT", "8080"))), FactoryHandler)
    server.daemon_threads = False
    server.controls = threading.Lock()
    server.origin = origin
    server.host = authority
    server.token = token
    try:
        server.runner = Runner(Path(env["SAARANG_DATA_DIR"]) / "factory.sqlite", factory=True)
    except Exception:
        server.server_close()
        raise
    return server


def main():
    ending = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: ending.set())
    with create_factory(os.environ) as server:
        try:
            server.timeout = 0.25
            while not ending.is_set():
                server.handle_request()
        finally:
            server.runner.store.stop_requested.set()
            server.server_close()
            server.runner.close()


if __name__ == "__main__":
    main()
