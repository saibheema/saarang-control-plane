"""Read-only intake for a single configured Linear team."""
import http.client
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit
from uuid import UUID

QUERY = """
query SaarangIntake($team: String!, $after: String) {
  team(id: $team) {
    id
    issues(first: 50, after: $after, filter: {
      labels: {name: {eq: "saarang"}}, state: {type: {eq: "unstarted"}}
    }) {
      nodes {
        id identifier title description url updatedAt archivedAt
        team { id }
        state { type }
        labels(first: 250) { nodes { name } pageInfo { hasNextPage } }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


class IntakeError(RuntimeError):
    pass


@dataclass(frozen=True)
class Ticket:
    team: str
    id: str
    identifier: str
    title: str
    description: Optional[str]
    url: str
    updated_at: str


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise IntakeError("Unexpected redirect from Linear")


def api_key():
    try:
        key = subprocess.check_output(
            ["/usr/bin/security", "find-generic-password", "-s", "Saarang Linear", "-a", "api", "-w"],
            timeout=5, stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError) as error:
        raise IntakeError("Add a read-only Linear key to macOS Keychain as Saarang Linear") from error
    if not key or len(key) > 1024 or not key.isascii() or not key.isprintable():
        raise IntakeError("Invalid Linear API key")
    return key


def fetch(team, after, key, timeout):
    payload = json.dumps({"query": QUERY, "variables": {"team": team, "after": after}})
    request = urllib.request.Request("https://api.linear.app/graphql", data=payload.encode(),
                                     headers={"Authorization": key, "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
            data = response.read(2**20 + 1)
        if len(data) > 2**20:
            raise IntakeError("Linear response exceeds the preview limit")
        return json.loads(data)
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise IntakeError("Linear request failed. Check connectivity, key and team access.") from error


def parse_ticket(node, team):
    if node["team"]["id"] != team:
        raise IntakeError("Linear returned an issue outside the selected team")
    if node["archivedAt"] is not None or node["state"]["type"] != "unstarted":
        return None
    labels = node["labels"]["nodes"]
    if not isinstance(labels, list):
        raise IntakeError("Invalid Linear labels")
    if not any(label["name"] == "saarang" for label in labels):
        if node["labels"]["pageInfo"]["hasNextPage"] is not False:
            raise IntakeError("Incomplete Linear label list")
        return None
    for key in ("id", "identifier", "title", "updatedAt", "url"):
        if not isinstance(node[key], str) or not node[key].strip():
            raise IntakeError("Missing Linear issue fields")
    url = urlsplit(node["url"])
    if url.scheme != "https" or url.netloc != "linear.app" or "/issue/" not in url.path:
        raise IntakeError("Unexpected Linear issue URL")
    if datetime.fromisoformat(node["updatedAt"].replace("Z", "+00:00")).tzinfo is None:
        raise IntakeError("Invalid Linear timestamp")
    description = node["description"]
    if description is not None and not isinstance(description, str):
        raise IntakeError("Invalid Linear description")
    return Ticket(team, node["id"], node["identifier"], node["title"],
                  description, node["url"], node["updatedAt"])


preview_lock = threading.Lock()


def preview(team):
    """Read the current pages on demand. Linear pagination is not a point-in-time snapshot."""
    if not team or not team.strip():
        raise IntakeError("Specify a Linear team ID")
    if not preview_lock.acquire(blocking=False):
        raise IntakeError("A Linear preview is already running")
    try:
        return run_preview(team)
    finally:
        preview_lock.release()


def run_preview(team):
    """Bound the entire HTTP exchange, including DNS and slowly streamed responses."""
    reader, writer = os.pipe()
    try:
        result = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), team, str(reader)],
                                pass_fds=(reader,), capture_output=True, timeout=27, check=True)
        payload = json.loads(result.stdout)
        if "error" in payload:
            raise IntakeError(payload["error"])
        return [Ticket(**item) for item in payload["tickets"]]
    except subprocess.TimeoutExpired as error:
        raise IntakeError("Linear preview timed out") from error
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        raise IntakeError("Unable to read Linear issues") from error
    finally:
        os.close(reader)
        os.close(writer)


def read_issues(team):
    deadline = time.monotonic() + 25
    key = api_key()
    tickets = {}
    cursors = set()
    cursor = None
    try:
        for _ in range(20):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IntakeError("Linear preview timed out")
            result = fetch(team, cursor, key, min(10, remaining))
            if time.monotonic() >= deadline:
                raise IntakeError("Linear preview timed out")
            if result.get("errors"):
                raise IntakeError("Linear rejected the preview query")
            selected = result["data"]["team"]
            if selected["id"] != team:
                raise IntakeError("Unexpected Linear team")
            issues = selected["issues"]
            if not isinstance(issues["nodes"], list):
                raise IntakeError("Invalid Linear issue list")
            for node in issues["nodes"]:
                ticket = parse_ticket(node, team)
                if ticket and any(value and key in value for value in vars(ticket).values()):
                    raise IntakeError("Linear returned sensitive credential data")
                identifier = node["id"]
                if not isinstance(identifier, str) or not identifier.strip():
                    raise IntakeError("Invalid Linear issue ID")
                if identifier in tickets and ticket != tickets[identifier]:
                    raise IntakeError("Issue changed during preview. Retry.")
                tickets[identifier] = ticket
            page = issues["pageInfo"]
            if page["hasNextPage"] is False:
                return [ticket for ticket in tickets.values() if ticket]
            cursor = page["endCursor"]
            if page["hasNextPage"] is not True or not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise IntakeError("Invalid Linear pagination")
            cursors.add(cursor)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise IntakeError("Invalid Linear response") from error
    raise IntakeError("Too many pages for one preview")


def configured_team():
    try:
        return str(UUID(os.environ.get("LINEAR_TEAM_ID", "").strip()))
    except ValueError:
        return None


def watch_host(descriptor):
    # The write end belongs only to the backend. EOF means the desktop has quit.
    os.read(descriptor, 1)
    os._exit(1)


if __name__ == "__main__":
    threading.Thread(target=watch_host, args=(int(sys.argv[2]),), daemon=True).start()
    try:
        print(json.dumps({"tickets": [vars(ticket) for ticket in read_issues(sys.argv[1])]}))
    except IntakeError as error:
        print(json.dumps({"error": str(error)}))
