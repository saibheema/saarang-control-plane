"""Local Compose entry point. The host publishes the UI only on IPv4 loopback."""
import json
import os
import re
import secrets
import signal
import sys
import threading
from pathlib import Path
from urllib.request import Request, urlopen

from .server import Handler, LoopbackServer, Runner

ROOT = Path("/data")
TOKEN = ROOT / "access"


def origin():
    port = int(os.environ.get("SAARANG_PORT", "8765"))
    if not 1 <= port <= 65535:
        raise ValueError("Invalid loopback port")
    return f"http://127.0.0.1:{port}"


def token():
    if not TOKEN.exists():
        fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(32))
    value = TOKEN.read_text()
    if not re.fullmatch("[a-zA-Z0-9_-]{43}", value):
        raise ValueError("Invalid local access token")
    return value


def health():
    request = Request("http://127.0.0.1:8080/snapshot", headers={
        "Host": origin().split("//")[1], "Authorization": "Bearer " + token()})
    with urlopen(request, timeout=3) as response:
        if not json.load(response)["runner"]:
            raise RuntimeError("Runner unavailable")


def serve():
    with LoopbackServer(("0.0.0.0", 8080), Handler) as server:
        server.controls = threading.Lock()
        server.origin = origin()
        server.host = server.origin.split("//")[1]
        server.token = token()
        server.runner = Runner(ROOT / "demo.sqlite", desktop=True)
        ending = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: ending.set())
        try:
            server.timeout = 0.25
            while not ending.is_set():
                server.handle_request()
        finally:
            server.runner.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["url"]:
        print(origin() + "/#" + token())
    elif sys.argv[1:] == ["health"]:
        health()
    elif not sys.argv[1:]:
        serve()
    else:
        raise SystemExit("Choose url or health")
