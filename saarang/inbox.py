"""Read signed notification hints from the control plane and recheck Linear locally."""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

if __name__ != "__main__":
    from . import linear, project
    from .store import Conflict


def endpoint():
    url = os.environ.get("SAARANG_INTAKE_URL", "").rstrip("/")
    parsed = urlsplit(url)
    if (parsed.path or "?" in url or "#" in url or parsed.netloc.endswith(":")
            or parsed.username is not None or parsed.password is not None
            or not parsed.hostname or parsed.port == 0 or (parsed.scheme != "https" and
                                       (parsed.scheme, parsed.hostname) != ("http", "127.0.0.1"))):
        raise ValueError("Set the HTTPS intake service origin")
    return url


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("Unexpected intake redirect")


def exchange(item):
    origin = endpoint()
    path = os.environ.get("SAARANG_INTAKE_TOKEN_FILE")
    if path:
        token = Path(path).read_text().strip()
    elif sys.platform != "darwin":
        raise OSError("Configure the credential file for this host")
    else:
        token = subprocess.check_output(
            ["/usr/bin/security", "find-generic-password", "-s", "Saarang Intake", "-a", "device", "-w"],
            timeout=5, stderr=subprocess.DEVNULL, text=True).strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", token):
        raise ValueError("Invalid device token")
    ack = item and "receipt" in item
    path = "/v1/inbox/ack" if ack else "/v1/inbox"
    if item and not ack:
        path += "?after=" + str(UUID(item["after"]))
    request = urllib.request.Request(origin + path, data=json.dumps(item).encode() if ack else None,
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=5) as response:
        if response.status != (204 if ack else 200):
            raise ValueError("Unexpected intake response")
        data = response.read(32769)
    if len(data) > 32768 or token.encode() in data:
        raise ValueError("Invalid intake response")
    return data


def request(active, item=None):
    result = project.run([sys.executable, "-I", str(Path(__file__).resolve())], active, 12,
                         payload=json.dumps(item))
    if result.returncode:
        raise linear.IntakeError("Check the intake service and Saarang Intake device token in Keychain")
    if not item or "after" in item:
        return project.read_json(result.stdout)


def acknowledge(store, active, guard, origin, team, repository):
    """Retry saved receipts before the next preview, including after a Mac restart."""
    with store.transaction() as db:
        store.check_sync(db, guard)
        items = db.execute("""SELECT issue,receipt FROM inbox_acknowledgements
                              WHERE origin=? AND team=? AND repository=? ORDER BY rowid""",
                           (origin, team, repository)).fetchall()
    failed = set()
    for item in items:
        project.require_active(active)
        try:
            request(active, dict(item))
        except (linear.IntakeError, project.PlanningError):
            failed.add(item["receipt"])
            continue
        with store.transaction() as db:
            store.check_sync(db, guard)
            db.execute("""DELETE FROM inbox_acknowledgements
                          WHERE origin=? AND team=? AND repository=? AND issue=? AND receipt=?""",
                       (origin, team, repository, item["issue"], item["receipt"]))
    return failed


def sync(store, active, guard):
    origin = endpoint()
    team, repository = linear.configured_team(), linear.configured_repository()
    if not team or not repository:
        raise ValueError("Select the Linear team and repository before syncing")
    acknowledge(store, active, guard, origin, team, repository)
    receipts = {}
    cursor = None
    for _ in range(20):
        batch = request(active, {"after": cursor} if cursor else None)
        if batch["team"] != team or batch["repository"] != repository:
            raise ValueError("The intake service uses a different team or repository")
        items = batch["items"]
        if not isinstance(items, list) or len(items) > 50:
            raise ValueError("Invalid intake batch")
        for item in items:
            issue, receipt = item["issue"], item["receipt"]
            if (set(item) != {"issue", "receipt"} or (cursor and issue <= cursor)
                    or str(UUID(issue)) != issue or str(UUID(receipt)) != receipt):
                raise ValueError("Invalid intake receipt")
            receipts[issue] = item
            cursor = issue
        if len(items) < 50:
            break
    # Snapshot known work first, so a concurrent new import is never held based on an older preview.
    previous = store.linear_queue(team, repository)
    tickets = {ticket.id: ticket for ticket in linear.run_preview(team, active=active)}
    synced = skipped = 0
    incomplete = False
    for issue in dict.fromkeys([*tickets, *receipts, *previous]):
        if guard[1] - time.monotonic() < 15:
            incomplete = True
            break
        project.require_active(active)
        ticket = tickets.get(issue)
        receipt = (origin, receipts[issue]["receipt"]) if issue in receipts else None
        try:
            if not ticket:
                ticket = linear.read_current(issue, active)
            if ticket:
                store.import_linear(ticket, repository, sync_guard=guard, receipt=receipt)
                synced += 1
            else:
                store.hold_ineligible(team, repository, issue, sync_guard=guard, receipt=receipt,
                                      expected_revision=previous.get(issue, 0))
        except (Conflict, ValueError, linear.IntakeError):
            skipped += 1
            continue
    failed = acknowledge(store, active, guard, origin, team, repository)
    if failed:
        raise linear.IntakeError(f"{len(failed)} inbox acknowledgements need a retry.")
    if incomplete:
        raise Conflict("The inbox was partially synced. Retry to process the remaining issues.")
    if skipped:
        raise Conflict(f"{skipped} Linear issues need review. Check their repository or pending publication.")
    return synced


if __name__ == "__main__":
    sys.stdout.buffer.write(exchange(json.load(sys.stdin)))
