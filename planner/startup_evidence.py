"""Candidate-bound, host-issued proof of application startup and behavior."""
from contextlib import contextmanager
import json
from http.client import HTTPConnection
import select
import subprocess
import sys
from urllib.parse import urlsplit

from . import policy


def receipt(requirement, identity, observed):
    """Only the runner's finite observations are evidence, never a model assertion."""
    return {"kind": "application_startup", "requirement": requirement,
            "identity": identity, "observed": observed}


def verify(evidence, requirement, identity):
    expected = receipt(requirement, identity, requirement["expected"])
    if policy.digest(evidence) != policy.digest(expected):
        raise PermissionError("Missing or mismatched application startup evidence")


@contextmanager
def launch(command, env):
    """Run a host-selected entrypoint and accept only its actual loopback address."""
    with subprocess.Popen([sys.executable, *command], env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as app:
        try:
            if not select.select([app.stdout], [], [], 8)[0]:
                raise TimeoutError("Application did not publish its loopback address")
            address = urlsplit(app.stdout.readline(256).strip())
            if address.scheme != "http" or address.hostname != "127.0.0.1" or not address.port or not address.fragment:
                raise ValueError("Startup returned no local application address")
            yield address
        finally:
            app.terminate()
            try:
                app.wait(timeout=5)
            except subprocess.TimeoutExpired:
                app.kill()


def get(port, target, token):
    conn = HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        conn.request("GET", target, headers={"Authorization": "Bearer " + token})
        response = conn.getresponse()
        raw = response.read(8193)
        if len(raw) > 8192:
            raise ValueError("Startup response exceeds its fixture")
        return response.status, json.loads(raw)
    finally:
        conn.close()
