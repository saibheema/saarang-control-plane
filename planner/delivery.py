"""Publish verified planner builds and monitor human feedback on their exact GitHub head."""
import re
import time
from uuid import UUID
from datetime import datetime, timezone
from urllib.parse import quote

from psycopg.types.json import Jsonb

from saarang import intake_review, linear, project, publish
from . import policy, router, spec, tester
from .trace import Trace, check_pause


TERMINAL = {"closed", "merged"}
LOGIN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}")
SHA = re.compile(r"[a-f0-9]{40}")


def log(db, run_id, key, event, **details):
    db.execute("""INSERT INTO run_log(run_id,event_key,event,details) VALUES (%s,%s,%s,%s)
                  ON CONFLICT (run_id,event_key) DO NOTHING""", (run_id, key, event, Jsonb(details)))


def pages(request, path):
    for page in range(1, 11):
        rows = request(f"{path}?per_page=100&page={page}")
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError("Invalid GitHub response")
        yield from rows
        if len(rows) < 100:
            return
    raise ValueError("Feedback pagination limit reached")


def linear_comments(job):
    _, team, issue = job["id"].split(":", 2)
    if team != linear.configured_team() or job["repository"] != linear.configured_repository():
        raise PermissionError("Linear mapping changed")
    query = """query ReviewFeedback($id: String!, $after: String) {
      issue(id: $id) { id team { id } comments(first: 50, after: $after) {
        nodes { id body createdAt updatedAt user { id } }
        pageInfo { hasNextPage endCursor }
      } }
    }"""
    cursor = None
    for _ in range(10):
        data = linear.graphql(query, {"id": issue, "after": cursor}, linear.api_key(), 8)
        node = data["data"]["issue"]
        if data.get("errors") or node["id"] != issue or node["team"]["id"] != team:
            raise PermissionError("Linear issue identity mismatch")
        comments = node["comments"]
        yield from comments["nodes"]
        if not comments["pageInfo"]["hasNextPage"]:
            return
        cursor = comments["pageInfo"]["endCursor"]
        if not cursor:
            raise ValueError("Incomplete Linear comments")
    raise ValueError("Linear pagination limit reached")


def classify(body, trusted, review=None):
    if not trusted:
        return "ignored"
    if review == "CHANGES_REQUESTED":
        return "change"
    if review in ("APPROVED", "DISMISSED"):
        return "review"
    text = body.strip()
    if text == "/saarang recheck":
        return "recheck"
    if text.startswith("/saarang change ") and text.removeprefix("/saarang change ").strip():
        return "change"
    return "review"


