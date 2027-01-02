"""GitHub CLI publication for approved direct stories."""
import json
import re
import time

from . import linear, project, publish
from .store_common import Conflict, approval, check_story_review, digest, encode, event, find, story_export_digest


def cli_request(path, active, body=None, *, method="POST"):
    return project.github_request(path, active, body, method=method, use_read_file=False)


def session(repository, active):
    """Bind the writer to the authenticated user and the configured repository."""
    login = cli_request("user", active)["login"].lower()
    info = cli_request("repos/" + repository, active)
    if (not re.fullmatch(r"[a-z0-9-]{1,39}", login) or info["full_name"].lower() != repository
            or info["archived"] or info.get("disabled")):
        raise Conflict("Check the GitHub account and repository before publishing.")
    return login, info


def binding(row, repository):
    return digest([row["id"], row["ticket"], row["revision"], row["attempt"], row["task"],
                   repository, row["plan"], row["evidence"]])


def intent(row, plan, actor, reference, active):
    repository = plan["repository"]
    fingerprint = binding(row, repository)
    result = {"actor": actor, "digest": fingerprint, "branch": "saarang/" + fingerprint[:24],
              "head": None, "pr_sent": 0, "existing": False}
    if not reference:
        return result
    match = re.fullmatch(r"https://github.com/" + re.escape(repository) + r"/pull/([1-9][0-9]*)@([0-9a-f]{40})",
                         reference.strip())
    if not match:
        raise Conflict("Use the repository PR URL followed by @ and its full head SHA.")
    pull = cli_request(f"repos/{repository}/pulls/{match[1]}", active)
    if (pull["head"]["sha"] != match[2] or pull["user"]["login"].lower() != actor
            or pull["html_url"] != reference.strip().split("@")[0]):
        raise Conflict("The selected PR head or author differs from the approved PR.")
    result.update(existing=True, branch=pull["head"]["ref"], head=match[2], pr_sent=1, pr=pull["html_url"])
    return result


