"""Linear intake and opt-in issue creation for a single configured team."""
import http.client
import json
import os
import re
import hashlib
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
if __package__:
    from . import runtime
else:
    # The isolated helper runs with -I and has no package search path.
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import runtime
    sys.path.pop(0)


FIELDS = """
    id identifier title description url updatedAt archivedAt
    team { id }
    state { id type }
    labels(first: 250) { nodes { id name } pageInfo { hasNextPage } }
"""
QUERY = """
query SaarangIntake($team: String!, $after: String) {
  team(id: $team) {
    id
    issues(first: 50, after: $after, filter: {
      labels: {name: {eq: "saarang"}}, state: {type: {eq: "unstarted"}}
    }) {
      nodes { """ + FIELDS + """ }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
ISSUE_QUERY = """
query SaarangIssue($id: String!) {
  issue(id: $id) { """ + FIELDS + """ }
}
"""
ABSENCE_QUERY = """
query SaarangCreationCheck($team: String!, $id: ID!) {
  team(id: $team) {
    id
    issues(first: 2, includeArchived: true, filter: {id: {eq: $id}}) {
      nodes { id }
      pageInfo { hasNextPage }
    }
  }
}
"""
MAPPING_QUERY = """
query SaarangMapping($state: String!, $label: String!) {
  workflowState(id: $state) { id type team { id } }
  issueLabel(id: $label) { id name team { id } }
}
"""
CREATE_QUERY = """
mutation SaarangCreate($input: IssueCreateInput!) {
  issueCreate(input: $input) { success issue { """ + FIELDS + """ } }
}
"""
COMMENT_QUERY = """
mutation SaarangVerification($input: CommentCreateInput!) {
  commentCreate(input: $input) { success comment { id body issue { id team { id } } } }
}
"""
COMMENT_LOOKUP = """
query SaarangVerificationLookup($issue: String!, $id: ID!) {
  issue(id: $issue) {
    id team { id }
    comments(first: 2, filter: {id: {eq: $id}}) {
      nodes { id body issue { id team { id } } }
      pageInfo { hasNextPage }
    }
  }
}
"""


class IntakeError(RuntimeError):
    pass


class PreflightError(IntakeError):
    """The writer stopped before attempting a mutation."""


def read_json(data):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate Linear response fields")
        return result
    return json.loads(data, object_pairs_hook=unique)


@dataclass(frozen=True)
class Ticket:
    team: str
    id: str
    identifier: str
    title: str
    description: Optional[str]
    url: str
    updated_at: str
    state_id: Optional[str] = None
    label_id: Optional[str] = None

    def fingerprint(self):
        return hashlib.sha256(json.dumps(vars(self), sort_keys=True).encode()).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise IntakeError("Unexpected redirect from Linear")


def api_key(writer=False):
    service = "Saarang Linear Writer" if writer else "Saarang Linear"
    path = os.environ.get("SAARANG_LINEAR_WRITE_FILE" if writer else "SAARANG_LINEAR_READ_FILE")
    try:
        if path:
            key = Path(path).read_text().strip()
        elif sys.platform != "darwin":
            raise OSError("Configure the credential file for this host")
        else:
            key = subprocess.check_output(
                ["/usr/bin/security", "find-generic-password", "-s", service, "-a", "api", "-w"],
                timeout=5, stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError) as error:
        raise IntakeError("Configure a Linear key file or use macOS Keychain as " + service) from error
    if not key or len(key) > 1024 or not key.isascii() or not key.isprintable():
        raise IntakeError("Invalid Linear API key")
    return key


def fetch(team, after, key, timeout, issue_id=None):
    variables = {"id": issue_id} if issue_id else {"team": team, "after": after}
    return graphql(ISSUE_QUERY if issue_id else QUERY, variables, key, timeout)


def graphql(query, variables, key, timeout):
    payload = json.dumps({"query": query, "variables": variables})
    request = urllib.request.Request("https://api.linear.app/graphql", data=payload.encode(),
                                     headers={"Authorization": key, "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
            data = response.read(2**20 + 1)
        if len(data) > 2**20:
            raise IntakeError("Linear response exceeds the preview limit")
        return read_json(data)
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise IntakeError("Linear request failed. Check connectivity, key and team access.") from error


def comments_enabled():
    return os.environ.get("SAARANG_LINEAR_COMMENTS") == "1" and bool(configured_team())


def comment_lookup(team, issue, identifier):
    """Run the read-only lookup under the same host lifetime guard as issue reads."""
    reader, writer = os.pipe()
    try:
        with runtime.inherit(reader) as (descriptor, options):
            command = [sys.executable, "-I", str(Path(__file__).resolve()), team, descriptor, "--comment-lookup"]
            result = subprocess.run(command, input=json.dumps([issue, identifier]).encode(), **options,
                                    capture_output=True, timeout=10, check=True)
        return read_json(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise IntakeError("Linear comment lookup failed. Check the issue before taking another action.") from error
    finally:
        os.close(reader)
        os.close(writer)


def verification_comment(ticket, identifier, body, *, reconcile, authorize=None, allow_absent=False):
    """Check a reserved ID or request a single authorized write."""
    if ticket.team != configured_team():
        raise IntakeError("Check the original Linear team")
    if reconcile:
        result = comment_lookup(ticket.team, ticket.id, identifier)
    else:
        if not comments_enabled():
            raise IntakeError("Enable Linear verification comments")
        fields = {"id": identifier, "issueId": ticket.id, "body": body}
        result = run_writer(ticket.team, "--comment", fields, authorize)
    try:
        if reconcile:
            issue = result["data"]["issue"]
            comments = issue["comments"]
            if ("errors" in result or issue["id"] != ticket.id or issue["team"]["id"] != ticket.team
                    or comments["pageInfo"]["hasNextPage"] is not False or not isinstance(comments["nodes"], list)):
                raise IntakeError("Comment unconfirmed. Check the issue in Linear.")
            if not comments["nodes"] and allow_absent:
                return False
            if len(comments["nodes"]) != 1:
                raise IntakeError("Comment unconfirmed. Check the issue in Linear.")
            comment = comments["nodes"][0]
        else:
            created = result["data"]["commentCreate"]
            if created["success"] is not True:
                raise IntakeError("Comment creation unconfirmed")
            comment = created["comment"]
        if ("errors" in result or comment["id"] != identifier or comment["body"] != body
                or comment["issue"]["id"] != ticket.id or comment["issue"]["team"]["id"] != ticket.team):
            raise IntakeError("The Linear comment does not match the approved summary")
        return True
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise IntakeError("Comment unconfirmed. Check the issue in Linear.") from error


def parse_ticket(node, team):
    if node["team"]["id"] != team:
        raise IntakeError("Linear returned an issue outside the selected team")
    if node["archivedAt"] is not None or node["state"]["type"] != "unstarted":
        return None
    labels = node["labels"]["nodes"]
    if not isinstance(labels, list):
        raise IntakeError("Invalid Linear labels")
    if node["labels"].get("pageInfo", {}).get("hasNextPage") is not False:
        raise IntakeError("Incomplete Linear label list")
    matching = [label for label in labels if label["name"] == "saarang"]
    if not matching:
        return None
    for key in ("id", "identifier", "title", "updatedAt", "url"):
        if not isinstance(node[key], str) or not node[key].strip():
            raise IntakeError("Missing Linear issue fields")
    url = urlsplit(node["url"])
    if (url.scheme != "https" or url.netloc != "linear.app"
            or url.path.partition("/issue/")[2].split("/")[0] != node["identifier"]):
        raise IntakeError("Unexpected Linear issue URL")
    if datetime.fromisoformat(node["updatedAt"].replace("Z", "+00:00")).tzinfo is None:
        raise IntakeError("Invalid Linear timestamp")
    description = node["description"]
    if description is not None and not isinstance(description, str):
        raise IntakeError("Invalid Linear description")
    if len(matching) != 1:
        raise IntakeError("Ambiguous Saarang labels")
    return Ticket(team, node["id"], node["identifier"], node["title"],
                  description, node["url"], node["updatedAt"], node["state"].get("id"), matching[0].get("id"))


preview_lock = threading.Lock()


def preview(team, issue_id=None):
    """Read the current pages on demand. Linear pagination is not a point-in-time snapshot."""
    if not team or not team.strip():
        raise IntakeError("Specify a Linear team ID")
    if not preview_lock.acquire(blocking=False):
        raise IntakeError("A Linear preview is already running")
    try:
        return run_preview(team, issue_id) if issue_id else run_preview(team)
    finally:
        preview_lock.release()


def run_preview(team, issue_id=None, active=None, absence=False):
    """Bound the entire HTTP exchange, including DNS and slowly streamed responses."""
    reader, writer = os.pipe()
    try:
        with runtime.inherit(reader) as (descriptor, options):
            command = [sys.executable, "-I", str(Path(__file__).resolve()), team, descriptor]
            if issue_id:
                command.append(issue_id)
            if absence:
                command.append("--absence")
            if active is None:
                result = subprocess.run(command, **options, capture_output=True, timeout=27, check=True)
                output = result.stdout
            else:
                deadline = time.monotonic() + 27
                with subprocess.Popen(command, **options, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL) as process:
                    try:
                        while active():
                            if time.monotonic() >= deadline:
                                raise IntakeError("Linear refresh timed out")
                            try:
                                output, _ = process.communicate(timeout=0.25)
                                break
                            except subprocess.TimeoutExpired:
                                continue
                        else:
                            raise IntakeError("Linear refresh cancelled")
                        if process.returncode:
                            raise IntakeError("Linear refresh failed")
                    finally:
                        if process.poll() is None:
                            process.kill()
            payload = read_json(output)
            if "error" in payload:
                raise IntakeError(payload["error"])
            if absence:
                return payload["absent"] is True
            return [Ticket(**item) for item in payload["tickets"]]
    except subprocess.TimeoutExpired as error:
        raise IntakeError("Linear preview timed out") from error
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        raise IntakeError("Unable to read Linear issues") from error
    finally:
        os.close(reader)
        os.close(writer)


def check_absence(team, issue_id):
    """Check the exact UUID including archived and ineligible issues, using the reader key."""
    try:
        result = graphql(ABSENCE_QUERY, {"team": team, "id": issue_id}, api_key(), 10)
        selected = result["data"]["team"]
        issues = selected["issues"]
        if ("errors" in result or selected["id"] != team or not isinstance(issues["nodes"], list)
                or issues["pageInfo"]["hasNextPage"] is not False):
            raise IntakeError("Unable to verify Linear issue absence")
        return not issues["nodes"]
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise IntakeError("Unable to verify Linear issue absence") from error


def read_issues(team, issue_id=None):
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
            result = fetch(team, cursor, key, min(10, remaining), issue_id)
            if time.monotonic() >= deadline:
                raise IntakeError("Linear preview timed out")
            if "errors" in result:
                raise IntakeError("Linear rejected the preview query")
            if issue_id:
                issue = result["data"]["issue"]
                if issue is None:
                    return []
                if issue["id"] != issue_id:
                    raise IntakeError("Unexpected Linear issue")
                if issue["team"]["id"] != team:
                    return []
                issues = {"nodes": [issue], "pageInfo": {"hasNextPage": False}}
            else:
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


def configured_team(value=None):
    try:
        return str(UUID((os.environ.get("LINEAR_TEAM_ID", "") if value is None else value).strip()))
    except ValueError:
        return None


def configured_repository(value=None):
    name = (os.environ.get("SAARANG_REPOSITORY", "") if value is None else value).strip()
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,99}", name):
        return name.lower()
    return None


def writer_mapping():
    if os.environ.get("SAARANG_LINEAR_WRITE") != "1" or not configured_team() or not configured_repository():
        return None
    try:
        return {"state": str(UUID(os.environ.get("LINEAR_STATE_ID", ""))),
                "label": str(UUID(os.environ.get("LINEAR_LABEL_ID", "")))}
    except ValueError:
        return None


def create_issue(team, authorize):
    mapping = writer_mapping()
    if not mapping or team != configured_team():
        raise PreflightError("Configure the Linear team, label and unstarted state")
    try:
        key = api_key(writer=True)
        result = graphql(MAPPING_QUERY, mapping, key, 5)
        state, label = result["data"]["workflowState"], result["data"]["issueLabel"]
        if ("errors" in result or state["id"] != mapping["state"] or state["team"]["id"] != team
                or state["type"] != "unstarted" or label["id"] != mapping["label"]
                or label["name"] != "saarang" or (label["team"] is not None and label["team"]["id"] != team)):
            raise PreflightError("Check the configured Linear label and unstarted state")
    except IntakeError as error:
        raise PreflightError(str(error)) from error
    except (KeyError, ValueError, TypeError, AttributeError) as error:
        raise PreflightError("Invalid Linear team, label or state mapping") from error
    issue_id, title, description = authorize()
    fields = {"teamId": team, "id": issue_id, "title": title, "description": description,
              "stateId": mapping["state"], "labelIds": [mapping["label"]]}
    try:
        result = graphql(CREATE_QUERY, {"input": fields}, key, 8)
        created = result["data"]["issueCreate"]
        if "errors" in result or created["success"] is not True:
            raise IntakeError("Issue creation unconfirmed")
        ticket = parse_ticket(created["issue"], team)
        if (not ticket or ticket.id != issue_id or ticket.title != title or ticket.description != description
                or ticket.state_id != mapping["state"] or ticket.label_id != mapping["label"]):
            raise IntakeError("Check the newly created issue in Linear")
        if any(value and key in value for value in vars(ticket).values()):
            raise IntakeError("Linear returned sensitive credential data")
        return ticket
    except (KeyError, ValueError, TypeError, AttributeError) as error:
        raise IntakeError("Issue creation unconfirmed") from error


def write_issue(team, issue_id, title, description, authorize):
    payload = run_writer(team, "--create", [issue_id, title, description], authorize)
    try:
        return Ticket(**payload["ticket"]) if payload is not None else None
    except (KeyError, TypeError) as error:
        raise IntakeError("Creation unconfirmed. Check the issue before retrying.") from error


def run_writer(team, operation, fields, authorize):
    """The child waits for a durable grant after credential and provider preflight."""
    granting = granted = False
    try:
        reader, writer = os.pipe()
    except OSError as error:
        raise PreflightError("Unable to start the Linear writer") from error
    try:
        try:
            with runtime.inherit(reader) as (descriptor, options):
                command = [sys.executable, "-I", str(Path(__file__).resolve()), team, descriptor, operation]
                process = subprocess.Popen(command, **options, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as error:
            raise PreflightError("Unable to start the Linear writer") from error
        with process:
            try:
                # The child can only mutate after mapping validation and a durable grant.
                if not runtime.readable(process.stdout, 12):
                    raise PreflightError("Linear writer preflight timed out")
                marker = os.read(process.stdout.fileno(), 1)
                if marker != b"!":
                    output, _ = process.communicate(timeout=2)
                    failure = read_json(marker + output)
                    raise PreflightError(failure.get("preflight", "Linear preflight failed"))
                granting = True
                deadline = time.monotonic() + 30
                if authorize() is False:
                    return None
                if time.monotonic() >= deadline or process.poll() is not None:
                    raise PreflightError("The Linear writer authorization expired")
                granted = True
                output, _ = process.communicate(
                    json.dumps(fields, ensure_ascii=False).encode(), timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
        if process.returncode:
            raise IntakeError("Linear write unconfirmed. Check the issue before retrying.")
        payload = read_json(output)
        if "preflight" in payload:
            raise PreflightError(payload["preflight"])
        if "error" in payload:
            raise IntakeError(payload["error"])
        if operation == "--comment":
            if not isinstance(payload, dict) or set(payload) != {"result"}:
                raise IntakeError("Linear comment delivery unconfirmed")
            return payload["result"]
        return payload
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        if not granting:
            raise PreflightError("Linear writer preflight failed") from error
        if not granted:
            raise
        raise IntakeError("Linear write unconfirmed. Check the issue before retrying.") from error
    finally:
        os.close(reader)
        os.close(writer)


def read_current(issue_id, active=None):
    team = configured_team()
    if not team or not isinstance(issue_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", issue_id):
        raise ValueError("Check the Linear team and issue ID")
    tickets = run_preview(team, issue_id, active) if active else preview(team, issue_id)
    return tickets[0] if tickets else None


def watch_host(descriptor):
    # The write end belongs only to the backend. EOF means the desktop has quit.
    os.read(descriptor, 1)
    os._exit(1)


def request_permission():
    sys.stdout.buffer.write(b"!")
    sys.stdout.buffer.flush()
    deadline = time.monotonic() + 30
    payload = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not runtime.readable(sys.stdin, remaining):
            raise PreflightError("The Linear writer authorization expired")
        chunk = os.read(sys.stdin.fileno(), 4096)
        if not chunk:
            break
        payload.extend(chunk)
        if len(payload) > 32768:
            raise PreflightError("Invalid Linear writer authorization")
    if time.monotonic() >= deadline:
        raise PreflightError("The Linear writer authorization expired")
    if not payload:
        raise IntakeError("Linear mutation was not authorized")
    return json.loads(payload)


if __name__ == "__main__":
    threading.Thread(target=watch_host, args=(runtime.pipe_fd(sys.argv[2]),), daemon=True).start()
    try:
        if sys.argv[3:] == ["--comment"]:
            if not comments_enabled() or sys.argv[1] != configured_team():
                raise PreflightError("Enable Linear verification comments for the original team")
            key = api_key(writer=True)
            fields = request_permission()
            print(json.dumps({"result": graphql(COMMENT_QUERY, {"input": fields}, key, 8)}))
        elif sys.argv[3:] == ["--comment-lookup"]:
            issue, identifier = read_json(sys.stdin.buffer.read())
            print(json.dumps(graphql(COMMENT_LOOKUP, {"issue": issue, "id": identifier}, api_key(), 8)))
        elif sys.argv[3:] == ["--create"]:
            print(json.dumps({"ticket": vars(create_issue(sys.argv[1], request_permission))}))
        elif len(sys.argv) == 5 and sys.argv[4] == "--absence":
            print(json.dumps({"absent": check_absence(sys.argv[1], sys.argv[3])}))
        else:
            print(json.dumps({"tickets": [vars(ticket) for ticket in read_issues(sys.argv[1], *sys.argv[3:])]}))
    except PreflightError as error:
        print(json.dumps({"preflight": str(error)}))
    except IntakeError as error:
        print(json.dumps({"error": str(error)}))