class Delivery:
    def __init__(self, db, run_id, request=None):
        self.db = db
        self.run_id = run_id
        self.trace = Trace(db, run_id)
        self.plan = db.execute("SELECT * FROM planner_runs WHERE id=%s", (run_id,)).fetchone()
        if not self.plan or not self.plan["approved_by"] or policy.digest(self.plan["spec"]) != self.plan["spec_hash"]:
            raise PermissionError("Require a current, approved build")
        self.spec = self.plan["spec"]
        self.job = self.spec["request"]
        from . import requirements

        requirements.verify_plan(db, self.plan["scope"], self.job, self.spec, run_id=self.run_id)
        self.repo = self.job["repository"]
        self.base = "repos/" + self.repo
        self.branch = "saarang/" + run_id
        self.request = request or self.github
        self.active = lambda: True
        self.grants = self.authorize("github_watch")

    def github(self, path, body=None):
        if body is not None:
            self.authorize("github_publish")
            if self.request("user")["login"] != self.record()["actor"]:
                raise PermissionError("GitHub publisher changed")
        return project.github_request(path, self.active, body)

    def authorize(self, name):
        check_pause(self.db, self.run_id)
        grants = policy.resolve(self.db, self.plan["scope"], self.repo, agent="delivery")
        if policy.digest(grants) != self.spec["execution"].get("delivery_policy_hash"):
            raise PermissionError("Delivery policy changed")
        if name == "github_publish" and self.spec.get("source") == "local":
            raise PermissionError("Publication requires the current GitHub source policy")
        policy.require(grants, "delivery", "script")
        policy.require(grants, name, "tool")
        return grants

    def record(self):
        return self.db.execute("SELECT * FROM delivery_runs WHERE run_id=%s", (self.run_id,)).fetchone()

    def verified(self, result):
        if self.spec.get("required_host_acceptance") and not self.spec["execution"].get("host_walkthroughs"):
            raise PermissionError("Required independent host acceptance is not verified")
        if (result["status"] != "verified" or result["run_id"] != self.run_id
                or result["spec_hash"] != self.plan["spec_hash"] or result["base"] != self.spec["commit"]
                or not result["edits"] or policy.digest(result["edits"]) != result["candidate"]):
            raise PermissionError("Invalid build receipt")
        waves = self.db.execute("SELECT * FROM build_waves WHERE run_id=%s ORDER BY wave",
                                (self.run_id,)).fetchall()
        approved = self.spec["execution"]["waves"]
        if not waves or len(waves) != len(approved):
            raise PermissionError("Missing verified waves")
        for count, (wave, expected) in enumerate(zip(waves, approved), 1):
            receipts = wave["receipts"]
            if (wave["wave"] != count or policy.digest(wave["edits"]) != wave["digest"]
                    or len(receipts) != len(expected["handoffs"]) + 1
                    or not all(item["passed"] and item["review"]["passed"]
                               and item["candidate"] == item["review"]["candidate"] for item in receipts[:-1])
                    or not receipts[-1]["passed"] or not receipts[-1]["security"]["passed"]):
                raise PermissionError("Incomplete quality evidence")
            impact_receipt = receipts[-1].get("impact_regression", {})
            if (not self.spec["execution"].get("review_graph")
                    or impact_receipt.get("candidate") != receipts[-1].get("candidate")
                    or any(not item["review"].get("impact") for item in receipts[:-1])
                    or not self.db.execute("""
                        SELECT 1 FROM planner_steps WHERE run_id=%s AND step='integrate'
                        AND status='passed' AND details->>'wave'=%s AND details->>'receipts_digest'=%s
                        """, (self.run_id, str(count), policy.digest(receipts))).fetchone()):
                raise PermissionError("Missing or changed impact review and regression evidence")
        combined = {path: value for wave in waves for path, value in wave["edits"].items()}
        if combined != result["edits"]:
            raise PermissionError("Candidate differs from the verified waves")
        final = waves[-1]["receipts"][-1]
        if (set(final["acceptance_ids"]) != {c["id"] for c in self.spec["acceptance"]}
                or set(final["independent_cases"]) != set(self.spec["task_order"])
                or len(final.get("metrics", [])) != len(self.spec["metrics"])
                or not all(m["passed"] for m in final.get("metrics", []))):
            raise PermissionError("Missing acceptance, scenario or metric evidence")

        if self.spec.get("required_host_acceptance"):
            from . import host_walkthrough

            host_walkthrough.require(self.db, self.run_id, self.spec, result["candidate"], final["candidate"])

    def publish(self, build, result):
        self.authorize("github_publish")
        self.verified(result)
        if self.spec.get("hawkeye_script"):
            from . import hawkeye

            hawkeye.require(self.db, self.run_id)
        self.active = lambda: build.current_job() == self.job and time.monotonic() < build.deadline
        with self.trace.step("publish", candidate=result["candidate"]) as step:
            build.check(self.db)
            log(self.db, self.run_id, "verified", "build_verified", candidate=result["candidate"],
                waves=len(self.spec["execution"]["waves"]), checks=len(self.spec["acceptance"]))
            actor = self.request("user")["login"]
            repo = self.request(self.base)
            if (not LOGIN.fullmatch(actor) or repo["full_name"].lower() != self.repo or repo["archived"]
                    or not repo["permissions"]["push"]):
                raise PermissionError("GitHub account cannot publish to this repository")
            base_branch = repo["default_branch"]
            if not re.fullmatch(r"[A-Za-z0-9_./-]+", base_branch):
                raise ValueError("Invalid default branch")
            issue = self.spec.get("github_issue")
            if issue:
                ticket = self.request(f"{self.base}/issues/{issue}")
                if ticket["number"] != issue or "pull_request" in ticket or ticket["state"] != "open":
                    raise ValueError("Expected an open GitHub issue")
            if self.job["id"].startswith("linear:"):
                _, team, issue_id = self.job["id"].split(":", 2)
                if team != linear.configured_team() or self.repo != linear.configured_repository():
                    raise PermissionError("Linear mapping changed")
                ticket = linear.read_current(issue_id, self.active)
                if not ticket or (ticket.title, ticket.description) != (self.job["title"], self.job["description"]):
                    raise PermissionError("Linear issue changed")
            with self.db.transaction():
                self.db.execute("""INSERT INTO delivery_runs(run_id,repository,actor,branch,base_branch,candidate,status)
                                   VALUES (%s,%s,%s,%s,%s,%s,'prepared') ON CONFLICT DO NOTHING""",
                                (self.run_id, self.repo, actor, self.branch, base_branch, result["candidate"]))
                log(self.db, self.run_id, "intent", "publication_prepared", candidate=result["candidate"],
                    branch=self.branch, actor=actor, spec_hash=self.plan["spec_hash"])
            row = self.record()
            if not row or (row["actor"],row["candidate"],row["base_branch"]) != (actor,result["candidate"],base_branch):
                raise PermissionError("Publication intent changed")
            if row["pr_number"]:
                return self.summary(row)
            pull, remote_head = publish.lookup(self.request, self.repo, self.branch)
            head = row["head"]
            if pull and row["status"] != "pr_pending":
                raise PermissionError("Unexpected pull request for this branch")
            if remote_head and remote_head != head:
                raise PermissionError("Branch does not match the recorded commit")
            if head:
                publish.verify_commit(self.request, self.base, head, result["base"], result["edits"])
            if not pull:
                build.check(self.db)
                current = self.request(f"{self.base}/commits/{quote(base_branch, safe='')}")
                if current["sha"] != result["base"]:
                    raise PermissionError("Base branch moved before publication")
                if not head:
                    tree = self.request(self.base + "/git/trees", {
                        "base_tree": current["commit"]["tree"]["sha"],
                        "tree": [{"path": path, "type": "blob", "mode": "100644", "content": text}
                                 for path, text in sorted(result["edits"].items())]})
                    commit = self.request(self.base + "/git/commits", {
                        "message": self.job["title"], "tree": tree["sha"], "parents": [result["base"]]})
                    head = commit["sha"]
                    if not SHA.fullmatch(head):
                        raise ValueError("Invalid GitHub commit")
                    publish.verify_commit(self.request, self.base, head, result["base"], result["edits"])
                    with self.db.transaction():
                        self.db.execute("UPDATE delivery_runs SET head=%s,status='branch_pending' WHERE run_id=%s",
                                        (head, self.run_id))
                        log(self.db, self.run_id, "branch", "branch_intent", head=head)
                    build.check(self.db)
                    ref = self.request(self.base + "/git/refs", {"ref": "refs/heads/" + self.branch, "sha": head})
                    if ref["object"]["sha"] != head:
                        raise ValueError("GitHub branch was not confirmed")
                elif not remote_head:
                    raise ValueError("Unconfirmed branch. Reconcile on GitHub before continuing.")
                if row["status"] == "pr_pending":
                    raise ValueError("Unconfirmed PR. Reconcile on GitHub before continuing.")
                build.check(self.db)
                if self.request(f"{self.base}/commits/{quote(base_branch, safe='')}")["sha"] != result["base"]:
                    raise PermissionError("Base branch moved before PR creation")
                with self.db.transaction():
                    self.db.execute("UPDATE delivery_runs SET status='pr_pending' WHERE run_id=%s", (self.run_id,))
                    log(self.db, self.run_id, "pull", "pull_request_intent", head=head)
                body = f"Verified by Saarang against {result['base']}.\n\nCandidate {result['candidate']}."
                if issue:
                    body += f"\n\nRefs #{issue}"
                pull = self.request(self.base + "/pulls", {"head": self.branch, "base": base_branch,
                                    "title": self.job["title"], "body": body, "draft": False})
            self.check_pull(pull, self.record())
            if pull["state"] != "open":
                raise ValueError("Pull request is already closed")
            with self.db.transaction():
                self.db.execute("""UPDATE delivery_runs SET pr_number=%s,status='awaiting_review'
                                   WHERE run_id=%s""", (pull["number"], self.run_id))
                log(self.db, self.run_id, "opened", "awaiting_review", number=pull["number"], head=head)
            step.details["pr_number"] = pull["number"]
            return self.summary(self.record())

    def check_pull(self, pull, row, *, allow_moved=False):
        number = pull["number"]
        if (type(number) is not int or number < 1 or row["pr_number"] not in (None, number)
                or pull["html_url"].lower() != f"https://github.com/{self.repo}/pull/{number}"
                or pull["user"]["login"].lower() != row["actor"].lower()
                or pull["head"]["ref"] != self.branch or not SHA.fullmatch(pull["head"]["sha"])
                or (not allow_moved and pull["head"]["sha"] != row["head"])
                or pull["base"]["ref"] != row["base_branch"]
                or any(pull[side]["repo"]["full_name"].lower() != self.repo for side in ("base", "head"))
                or pull["state"] not in ("open", "closed") or pull.get("draft") is not False):
            raise PermissionError("Pull request identity or head changed")

    def summary(self, row):
        return {"run_id": self.run_id, "status": row["status"], "head": row["head"],
                "pr": f"https://github.com/{self.repo}/pull/{row['pr_number']}"}

    def followup(self, key, journal):
        """Materialize a reviewed proposal as a new, unapproved story exactly once."""
        from saarang.store import Store

        self.authorize("github_watch")
        row = self.db.execute("""SELECT requirement,job_id FROM delivery_followups
                                  WHERE run_id=%s AND event_key=%s""", (self.run_id, key)).fetchone()
        if not row:
            raise ValueError("Unknown follow-up")
        if row["job_id"] is not None:
            return row["job_id"]
        number = self.record()["pr_number"]
        title = f"Follow up on PR #{number}"
        source = f"Review of {self.repo} PR #{number}\n\n{row['requirement']}"
        identifier = str(UUID(hex=policy.digest([self.run_id, key])[:32], version=4))
        job = Store(journal).file_story(identifier, self.repo, title, source)
        with self.db.transaction():
            self.db.execute("UPDATE delivery_followups SET job_id=%s WHERE run_id=%s AND event_key=%s",
                            (job, self.run_id, key))
            self.db.execute("UPDATE delivery_feedback SET status='done' WHERE run_id=%s AND event_key=%s",
                            (self.run_id, key))
            log(self.db, self.run_id, "story:" + key, "followup_filed", job=job)
        return job

    def feedback(self, row, source, item, permissions):
        github = source != "linear"
        user = item.get("user") or {}
        author = user.get("login" if github else "id") or "unknown"
        human = github and user.get("type") == "User" and LOGIN.fullmatch(author)
        if human and author not in permissions:
            access = self.request(f"{self.base}/collaborators/{author}/permission")
            permissions[author] = access["permission"] in ("admin", "maintain", "write")
        trusted = bool(human and permissions[author])
        review = item.get("state") if source == "review" else None
        if review and (item.get("commit_id") != row["head"] or author.lower() == row["actor"].lower()):
            trusted = False
        body = item.get("body") or ""
        action = classify(body, trusted, review)
        if not github:
            action = "review"
        if trusted and source == "inline" and body.strip() and action == "review":
            action = "change"
        requirement = body.strip().removeprefix("/saarang change ").strip()
        unsafe = action == "change" and (not requirement or len(requirement) > 3000
                                        or intake_review.findings(self.job["title"], requirement))
        ref = str(item["id"])
        body_hash = policy.digest(body)
        key = policy.digest([source, ref, body_hash, review])
        with self.db.transaction():
            added = self.db.execute("""INSERT INTO delivery_feedback VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                      ON CONFLICT DO NOTHING RETURNING event_key""",
                      (self.run_id, key, source, author, ref, body_hash, action,
                       "blocked" if unsafe else "pending" if action in ("change", "recheck") else "done")).fetchone()
            if added:
                log(self.db, self.run_id, key, "feedback", source=source, author=author,
                    reference=ref, action=action, review=review, trusted=trusted)
                if action == "change" and not unsafe:
                    self.db.execute("""INSERT INTO delivery_followups(run_id,event_key,requirement)
                                       VALUES (%s,%s,%s)""", (self.run_id, key, requirement))
                    log(self.db, self.run_id, "followup:" + key, "followup_queued", reference=ref, key_id=key)
        return action, trusted

    def recheck(self):
        """Repeat QA against the verified snapshot, never against untrusted comment content."""
        with self.trace.step("recheck") as step:
            self.authorize("github_watch")
            grants = policy.resolve(self.db, self.plan["scope"], self.repo, agent="tester")
            execution = self.spec["execution"]
            if policy.digest(grants) != execution["quality_policy_hashes"]["tester"]:
                raise PermissionError("Tester policy changed")
            policy.require(grants, "tester", "script")
            _, base, files = project.context(self.repo, grants["paths"], self.active, max_bytes=128000)
            if base != self.spec["commit"]:
                raise PermissionError("Base moved. Replan before rechecking.")
            waves = self.db.execute("SELECT * FROM build_waves WHERE run_id=%s ORDER BY wave",
                                    (self.run_id,)).fetchall()
            if len(waves) != len(execution["waves"]):
                raise PermissionError("Missing verified waves")
            for wave in waves:
                if policy.digest(wave["edits"]) != wave["digest"]:
                    raise PermissionError("Stored wave changed")
                files.update(wave["edits"])
            if policy.digest(files) != waves[-1]["receipts"][-1]["candidate"]:
                raise PermissionError("Verified snapshot changed")
            units = [unit for wave in waves for receipt in wave["receipts"][:-1] for unit in receipt["unit_tests"]]
            tasks = [task for wave in execution["waves"] for task in wave["handoffs"]]
            targets = [spec.Metric.model_validate(item) for item in self.spec["metrics"]]
            skills = router.instructions(grants, self.spec["kind"], self.spec["developer_context"], role="tester")
            result = tester.verify(self.db, self.run_id, grants, *skills, tasks, files, units, targets, True)
            if not result["passed"]:
                raise ValueError("QA recheck failed")
            step.details.update(candidate=result["candidate"], checks=result["checks"])

    def watch(self, recheck=None):
        row = self.record()
        if not row or not row["pr_number"]:
            raise ValueError("No published pull request to monitor")
        if row["status"] in TERMINAL:
            return self.summary(row)
        self.authorize("github_watch")
        with self.trace.step("watch", pr_number=row["pr_number"]) as step:
            pull = self.request(f"{self.base}/pulls/{row['pr_number']}")
            self.check_pull(pull, row, allow_moved=True)
            number = row["pr_number"]
            sources = [("pr", f"{self.base}/issues/{number}/comments"),
                       ("inline", f"{self.base}/pulls/{number}/comments"),
                       ("review", f"{self.base}/pulls/{number}/reviews")]
            issue = self.spec.get("github_issue")
            if issue:
                sources.append(("issue", f"{self.base}/issues/{issue}/comments"))
            permissions, reviews = {}, {}
            for source, path in sources:
                for item in pages(self.request, path):
                    if source == "issue" and datetime.fromisoformat(item["created_at"]) < row["created_at"]:
                        continue
                    action, trusted = self.feedback(row, source, item, permissions)
                    if source == "review" and trusted and item["state"] in ("APPROVED","CHANGES_REQUESTED","DISMISSED"):
                        reviews[item["user"]["login"]] = item["state"]
            if self.job["id"].startswith("linear:"):
                for item in linear_comments(self.job):
                    if datetime.fromisoformat(item["createdAt"]) >= row["created_at"]:
                        self.feedback(row, "linear", item, permissions)
            pending = self.db.execute("""SELECT event_key,action,status FROM delivery_feedback
                             WHERE run_id=%s AND status<>'done'""", (self.run_id,)).fetchall()
            status = "awaiting_review"
            if "APPROVED" in reviews.values():
                status = "approved"
            if "CHANGES_REQUESTED" in reviews.values() or any(item["action"] == "change" for item in pending):
                status = "changes_requested"
            if pull["state"] == "closed":
                status = "merged" if pull.get("merged_at") else "closed"
            elif pull["head"]["sha"] != row["head"] or pull["base"]["sha"] != self.spec["commit"]:
                status = "blocked"
            else:
                for item in pending:
                    if item["action"] == "recheck" and item["status"] == "pending":
                        try:
                            (recheck or self.recheck)()
                        except Exception as error:
                            status = "blocked"
                            outcome = "blocked"
                            log(self.db, self.run_id, "recheck:" + item["event_key"], "recheck_failed",
                                reason=type(error).__name__)
                        else:
                            outcome = "done"
                            log(self.db, self.run_id, "recheck:" + item["event_key"], "recheck_passed", head=row["head"])
                        self.db.execute("""UPDATE delivery_feedback SET status=%s
                            WHERE run_id=%s AND event_key=%s""", (outcome, self.run_id, item["event_key"]))
                if any(item["status"] == "blocked" for item in pending):
                    status = "blocked"
            with self.db.transaction():
                self.db.execute("""UPDATE delivery_runs SET status=%s,last_poll=clock_timestamp(),
                    closed_at=CASE WHEN %s THEN clock_timestamp() ELSE NULL END WHERE run_id=%s""",
                    (status, status in TERMINAL, self.run_id))
                if status != row["status"]:
                    log(self.db, self.run_id, "state:" + str(time.time_ns()), status, head=pull["head"]["sha"],
                        verified_head=row["head"])
                if status in TERMINAL:
                    self.learn(status, number)
            step.details.update(status=status, pending=len(pending))
            return self.summary(self.record())

    def learn(self, status, number):
        counts = self.db.execute("""SELECT action,count(*) AS n FROM delivery_feedback
                                   WHERE run_id=%s GROUP BY action""", (self.run_id,)).fetchall()
        changes = sum(row["n"] for row in counts if row["action"] == "change")
        failures = self.db.execute("""SELECT details->'route'->>'model' AS model, count(*) AS n
            FROM planner_steps WHERE run_id=%s AND step='implement' AND status='failed'
            GROUP BY 1 ORDER BY 1""", (self.run_id,)).fetchall()
        lesson = f"PR #{number} ended {status} with {changes} change requests."
        if changes:
            lesson += " Compare the review requests with the acceptance cases before reusing this plan."
        if failures:
            lesson += " Failed implementation attempts by model: " + ", ".join(
                f"{item['model']} ({item['n']})" for item in failures) + ". Check routing before repeating this work."
        row = self.db.execute("""INSERT INTO learnings(scope,agent,topic,lesson,evidence)
                           VALUES (%s,'planner','delivery',%s,%s) RETURNING id""",
                        (self.plan["scope"], lesson, f"https://github.com/{self.repo}/pull/{number}")).fetchone()
        log(self.db, self.run_id, "learning", "learning_proposed", changes=changes, outcome=status,
            learning_id=row["id"])