class StoryReleaseMixin:
    def approve_story_release(self, job_id, expected, reference, authorize):
        """Approve the verified candidate or explicitly adopt a reviewed, pinned PR."""
        def verified(db):
            row = find(db, job_id)
            machine = self._machine(db)
            if machine["mode"] != "on" or self.stop_requested.is_set():
                raise Conflict("Start the runner before approving a release.")
            previous = db.execute("SELECT grant FROM story_releases WHERE job=?", (job_id,)).fetchone()
            retry = row["state"] == "publication_pending" and previous and not reference
            fresh = row["state"] in ("review", "complete") and not previous and not row["pr"]
            if (not row["ticket"].startswith("story:") or not (fresh or retry)
                    or approval(row, machine["generation"]) != expected):
                raise Conflict("Check the story and refresh its release approval.")
            if authorize:
                authorize(db, row)
            check_story_review(db, row)
            if row["state"] == "complete":
                saved = db.execute("SELECT patch,digest FROM story_exports WHERE job=?", (job_id,)).fetchone()
                if not saved or saved["digest"] != story_export_digest(db, row, saved["patch"]):
                    raise Conflict("The accepted story or patch has changed.")
            repository = self.repository_input(db, row)["repository"]
            if repository != linear.configured_repository():
                raise Conflict("Restore the original story repository.")
            return row, repository, machine["generation"], json.loads(previous["grant"]) if previous else None

        with self.transaction() as db:
            row, repository, generation, previous = verified(db)
        plan, evidence = json.loads(row["plan"]), json.loads(row["evidence"])
        deadline = time.monotonic() + 30

        def active():
            if self.stop_requested.is_set() or time.monotonic() >= deadline:
                return False
            with self.transaction() as db:
                machine = self._machine(db)
                return machine["mode"] == "on" and machine["generation"] == generation

        project.check_settings(plan)
        branch, sha, sources = project.context(repository, plan["scope"], active)
        if branch != plan["branch"] or sha != plan["commit"]:
            raise Conflict("The GitHub base changed. Replan the story before publishing.")
        publish.validate(plan, evidence, repository, sources)
        actor, info = session(repository, active)
        if not info.get("permissions", {}).get("push") and not reference:
            raise Conflict("The GitHub account needs repository write access to create the branch.")
        if previous and (previous["actor"] != actor or previous["digest"] != binding(row, repository)):
            raise Conflict("Restore the approved release and GitHub account before retrying.")
        grant = previous or intent(row, plan, actor, reference, active)
        grant.update(approval=expected, generation=generation)
        with self.dispatch_lock, self.transaction() as db:
            verified(db)
            project.check_settings(plan)
            db.execute("INSERT INTO story_releases(job,grant) VALUES (?,?) "
                       "ON CONFLICT(job) DO UPDATE SET grant=excluded.grant,next_check=0", (job_id, encode(grant)))
            db.execute("UPDATE jobs SET state='publish_pending',previous='release_story',nonce=? WHERE id=?",
                       (digest([expected, grant]), job_id))
            event(db, job_id, "publish_pending", {"action": "release_story", "approval": expected,
                                                   "actor": actor, "head": grant["head"], "pr": grant.get("pr")})

    def publish_story(self, row, source, active):
        job = row["id"]
        plan, evidence = json.loads(row["plan"]), json.loads(row["evidence"])
        with self.transaction() as db:
            grant = json.loads(db.execute("SELECT grant FROM story_releases WHERE job=?", (job,)).fetchone()[0])
            check_story_review(db, row)
        if (row["previous"] != "release_story" or grant["generation"] != row["generation"]
                or grant["digest"] != binding(row, source["repository"]) or row["pr"] and row["pr"] != grant.get("pr")):
            raise Conflict("The release differs from the approved story.")
        project.check_settings(plan)
        publish.validate(plan, evidence, source["repository"])
        actor, info = session(source["repository"], active)
        if actor != grant["actor"]:
            raise Conflict("Restore the GitHub account that approved the release.")

        def checkpoint(kind, **fields):
            with self.transaction() as db:
                current = find(db, job)
                if (self.stop_requested.is_set() or current["claim"] != row["claim"]
                        or binding(current, self.repository_input(db, current)["repository"]) != grant["digest"]):
                    raise Conflict("Publication stopped or the approved candidate changed.")
                grant.update(fields)
                db.execute("UPDATE story_releases SET grant=? WHERE job=?", (encode(grant), job))
                event(db, job, kind, {"head": grant["head"], "pr": grant.get("pr")})

        def before_write(head, sent, check_remote):
            project.check_settings(plan)
            check_remote()
            checkpoint("draft requested" if sent else "branch requested", head=head, pr_sent=int(sent))

        if not row["pr"]:
            receipt = publish.draft(source["ticket"], plan, evidence, grant["branch"], active, before_write,
                                    grant, self.dispatch_lock, reconcile=bool(grant["pr_sent"]), linked=bool(grant.get("pr")),
                                    cli_login=actor)
            if receipt["pr_status"] not in ("open", "merged") or (
                    receipt["base_changed"] and receipt["pr_status"] != "merged"):
                raise Conflict("The selected pull request is not ready for this story.")
            checkpoint("publication linked", head=receipt["head"], pr=receipt["pr"])
            return {"pr": receipt["pr"], "pr_status": receipt["pr_status"], "head": receipt["head"]}
        result = merge(plan, evidence, grant, info, active, self.dispatch_lock,
                       lambda: checkpoint("publication merge requested", merge_sent=True))
        return {**result, "pr": grant["pr"], "head": grant["head"]}

    def record_story_release(self, db, row, result):
        job = row["id"]
        if result.get("pr_status") == "merged" and result.get("merge_sha"):
            state = "complete"
            grant = json.loads(db.execute("SELECT grant FROM story_releases WHERE job=?", (job,)).fetchone()[0])
            if grant.get("pr") != result["pr"] or grant["head"] != result["head"]:
                raise Conflict("The merge differs from the approved PR.")
            db.execute("UPDATE jobs SET state=?,claim=NULL,previous=NULL,pr=? WHERE id=?", (state, result["pr"], job))
            db.execute("INSERT INTO publications VALUES (?,?,?)", (job, grant["digest"], result["pr"]))
            event(db, job, "publication merged", result)
            event(db, job, state, {"action": "release_story", "approval": grant["approval"]})
            patch = json.loads(row["evidence"])["diff"]
            db.execute("INSERT OR REPLACE INTO story_exports VALUES (?,?,?)",
                       (job, patch, story_export_digest(db, find(db, job), patch)))
        elif result.get("pr"):
            state = "release_waiting"
            db.execute("UPDATE jobs SET state=?,claim=NULL,pr=? WHERE id=?", (state, result["pr"], job))
            db.execute("UPDATE story_releases SET next_check=? WHERE job=?", (time.time() + (20 if row["pr"] else 0), job))
            if not row["pr"]:
                event(db, job, state, result)
        else:
            db.execute("UPDATE jobs SET state='publication_pending',claim=NULL WHERE id=?", (job,))
            event(db, job, "publication_pending", result)


