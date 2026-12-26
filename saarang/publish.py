"""GitHub App draft publishing. No repository write occurs until an approved intent exists."""
import hashlib
import json
import os
import re
import subprocess
import difflib
import urllib.request
from urllib.parse import urlencode, quote

from .linear import NoRedirect
from .project import suite_digest


class PublicationError(RuntimeError):
    pass


def enabled():
    return os.environ.get("SAARANG_PUBLISH") == "1"


def installation_token():
    try:
        token = subprocess.check_output(
            ["/usr/bin/security", "find-generic-password", "-s", "Saarang GitHub App", "-a", "installation", "-w"],
            text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise PublicationError("Provide a GitHub App installation token in Keychain") from error
    if not token or not token.isascii() or not token.isprintable():
        raise PublicationError("Invalid GitHub App installation token")
    return token


def api(token, path, body=None):
    request = urllib.request.Request("https://api.github.com/" + path,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Accept": "application/vnd.github+json",
                                              "Authorization": "Bearer " + token,
                                              "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=8) as response:
            return json.load(response)
    except (OSError, ValueError) as error:
        raise PublicationError("GitHub request unconfirmed. Reconcile before retrying.") from error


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


def draft(ticket, plan, evidence, branch, active, checkpoint, prior, write_lock, reconcile=False):
    """A durable checkpoint precedes each externally visible write.

    A timed-out branch or PR request may be reconciled by lookup, never repeated blindly.
    """
    repository = plan["repository"]
    owner = repository.split("/")[0]
    base = "repos/" + repository
    token = installation_token()

    def request(path, data=None):
        if data is not None:
            with write_lock:
                if not active():
                    raise PublicationError("Publication stopped")
                return api(token, path, data)
        if not active():
            raise PublicationError("Publication stopped")
        return api(token, path, data)

    installation = request("installation/repositories?per_page=100")
    if not any(item["full_name"].lower() == repository for item in installation["repositories"]):
        raise PublicationError("This installation cannot publish to the selected repository")
    head = prior.get("head")
    query = urlencode({"state": "all", "head": owner + ":" + branch, "base": plan["branch"]})
    pulls = request(f"{base}/pulls?{query}")
    if len(pulls) > 1:
        raise PublicationError("Multiple pull requests found. Check GitHub.")
    if pulls:
        if not prior.get("pr_sent") or not head:
            raise PublicationError("An unrelated draft exists for the selected branch")
        verify_commit(request, base, head, plan["commit"], evidence["changes"])
        pull = pulls[0]
    else:
        if reconcile:
            raise PublicationError("No matching draft found. Check GitHub before continuing.")
        if prior.get("pr_sent"):
            raise PublicationError("The draft request is unconfirmed. Check GitHub before reconciling.")
        current = request(f"{base}/commits/{quote(plan['branch'], safe='')}")
        if current["sha"] != plan["commit"]:
            raise PublicationError("The base branch changed. Replan the issue.")
        refs = request(f"{base}/git/matching-refs/heads/{branch}")
        matches = [item for item in refs if item["ref"] == f"refs/heads/{branch}"]
        if matches:
            if not head or matches[0]["object"]["sha"] != head:
                raise PublicationError("The branch belongs to a different commit")
            verify_commit(request, base, head, plan["commit"], evidence["changes"])
        elif head:
            raise PublicationError("The branch request is unconfirmed. Check GitHub before reconciling.")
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
            checkpoint(head, False)
            ref = request(f"{base}/git/refs", {"ref": "refs/heads/" + branch, "sha": head})
            if ref["object"]["sha"] != head:
                raise PublicationError("Unconfirmed branch head")
        if request(f"{base}/commits/{quote(plan['branch'], safe='')}")["sha"] != plan["commit"]:
            raise PublicationError("Base branch changed before draft creation")
        refs = request(f"{base}/git/matching-refs/heads/{branch}")
        if not any(item["ref"] == f"refs/heads/{branch}" and item["object"]["sha"] == head for item in refs):
            raise PublicationError("The approved branch head changed before draft creation")
        checkpoint(head, True)
        pull = request(f"{base}/pulls", {"title": f"{ticket.identifier} {ticket.title}", "draft": True,
                                         "head": branch, "base": plan["branch"],
                                         "body": f"{ticket.url}\n\nVerified against {plan['commit']} with "
                                                 f"the configured test command. Candidate {evidence['candidate']}."})
    if (not head or pull["head"]["sha"] != head or pull["head"]["ref"] != branch
            or pull["head"]["repo"]["full_name"].lower() != repository
            or pull["base"]["sha"] != plan["commit"]
            or pull["base"]["ref"] != plan["branch"] or pull["base"]["repo"]["full_name"].lower() != repository
            or pull["state"] != "open" or pull["draft"] is not True
            or not re.fullmatch(r"https://github.com/" + re.escape(repository) + r"/pull/[1-9][0-9]*",
                                pull["html_url"], re.IGNORECASE)):
        raise PublicationError("GitHub returned an unexpected draft or branch head")
    return pull["html_url"]
