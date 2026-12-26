"""Read-only intake for a single configured Linear team."""
import http.client
import json
import os
import stat
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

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
        labels { nodes { name } }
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
    description: str
    url: str
    updated_at: str


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise IntakeError("Unexpected redirect from Linear")


def api_key():
    path = Path.home() / ".saarang" / "linear.key"
    try:
        with path.open() as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise IntakeError("Use a private linear.key file with permissions 0600")
            key = source.read(1024).strip()
    except (OSError, UnicodeError) as error:
        raise IntakeError("Provide a read-only API key in ~/.saarang/linear.key") from error
    if not key:
        raise IntakeError("The Linear key is empty")
    return key


def fetch(team, after):
    key = api_key()
    payload = json.dumps({"query": QUERY, "variables": {"team": team, "after": after}})
    request = urllib.request.Request("https://api.linear.app/graphql", data=payload.encode(),
                                     headers={"Authorization": key, "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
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
        return None
    for key in ("id", "identifier", "title", "updatedAt", "url"):
        if not isinstance(node[key], str) or not node[key].strip():
            raise IntakeError("Missing Linear issue fields")
    url = urlsplit(node["url"])
    if url.scheme != "https" or url.netloc != "linear.app":
        raise IntakeError("Unexpected Linear issue URL")
    description = node["description"]
    if description is not None and not isinstance(description, str):
        raise IntakeError("Invalid Linear description")
    return Ticket(team, node["id"], node["identifier"], node["title"],
                  description or "", node["url"], node["updatedAt"])


def preview(team):
    """Return a complete preview or fail without exposing partial results."""
    if not team or not team.strip():
        raise IntakeError("Specify a Linear team ID")
    tickets = {}
    cursors = set()
    cursor = None
    try:
        for _ in range(20):
            result = fetch(team, cursor)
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
