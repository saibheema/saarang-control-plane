"""GitHub App draft publishing. No repository write occurs until an approved intent exists."""
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, quote

from . import runtime
from .project import read_json, suite_digest, unified_patch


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
        elif sys.platform != "darwin":
            raise OSError("Configure the credential file for this host")
        else:
            token = subprocess.check_output(
                ["/usr/bin/security", "find-generic-password", "-s", "Saarang GitHub App", "-a", "jwt", "-w"],
                text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise PublicationError("Provide a short-lived GitHub App JWT via SAARANG_GITHUB_JWT_FILE or Keychain") from error
    if not token or not token.isascii() or not token.isprintable():
        raise PublicationError("Invalid GitHub App JWT")
    return token


def api(token, path, body=None):
    # A socket timeout cannot bound a slow stream. The parent owns the full deadline.
    reader, writer = os.pipe()
    try:
        with runtime.inherit(reader) as (descriptor, options):
            command = [sys.executable, "-I", str(Path(__file__).with_name("github_http.py")), descriptor]
            result = subprocess.run(command, input=json.dumps([token, path, body]).encode(), **options,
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


def installation_token(repository, writable, exchange, app_id, ci=False):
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
    if ci:
        permissions.update(checks="read", statuses="read")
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


def ci_policy():
    """Pin required check names to their GitHub App IDs and list required status contexts."""
    raw = os.environ.get("SAARANG_REQUIRED_CI", "").strip()
    if not raw:
        return None
    try:
        policy = read_json(raw)
        if not isinstance(policy, dict) or set(policy) != {"checks", "statuses"}:
            raise ValueError
        checks, statuses = policy["checks"], policy["statuses"]
        if (not isinstance(checks, dict) or not isinstance(statuses, list)
                or not 1 <= len(checks) + len(statuses) <= 20
                or any(type(app) is not int or not 0 < app < 2**63 for app in checks.values())
                or any(not isinstance(name, str) or not re.fullmatch(r"[ -~]{1,128}", name)
                       or name != name.strip() for name in [*checks, *statuses])
                or len(set(statuses)) != len(statuses)):
            raise ValueError
    except (ValueError, RuntimeError, RecursionError) as error:
        raise PublicationError("Check SAARANG_REQUIRED_CI before reading GitHub checks") from error
    return policy


def ci_results(request, base, head, policy):
    """Only summarize verdicts and identifiers. Keep provider logs and URLs out of the journal."""
    url = f"{base}/commits/{head}"
    checks = request(url + "/check-runs?filter=latest&per_page=100")
    statuses = request(url + "/status?per_page=100")
    runs, contexts = checks["check_runs"], statuses["statuses"]
    for response, entries in [(checks, runs), (statuses, contexts)]:
        if (not isinstance(entries, list) or type(response["total_count"]) is not int
                or response["total_count"] != len(entries) or len(entries) > 100):
            raise PublicationError("GitHub returned incomplete CI results")
    if statuses["sha"] != head:
        raise PublicationError("The commit statuses belong to a different head")
    results = []
    extra = {"passed": 0, "pending": 0, "failed": 0}
    ids = set()
    seen = set()
    for run in runs:
        name, app, identifier = run["name"], run["app"]["id"], run["id"]
        if (run["head_sha"] != head or not isinstance(name, str) or not name
                or type(app) is not int or app < 1 or type(identifier) is not int or identifier < 1
                or name in seen or identifier in ids):
            raise PublicationError("GitHub returned ambiguous check runs")
        ids.add(identifier)
        seen.add(name)
        expected = policy["checks"].get(name)
        if expected is not None and app != expected:
            raise PublicationError("A required check came from a different GitHub App")
        conclusion = run["conclusion"]
        if run["status"] == "completed" and isinstance(conclusion, str):
            result = "passed" if conclusion == "success" else "failed"
        elif run["status"] in ("queued", "in_progress", "waiting", "pending", "requested") and conclusion is None:
            result = "pending"
        else:
            raise PublicationError("GitHub returned an invalid check result")
        if expected is not None:
            results.append({"name": name, "app": app, "id": identifier, "result": result})
        else:
            extra[result] += 1
    for name, app in policy["checks"].items():
        if name not in seen:
            results.append({"name": name, "app": app, "result": "missing"})
    seen.clear()
    ids.clear()
    states = set()
    for status in contexts:
        name, state = status["context"], status["state"]
        identifier = status.get("id")
        if (not isinstance(name, str) or not name or name in seen or state not in ("success", "pending", "failure", "error")
                or type(identifier) is not int or identifier < 1 or identifier in ids):
            raise PublicationError("GitHub returned ambiguous commit statuses")
        ids.add(identifier)
        seen.add(name)
        states.add(state)
        result = {"success": "passed", "pending": "pending"}.get(state, "failed")
        if name in policy["statuses"]:
            results.append({"name": name, "result": result})
        else:
            extra[result] += 1
    if states & {"failure", "error"}:
        aggregate = "failure"
    elif not states or "pending" in states:
        aggregate = "pending"
    else:
        aggregate = "success"
    if statuses.get("state") != aggregate:
        raise PublicationError("GitHub returned contradictory commit statuses")
    for name in policy["statuses"]:
        if name not in seen:
            results.append({"name": name, "result": "missing"})
    verdicts = {item["result"] for item in results} | {key for key, count in extra.items() if count}
    overall = next(value for value in ("failed", "missing", "pending", "passed") if value in verdicts)
    return {"head": head, "policy": policy, "results": results, "additional": extra, "status": overall}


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
        diff = unified_patch(sources, changes)
        if evidence["diff"] not in (diff, unified_patch(sources, changes, legacy=True)) or \
                evidence["suite"] != suite_digest(plan, sources):
            raise PublicationError("The candidate or suite differs from the pinned source")
        return diff


def verify_commit(request, base, head, parent, changes, *, approved_head=False):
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
    actual = files(commit["tree"]["sha"])
    # An explicitly approved existing PR can include additional reviewed files.
    # Automated publication must match the full candidate tree exactly.
    if approved_head:
        expected = {path: expected[path] for path in changes}
        actual = {path: actual.get(path) for path in changes}
    if actual != expected:
        raise PublicationError("The commit does not contain the approved change")


def draft(ticket, plan, evidence, branch, active, checkpoint, prior, write_lock, reconcile=False, linked=False,
          policy=None, *, cli_login=None):
    """A durable checkpoint precedes each externally visible write.

    A timed-out branch or PR request may be reconciled by lookup, never repeated blindly.
    """
    repository = plan["repository"]
    base = "repos/" + repository
    if not cli_login and not bot_login():
        raise PublicationError("Configure the GitHub App bot login")
    title = ticket.title if cli_login else f"{ticket.identifier} {ticket.title}"
    source = "Saarang direct story" if cli_login else ticket.url
    description = (f"{source}\n\nVerified against {plan['commit']} with the configured test command. "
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

    if policy and not (reconcile and linked and prior.get("app_id")):
        raise PublicationError("GitHub checks require a linked PR and the original GitHub App")
    if not cli_login:
        token, _ = installation_token(repository, writable=not reconcile, exchange=exchange,
                                      app_id=prior.get("app_id"), ci=bool(policy))

    def request(path, data=None):
        if cli_login:
            from .project import github_request
            if data is not None:
                with write_lock:
                    if not active():
                        raise PublicationError("Publication stopped")
                    return github_request(path, active, data, use_read_file=False)
            return github_request(path, active, use_read_file=False)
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
        verify_commit(request, base, head, plan["commit"], evidence["changes"],
                      approved_head=bool(cli_login and prior.get("existing")))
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
            commit = request(f"{base}/git/commits", {"message": title,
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
        pull = request(f"{base}/pulls", {"title": title, "draft": not cli_login, "head": branch,
                                         "base": plan["branch"], "body": description})
        if pull.get("state") != "open" or pull.get("draft") is not (not cli_login):
            raise PublicationError("The new pull request did not return an open draft. Reconcile it.")

    def validate_pull(pull):
        if (not head or pull["head"]["sha"] != head or pull["head"]["ref"] != branch
                or pull["user"]["login"].lower() != (cli_login or bot_login())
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

    validate_pull(pull)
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
    receipt = {"pr": pull["html_url"], "pr_status": status, "base_sha": pull["base"]["sha"],
               "head": head, "branch": branch, "bot": bot_login(), "app_id": prior.get("app_id"),
               "base_changed": pull["base"]["sha"] != plan["commit"]}
    if policy and status in ("open", "draft") and not receipt["base_changed"]:
        receipt["ci"] = ci_results(request, base, head, policy)
        current, current_head = lookup(request, repository, branch, prior["pr"])
        if not current:
            raise PublicationError("The PR disappeared while checking GitHub CI")
        validate_pull(current)
        if (current_head != head
                or current["base"]["sha"] != plan["commit"] or current["state"] != "open"
                or current["draft"] is not pull["draft"] or current["html_url"] != receipt["pr"]
                or current["number"] != pull["number"]
                or request(f"{base}/commits/{quote(plan['branch'], safe='')}")["sha"] != plan["commit"]):
            raise PublicationError("The PR or base changed while checking GitHub CI")
    return receipt