def check_ci(request, base, head):
    """Require actual successful checks and the configured policy, including extra failures."""
    url = f"{base}/commits/{head}"
    checks = request(url + "/check-runs?filter=latest&per_page=100")
    statuses = request(url + "/status?per_page=100")
    runs, contexts = checks["check_runs"], statuses["statuses"]
    if (statuses["sha"] != head or checks["total_count"] != len(runs)
            or statuses["total_count"] != len(contexts) or len(runs) > 100 or len(contexts) > 100):
        raise Conflict("GitHub returned incomplete checks for the approved head.")
    if any(check["head_sha"] != head for check in runs):
        raise Conflict("GitHub returned checks for a different commit.")
    if (any(check["status"] == "completed" and check["conclusion"] != "success" for check in runs)
            or any(item["state"] in ("failure", "error") for item in contexts)):
        raise Conflict("GitHub checks failed. Review the pull request before retrying.")
    if (not runs and not contexts or any(check["status"] != "completed" for check in runs)
            or any(item["state"] != "success" for item in contexts)
            or contexts and statuses["state"] != "success"):
        return False
    policy = publish.ci_policy()
    if policy and (any(not any(run["name"] == name and run["app"]["id"] == app for run in runs)
                       for name, app in policy["checks"].items())
                   or not set(policy["statuses"]) <= {item["context"] for item in contexts}):
        return False
    # Actions may still be starting other jobs after the first successful check.
    actions = request(f"{base}/actions/runs?head_sha={head}&per_page=100")
    workflows = actions["workflow_runs"]
    if actions["total_count"] != len(workflows) or any(run["head_sha"] != head for run in workflows):
        raise Conflict("GitHub returned incomplete workflow results.")
    if any(run["status"] == "completed" and run["conclusion"] != "success" for run in workflows):
        raise Conflict("A GitHub workflow failed. Review the pull request before retrying.")
    return all(run["status"] == "completed" for run in workflows)


def merge(plan, evidence, release, info, active, write_lock, mark_sent):
    """Reconcile an exact published head before any merge request."""
    base = "repos/" + plan["repository"]
    head = release["head"]
    number = release["pr"].rsplit("/", 1)[-1]
    path = f"{base}/pulls/{number}"

    def request(endpoint):
        return cli_request(endpoint, active)

    def fetch():
        pull = request(path)
        if (pull["html_url"] != release["pr"] or pull["head"]["sha"] != head
                or pull["head"]["ref"] != release["branch"]
                or pull["head"]["repo"]["full_name"].lower() != plan["repository"]
                or pull["base"]["repo"]["full_name"].lower() != plan["repository"]
                or pull["base"]["ref"] != plan["branch"] or pull["user"]["login"].lower() != release["actor"]):
            raise Conflict("The pull request identity or approved head changed.")
        return pull

    pull = fetch()
    publish.verify_commit(request, base, head, plan["commit"], evidence["changes"],
                          approved_head=release["existing"])
    if pull.get("merged") is True and pull.get("merged_at"):
        return {"pr_status": "merged", "merge_sha": pull["merge_commit_sha"]}
    if release.get("merge_sent"):
        raise Conflict("The merge response is unconfirmed. Check GitHub before retrying.")
    if pull["state"] != "open" or pull["draft"] or pull["base"]["sha"] != plan["commit"]:
        raise Conflict("The PR is closed, a draft, or based on a different commit.")
    if not info.get("permissions", {}).get("push"):
        raise Conflict("The PR is open. The GitHub account lacks merge access.")
    if pull["mergeable"] is False or pull["mergeable_state"] in ("blocked", "dirty", "behind"):
        raise Conflict("GitHub requires a review, branch update or conflict resolution before merging.")
    if not check_ci(request, base, head) or pull["mergeable"] is not True or pull["mergeable_state"] != "clean":
        return {"pr_status": "open", "message": "Waiting for GitHub checks and merge readiness."}
    method = next((name for name in ("squash", "merge", "rebase") if info.get(f"allow_{name}_merge")), None)
    if not method:
        raise Conflict("The repository has no enabled merge method.")
    with write_lock:
        current = fetch()
        if (current["state"] != "open" or current["draft"] or current["base"]["sha"] != plan["commit"]
                or current["mergeable"] is not True or current["mergeable_state"] != "clean" or not active()):
            raise Conflict("The PR or approval changed before merging.")
        mark_sent()
        result = cli_request(path + "/merge", active, {"sha": head, "merge_method": method}, method="PUT")
    if result.get("merged") is not True or not re.fullmatch("[0-9a-f]{40}", result.get("sha", "")):
        raise Conflict("GitHub did not confirm the merge. Review the linked PR.")
    return {"pr_status": "merged", "merge_sha": result["sha"]}
