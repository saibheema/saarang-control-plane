"""Draft PR publication, refresh and Linear comment methods for Store."""
import json
import time
import uuid

from . import linear, project, publish
from .store_common import Conflict, approval, can_continue_draft, digest, event, event_fields, find


class PublishStoreMixin:
    def publication_receipt(self, db, row):
        receipt = db.execute("SELECT detail FROM events WHERE job=? AND kind='draft' "
                             "ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
        return event_fields(receipt["detail"]) if receipt else {}

    def comment_approval(self, row, generation, source, body, identifier=None):
        return digest(["post verification", approval(row, generation), source["ticket"].fingerprint(),
                       source["repository"], row["pr"], body, identifier])

    def linear_comment(self, job_id, expected, reconcile=False, acknowledge=False):
        with self.transaction() as db:
            machine = self._machine(db)
            row = find(db, job_id)
            source = self.linear_input(db, row)
            if (not source or row["state"] != "draft"
                    or source["repository"] != linear.configured_repository()
                    or source["ticket"].team != linear.configured_team()):
                raise Conflict("Refresh the original Linear issue and draft")
            ticket = source["ticket"]
            key = (job_id, row["revision"])
            if reconcile and approval(row, machine["generation"]) != expected:
                raise Conflict("Refresh the pending comment")
            record = db.execute("SELECT * FROM linear_comments WHERE job=? AND revision=?", key).fetchone()
            if record:
                if record["status"] == "confirmed":
                    return
                if reconcile and record["status"] != "pending":
                    raise Conflict("Only pending comments can be checked")
                if not reconcile and record["status"] != "absent":
                    raise Conflict("Check the pending comment before taking another action")
                identifier, body = record["id"], record["body"]
                if record["binding"] != digest([ticket.fingerprint(), source["repository"], identifier, body]):
                    raise Conflict("The reserved comment changed")
            elif reconcile:
                raise Conflict("No pending Linear comment")
            if not reconcile:
                if not linear.comments_enabled() or machine["mode"] != "on":
                    raise Conflict("Enable verification comments and turn On before posting")
                body = self.verification_summary(db, row, source)
                if record and record["body"] != body:
                    raise Conflict("The summary differs from the original reserved comment")
                if expected != self.comment_approval(row, machine["generation"], source, body,
                                                      record["id"] if record else None):
                    raise Conflict("The verification summary changed. Review it again.")
                expected = approval(row, machine["generation"])
                identifier = record["id"] if record else str(uuid.uuid4())
        confirmed = True
        if reconcile:
            confirmed = linear.verification_comment(ticket, identifier, body, reconcile=True, allow_absent=acknowledge)
        else:
            expected = self.refresh_pr(job_id, expected)
            if linear.read_current(ticket.id) != ticket:
                raise Conflict("The Linear issue changed before posting")
            if record and linear.verification_comment(ticket, identifier, body, reconcile=True, allow_absent=True):
                raise Conflict("The original comment exists. Check it before proceeding.")
            with self.transaction() as db:
                if self.verification_summary(db, find(db, job_id), source) != body:
                    raise Conflict("Review the refreshed draft before posting")

            def authorize():
                with self.transaction() as db:
                    machine = self._machine(db)
                    row = find(db, job_id)
                    if (self.stop_requested.is_set() or machine["mode"] != "on"
                            or approval(row, machine["generation"]) != expected
                            or source != self.linear_input(db, row)
                            or body != self.verification_summary(db, row, source)):
                        raise Conflict("The approved summary changed or posting stopped")
                    binding = digest([ticket.fingerprint(), source["repository"], identifier, body])
                    if record:
                        reserved = db.execute("UPDATE linear_comments SET status='pending' WHERE job=? AND revision=? "
                                              "AND id=? AND status='absent'", (*key, identifier))
                    else:
                        reserved = db.execute("INSERT OR IGNORE INTO linear_comments VALUES (?,?,?,?,?,'pending')",
                                              (*key, identifier, body, binding))
                    if not reserved.rowcount:
                        raise Conflict("A comment is already reserved")
                    db.execute("UPDATE jobs SET nonce=? WHERE id=?", (uuid.uuid4().hex, job_id))
                    event(db, job_id, "Linear comment reserved", {"id": identifier, "revision": key[1]})
                if self.stop_requested.is_set():
                    raise linear.PreflightError("Posting stopped before dispatch")

            with self.dispatch_lock:
                if self.stop_requested.is_set():
                    raise Conflict("Posting stopped before dispatch")
                try:
                    linear.verification_comment(ticket, identifier, body, reconcile=False, authorize=authorize)
                except linear.PreflightError:
                    # The child received no payload. Only this unsent ID may be released.
                    with self.transaction() as db:
                        if record:
                            cancelled = db.execute("UPDATE linear_comments SET status='absent' WHERE job=? AND revision=? "
                                                   "AND id=? AND status='pending'", (*key, identifier))
                        else:
                            cancelled = db.execute("DELETE FROM linear_comments WHERE job=? AND revision=? "
                                                   "AND id=? AND status='pending'", (*key, identifier))
                        if cancelled.rowcount:
                            event(db, job_id, "Linear comment cancelled", {"id": identifier})
                    raise
        with self.transaction() as db:
            status = "confirmed" if confirmed else "absent"
            if reconcile and approval(find(db, job_id), self._machine(db)["generation"]) != expected:
                raise Conflict("The pending comment changed during lookup. Refresh before checking again.")
            if db.execute("UPDATE linear_comments SET status=? WHERE job=? AND revision=? "
                          "AND id=? AND status<>'confirmed'", (status, *key, identifier)).rowcount:
                db.execute("UPDATE jobs SET nonce=? WHERE id=?", (uuid.uuid4().hex, job_id))
                event(db, job_id, "Linear comment " + status, {"id": identifier, "revision": key[1]})

    def refresh_pr(self, job_id, expected, check_ci=False):
        """Recheck a linked PR without authorizing repository writes or reopening a job."""
        with self.transaction() as db:
            row = find(db, job_id)
            if row["state"] != "draft" or approval(row, self._machine(db)["generation"]) != expected:
                raise Conflict("Refresh the job before checking the PR")
            previous = self.publication_receipt(db, row)
            if check_ci and not previous.get("app_id"):
                raise publish.PublicationError("GitHub CI requires the original publishing App ID")
            if check_ci or previous.get("ci"):
                # Commit invalidation before configuration checks and remote reads.
                db.execute("UPDATE jobs SET nonce=? WHERE id=?", (uuid.uuid4().hex, job_id))
                event(db, job_id, "CI requested", {"head": previous.get("head")})
                expected = approval(find(db, job_id), self._machine(db)["generation"])
        policy = publish.ci_policy() if check_ci else None
        if check_ci and not policy:
            raise Conflict("Configure required GitHub checks first")
        with self.transaction() as db:
            row = find(db, job_id)
            if approval(row, self._machine(db)["generation"]) != expected:
                raise Conflict("The job changed during the PR check")
            source = self.linear_input(db, row)
            if not source or source["repository"] != linear.configured_repository() or not publish.enabled():
                raise Conflict("Restore the original publication configuration")
            ticket = source["ticket"]
            if ticket.team != linear.configured_team():
                raise Conflict("Restore the original Linear team")
            plan, evidence = json.loads(row["plan"]), json.loads(row["evidence"])
            approved = digest([plan, evidence])
            branch = "saarang/" + digest([row["ticket"], row["revision"], approved])[:24]
            if (previous.get("digest") != approved or previous.get("pr") != row["pr"]
                    or previous.get("branch", branch) != branch
                    or previous.get("bot", publish.bot_login()) != publish.bot_login()):
                raise Conflict("Check the original publication receipt")
            head = previous.get("head")
            if not head:
                sent = db.execute("SELECT detail FROM events WHERE job=? AND kind='draft requested' "
                                  "ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
                head = event_fields(sent["detail"]).get("head") if sent else None
            if not head:
                raise Conflict("The original draft head is missing")
            publish.validate(plan, evidence, source["repository"])

        def active():
            with self.transaction() as db:
                return approval(find(db, job_id), self._machine(db)["generation"]) == expected

        prior = {"head": head, "pr_sent": 1, "app_id": previous.get("app_id"), "pr": previous["pr"]}
        receipt = publish.draft(ticket, plan, evidence, branch, active, None, prior,
                                self.dispatch_lock, reconcile=True, linked=True, policy=policy)
        if previous.get("pr_status") == "merged" and receipt["pr_status"] != "merged":
            raise Conflict("A merged PR cannot return to an earlier state")
        if receipt["pr"] != previous["pr"]:
            raise Conflict("GitHub returned a different pull request")
        with self.transaction() as db:
            machine = self._machine(db)
            if approval(find(db, job_id), machine["generation"]) != expected:
                raise Conflict("The job changed during the PR check")
            if check_ci and policy != publish.ci_policy():
                raise Conflict("The required GitHub checks changed")
            db.execute("UPDATE jobs SET nonce=? WHERE id=?", (uuid.uuid4().hex, job_id))
            receipt["digest"] = approved
            if "ci" in receipt:
                receipt["ci"]["checked_at"] = time.time()
            event(db, job_id, "draft", receipt)
            if "ci" in receipt:
                event(db, job_id, "CI " + receipt["ci"]["status"],
                      {"head": head, "receipt": digest([job_id, row["revision"], receipt])})
            return approval(find(db, job_id), machine["generation"])

    def draft_intent(self, db, row, plan, evidence):
        record = db.execute("SELECT * FROM draft_intents WHERE job=?", (row["id"],)).fetchone()
        if not record:
            raise Conflict("Missing publication intent")
        intent = dict(record)
        if intent.get("bot") and intent["bot"] != publish.bot_login():
            raise Conflict("Restore the original GitHub App before continuing")
        if intent["revision"] != row["revision"] or intent["digest"] != digest([plan, evidence]):
            raise Conflict("The publication no longer matches the approved candidate")
        if intent["branch"] != "saarang/" + digest([row["ticket"], row["revision"], intent["digest"]])[:24]:
            raise Conflict("The publication branch differs from the approved intent")
        return intent

    def check_draft_continuation(self, db, row):
        if row["state"] != "publication_pending":
            raise Conflict("Check the pending draft before continuing.")
        if not row["ticket"].startswith("linear:") or not self.linear_input(db, row):
            raise Conflict("Missing Linear revision metadata")
        intent = self.draft_intent(db, row, json.loads(row["plan"]), json.loads(row["evidence"]))
        if not publish.enabled() or not can_continue_draft(intent):
            raise Conflict("Check the recorded branch before continuing")
        return intent

    def queued_intent(self, db, row, plan, evidence):
        if not publish.enabled():
            raise Conflict("Enable GitHub App publication before reconciling")
        intent = self.draft_intent(db, row, plan, evidence)
        action = row["previous"]
        queued = db.execute("SELECT detail FROM events WHERE job=? AND kind='publish_pending' "
                            "ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
        if (not queued or event_fields(queued["detail"]).get("action") != action
                or action not in ("publish", "continue_draft", "reconcile")
                or (action == "reconcile" and intent["pr_sent"] not in (1, 2, 3))
                or (action == "publish" and (intent["head"] or intent["pr_sent"]))
                or (action == "continue_draft" and not can_continue_draft(intent))):
            raise Conflict("The draft intent differs from the approved action")
        return intent

    def _publish(self, row, ticket, repository, active, approved_intent):
        plan = json.loads(row["plan"])
        evidence = json.loads(row["evidence"])
        publish.validate(plan, evidence, repository)
        with self.transaction() as db:
            intent = self.queued_intent(db, row, plan, evidence)
            if intent != approved_intent:
                raise Conflict("Draft intent changed during publication")

        action = row["previous"]
        if action != "reconcile":
            project.check_settings(plan)

        def checkpoint(head, pr_sent, check_remote):
            if linear.read_current(ticket.id, active) != ticket:
                raise Conflict("The issue changed before the GitHub write")
            project.check_settings(plan)
            check_remote()
            if linear.read_current(ticket.id, active) != ticket:
                raise Conflict("The issue changed during the final GitHub check")
            project.check_settings(plan)
            check_remote()
            if not active():
                raise Conflict("Publication stopped")
            with self.transaction() as db:
                if self.stop_requested.is_set() or find(db, row["id"])["claim"] != row["claim"]:
                    raise Conflict("Publication stopped")
                db.execute("UPDATE draft_intents SET head=?,pr_sent=? WHERE job=?",
                           (head, pr_sent, row["id"]))
                event(db, row["id"], "draft requested" if pr_sent else "branch requested", {"head": head})

        receipt = publish.draft(ticket, plan, evidence, intent["branch"], active, checkpoint, intent,
                                self.dispatch_lock, reconcile=action == "reconcile")
        return {**receipt, "digest": intent["digest"]}
