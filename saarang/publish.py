"""GitHub App draft publishing. No repository write occurs until an approved intent exists."""
import hashlib
import json
import os
import re
import subprocess
import difflib
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, quote

from .project import read_json, suite_digest


class PublicationError(RuntimeError):
    pass


def enabled():
    return os.environ.get("SAARANG_PUBLISH") == "1" and bool(bot_login())


def bot_login():
    login = os.environ.get("SAARANG_GITHUB_BOT", "").strip().lower()
    return login if re.fullmatch(r"[a-z0-9-]{1,39}\[bot\]", login) else None


def app_jwt():
    try:
        if os.environ.get("SAARANG_GITHUB_JWT_FILE"):
            token = Path(os.environ["SAARANG_GITHUB_JWT_FILE"]).read_text().strip()
        else:
            token = subprocess.check_output(
                ["/usr/bin/security", "find-generic-password", "-s", "Saarang GitHub App", "-a", "jwt", "-w"],
                text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise PublicationError("Provide a short-lived GitHub App JWT in Keychain") from error
    if not token or not token.isascii() or not token.isprintable():
        raise PublicationError("Invalid GitHub App JWT")
    return token


def api(token, path, body=None):
    # A socket timeout cannot bound a slow stream. The parent owns the full deadline.
    reader, writer = os.pipe()
    command = [sys.executable, "-I", str(Path(__file__).with_name("github_http.py")), str(reader)]
    try:
        result = subprocess.run(command, input=json.dumps([token, path, body]).encode(), pass_fds=(reader,),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6, check=True)
        return read_json(result.stdout)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise PublicationError("GitHub request unconfirmed. Reconcile before retrying.") from error
    finally:
        os.close(reader)
        os.close(writer)


def app_identity(jwt, exchange):
    app = exchange(jwt, "app", None)
    if (type(app.get("id")) is not int or app["id"] <= 0 or
            not isinstance(app.get("slug"), str) or app["slug"].lower() + "[bot]" != bot_login()):
        raise PublicationError("The authenticated GitHub App differs from the configured bot")
    return app


def installation_token(repository, writable, exchange, app_id):
    """Mint the scoped token from the same JWT whose identity GitHub has verified."""
    jwt = app_jwt()
    app = app_identity(jwt, exchange)
    if app_id is not None and app["id"] != app_id:
        raise PublicationError("Restore the original GitHub App installation")
    if writable and app_id is None:
        raise PublicationError("Legacy publication intent requires read-only recovery")
    installation = exchange(jwt, f"repos/{repository}/installation")
    owner, name = repository.split("/")
    if (type(installation.get("app_id")) is not int or installation["app_id"] != app["id"]
            or installation.get("app_slug") != app["slug"]
            or installation["account"]["login"].lower() != owner or installation.get("suspended_at")
            or type(installation.get("id")) is not int or installation["id"] <= 0):
        raise PublicationError("Check the GitHub App installation for this repository")
    level = "write" if writable else "read"
    permissions = {"contents": level, "pull_requests": level}
    result = exchange(jwt, f"app/installations/{installation['id']}/access_tokens",
                      {"repositories": [name], "permissions": permissions})
    token = result.get("token")
    if (not isinstance(token, str) or not token or not token.isascii() or not token.isprintable()
            or any(result["permissions"].get(key) != level for key in permissions)
            or any(key not in permissions and key != "metadata" for key in result["permissions"])
            or result["permissions"].get("metadata", "read") != "read"
            or [item["full_name"].lower() for item in result["repositories"]] != [repository]):
        raise PublicationError("GitHub returned unexpected repository access or permissions")
    return token, app["id"]


def lookup(request, repository, branch, linked_url=None):
    base = "repos/" + repository
    owner = repository.split("/")[0]
    query = urlencode({"state": "all", "head": owner + ":" + branch})
    if linked_url:
        match = re.fullmatch(r"https://github.com/" + re.escape(repository) + r"/pull/([1-9][0-9]*)",
                             linked_url, flags=re.IGNORECASE)
        if not match:
            raise PublicationError("Check the recorded pull request URL")
        pulls = [request(f"{base}/pulls/{match[1]}")]
    else:
        pulls = request(f"{base}/pulls?{query}")
    refs = request(f"{base}/git/matching-refs/heads/{branch}")
    if (not isinstance(pulls, list) or not isinstance(refs, list)
            or any(not isinstance(item, dict) or not item for item in pulls)
            or any(not isinstance(item, dict) or not isinstance(item.get("ref"), str)
                   or not item["ref"].startswith(f"refs/heads/{branch}")
                   or not isinstance(item.get("object"), dict) or item["object"].get("type") != "commit"
                   or not isinstance(item["object"].get("sha"), str)
                   or not re.fullmatch("[0-9a-f]{40}", item["object"]["sha"]) for item in refs)):
        raise PublicationError("Incomplete GitHub lookup")
    matches = [item for item in refs if item["ref"] == f"refs/heads/{branch}"]
    if len(pulls) > 1 or len(matches) > 1:
        raise PublicationError("Multiple matching GitHub objects. Check GitHub.")
    if pulls and not matches and pulls[0].get("state") != "closed":
        raise PublicationError("A draft exists without a matching branch")
    head = matches[0]["object"]["sha"] if matches else None
    return (pulls[0] if pulls else None, head)


def confirm_absence(repository, intent, active):
    """Read-only recovery for an operator who has checked the branch and draft on GitHub."""
    def exchange(credential, path, data=None):
        if not active():
            raise PublicationError("Recovery was interrupted")
        return api(credential, path, data)
    token, _ = installation_token(repository, writable=False, exchange=exchange, app_id=intent["app_id"])
    def request(path):
        return exchange(token, path)
    pull, head = lookup(request, repository, intent["branch"])
    if pull:
        raise PublicationError("A pull request exists. Reconcile it before continuing.")
    if head and head != intent["head"]:
        raise PublicationError("The remote branch points to a different commit")
    return head


def validate(plan, evidence, repository, sources=None):
    changes = evidence.get("changes")
    if (plan.get("repository") != repository or evidence.get("base") != plan["commit"]
            or not re.fullmatch("[0-9a-f]{40}", plan["commit"])
            or evidence.get("passed") is not True or not evidence.get("review")
            or type(evidence["before"]["exit"]) is not int or type(evidence["after"]["exit"]) is not int
            or evidence["before"]["exit"] != 1 or evidence["after"]["exit"] != 0
            or evidence.get("image") != plan["image"] or not plan["image"]
            or evidence.get("test_command") != plan["test_command"]
            or not isinstance(changes, dict) or not changes or not set(changes) <= set(plan["files"])
            or not set(changes) <= set(plan["scope"]) or set(changes) & set(plan["protected"])
            or not evidence.get("diff") or not evidence.get("suite") or not plan.get("case_digest")
            or any(path.startswith(".github/") for path in changes)
            or hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest() != evidence["candidate"]):
        raise PublicationError("The candidate is missing approved evidence or has changed")
    for key in ("before", "after"):
        checks = evidence[key]["checks"]
        if (evidence[key].get("case_digest") != plan["case_digest"]
                or not checks or set(checks) != set(plan["expected_checks"])
                or not all(type(value) is bool for value in checks.values())
                or all(checks.values()) != (key == "after")):
            raise PublicationError("The verified checks are incomplete")
    if sources is not None:
        diff = "".join("".join(difflib.unified_diff(
            sources[path].splitlines(True), changes[path].splitlines(True), "a/" + path, "b/" + path))
            for path in sorted(changes))
        if evidence["diff"] != diff or evidence["suite"] != suite_digest(plan, sources):
            raise PublicationError("The candidate or suite differs from the pinned source")


def verify_commit(request, base, head, parent, changes):
    """Check the actual Git objects before exposing a branch or accepting a draft."""
    commit = request(f"{base}/git/commits/{head}")
    if commit["sha"] != head or [item["sha"] for item in commit["parents"]] != [parent]:
        raise PublicationError("Unexpected commit identity or parent")
    original = request(f"{base}/git/commits/{parent}")
    if original["sha"] != parent:
        raise PublicationError("Unexpected base commit")

    def files(sha):
        tree = request(f"{base}/git/trees/{sha}?recursive=1")
        if tree["truncated"] or tree["sha"] != sha:
            raise PublicationError("Cannot verify the entire Git tree")
        return {item["path"]: (item["mode"], item["type"], item["sha"])
                for item in tree["tree"] if item["type"] != "tree"}

    expected = files(original["tree"]["sha"])
    for path, content in changes.items():
        if path not in expected or expected[path][:2] != ("100644", "blob"):
            raise PublicationError("The approved path is not a regular file")
        data = content.encode()
        blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
        expected[path] = ("100644", "blob", blob)
    if files(commit["tree"]["sha"]) != expected:
        raise PublicationError("The commit does not contain the approved change")


def draft(ticket, plan, evidence, branch, active, checkpoint, prior, write_lock, reconcile=False, linked=False):
    """A durable checkpoint precedes each externally visible write.

    A timed-out branch or PR request may be reconciled by lookup, never repeated blindly.
    """
    repository = plan["repository"]
    base = "repos/" + repository
    if not bot_login():
        raise PublicationError("Configure the GitHub App bot login")
    title = f"{ticket.identifier} {ticket.title}"
    description = (f"{ticket.url}\n\nVerified against {plan['commit']} with the configured test command. "
                   f"Candidate {evidence['candidate']}.\n\nSaarang intent {branch}")

    def exchange(credential, path, data=None):
        if data is not None:
            with write_lock:
                if not active():
                    raise PublicationError("Publication stopped")
                return api(credential, path, data)
        if not active():
            raise PublicationError("Publication stopped")
        return api(credential, path, data)

    token, app_id = installation_token(repository, writable=not reconcile, exchange=exchange,
                                       app_id=prior.get("app_id"))

    def request(path, data=None):
        return exchange(token, path, data)

    def check_remote(expected_head):
        if request(f"{base}/commits/{quote(plan['branch'], safe='')}")["sha"] != plan["commit"]:
            raise PublicationError("Base branch changed before publication")
        existing, remote_head = lookup(request, repository, branch)
        if existing or remote_head != expected_head:
            raise PublicationError("The approved branch head changed before publication")

    head = prior.get("head")
    pull, remote_head = lookup(request, repository, branch, prior["pr"] if linked else None)
    if pull:
        if not prior.get("pr_sent") or not head:
            raise PublicationError("An unrelated draft exists for the selected branch")
        if remote_head != head and not (remote_head is None and pull.get("state") == "closed"):
            raise PublicationError("The published branch has moved")
        verify_commit(request, base, head, plan["commit"], evidence["changes"])
    else:
        if reconcile:
            raise PublicationError("No matching draft found. Check GitHub before continuing.")
        if prior.get("pr_sent") == 1:
            raise PublicationError("The draft request is unconfirmed. Check GitHub before reconciling.")
        current = request(f"{base}/commits/{quote(plan['branch'], safe='')}")
        if current["sha"] != plan["commit"]:
            raise PublicationError("The base branch changed. Replan the issue.")
        if remote_head:
            if not head or remote_head != head:
                raise PublicationError("The branch belongs to a different commit")
            verify_commit(request, base, head, plan["commit"], evidence["changes"])
        elif head:
            if prior.get("pr_sent") != 3:
                raise PublicationError("The branch request is unconfirmed. Check GitHub before reconciling.")
            # Both objects were confirmed absent. Reuse only the original verified commit.
            verify_commit(request, base, head, plan["commit"], evidence["changes"])
            checkpoint(head, 3, lambda: check_remote(None))
            ref = request(f"{base}/git/refs", {"ref": "refs/heads/" + branch, "sha": head})
            if ref["object"]["sha"] != head:
                raise PublicationError("Unconfirmed branch head")
        else:
            changes = evidence["changes"]
            tree = request(f"{base}/git/trees", {
                "base_tree": current["commit"]["tree"]["sha"],
                "tree": [{"path": path, "mode": "100644", "type": "blob", "content": text}
                         for path, text in sorted(changes.items())]})
            commit = request(f"{base}/git/commits", {"message": f"{ticket.identifier} {ticket.title}",
                                                        "tree": tree["sha"], "parents": [plan["commit"]]})
            head = commit["sha"]
            if not re.fullmatch("[0-9a-f]{40}", head):
                raise PublicationError("Invalid commit response")
            verify_commit(request, base, head, plan["commit"], changes)
            checkpoint(head, False, lambda: check_remote(None))
            ref = request(f"{base}/git/refs", {"ref": "refs/heads/" + branch, "sha": head})
            if ref["object"]["sha"] != head:
                raise PublicationError("Unconfirmed branch head")
        checkpoint(head, True, lambda: check_remote(head))
        pull = request(f"{base}/pulls", {"title": title, "draft": True, "head": branch,
                                         "base": plan["branch"], "body": description})
        if pull.get("state") != "open" or pull.get("draft") is not True:
            raise PublicationError("The new pull request did not return an open draft. Reconcile it.")
    if (not head or pull["head"]["sha"] != head or pull["head"]["ref"] != branch
            or pull["user"]["login"].lower() != bot_login()
            or (not linked and (pull["title"] != title or pull["body"] != description))
            or pull["head"]["repo"]["full_name"].lower() != repository
            or not re.fullmatch("[0-9a-f]{40}", pull["base"]["sha"])
            or pull["base"]["ref"] != plan["branch"] or pull["base"]["repo"]["full_name"].lower() != repository
            or pull["state"] not in ("open", "closed") or type(pull["draft"]) is not bool
            or (pull["state"] == "closed" and ("merged_at" not in pull or not pull.get("closed_at")))
            or (pull["state"] == "open" and pull.get("closed_at") is not None)
            or (pull.get("merged_at") is not None and (pull["state"] == "open" or pull["draft"]))
            or ("merged" in pull and (type(pull["merged"]) is not bool
                                        or pull["merged"] != (pull.get("merged_at") is not None)))
            or type(pull.get("number")) is not int or pull["number"] < 1
            or pull["html_url"].lower() != f"https://github.com/{repository}/pull/{pull['number']}"):
        raise PublicationError("GitHub returned an unexpected draft or branch head")
    # The draft's head and parent establish the approved patch even if the base has advanced.
    status = "draft" if pull["draft"] else "open"
    if pull["state"] == "closed":
        try:
            if datetime.fromisoformat(pull["closed_at"].replace("Z", "+00:00")).tzinfo is None:
                raise ValueError("Missing timezone")
        except (AttributeError, ValueError, TypeError) as error:
            raise PublicationError("GitHub returned invalid closure metadata") from error
        merged = pull["merged_at"]
        if merged is not None:
            try:
                if datetime.fromisoformat(merged.replace("Z", "+00:00")).tzinfo is None:
                    raise ValueError("Missing timezone")
            except (AttributeError, ValueError, TypeError) as error:
                raise PublicationError("GitHub returned invalid merge metadata") from error
        status = "merged" if merged is not None else "closed"
    return {"pr": pull["html_url"], "pr_status": status, "base_sha": pull["base"]["sha"],
            "head": head, "branch": branch, "bot": bot_login(), "app_id": app_id,
            "base_changed": pull["base"]["sha"] != plan["commit"]}
