"""Linear intake, creation recovery and sync methods for Store."""
from datetime import datetime
import json
import re
import time
from types import SimpleNamespace
import uuid

from . import intake_review, linear
from .store_common import Conflict, approval, digest, encode, event


class LinearStoreMixin:
    def create_linear(self, issue_id, title, description, active=None, retries=None):
        """A stable UUID survives a lost create response, even across a desktop restart."""
        team, repository = linear.configured_team(), linear.configured_repository()
        mapping = linear.writer_mapping()
        if not mapping:
            raise Conflict("Enable Linear issue creation for the configured team")
        if not isinstance(issue_id, str) or str(uuid.UUID(issue_id, version=4)) != issue_id:
            raise ValueError("Use a valid issue creation ID")
        if not isinstance(title, str) or not isinstance(description, str):
            raise ValueError("Enter a title and acceptance criteria")
        title, description = title.strip(), description.strip()
        if re.search(r"[\ud800-\udfff]", title + description):
            raise ValueError("Enter valid Unicode text for the issue")
        if not title or len(title) > 250 or not description or len(title) + len(description) + 2 > 4000:
            raise ValueError("Enter a title and acceptance criteria within 4,000 characters")
        intake_review.require_safe(title, description)
        fingerprint = digest([team, repository, title, description])
        with self.transaction() as db:
            # Acknowledged requests retain their identity even if the retry token is missing.
            retry = db.execute("""SELECT c.id,r.token FROM linear_creations c LEFT JOIN linear_retries r ON c.id=r.id
                                  WHERE c.fingerprint=? AND (c.sent=2 OR (c.sent=0 AND r.id IS NOT NULL))
                                  AND c.job IS NULL""", (fingerprint,)).fetchone()
            if retry:
                if not retry["token"] or retries != {retry["id"]: retry["token"]}:
                    raise Conflict("Refresh the Linear request before retrying")
                issue_id = retry["id"]
            elif retries:
                raise Conflict("The retry belongs to a different request. Refresh the Linear form.")
            existing = db.execute("SELECT * FROM linear_creations WHERE id=?", (issue_id,)).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise Conflict("This issue creation ID refers to a different request")
                if existing["job"]:
                    return existing["job"]
                if existing["sent"] != 1 and existing["mapping"] != encode(mapping):
                    raise Conflict("Restore the original Linear label and state mapping")
            else:
                prior = db.execute("SELECT id,job,sent FROM linear_creations WHERE fingerprint=?",
                                   (fingerprint,)).fetchone()
                if prior:
                    if prior["job"]:
                        return prior["job"]
                    if prior["sent"]:
                        raise Conflict("Check issue " + prior["id"] + " before resubmitting this request")
                    db.execute("DELETE FROM linear_creations WHERE id=? AND sent=0", (prior["id"],))
                db.execute("INSERT INTO linear_creations(id,fingerprint,repository,mapping,sent) VALUES (?,?,?,?,0)",
                           (issue_id, fingerprint, repository, encode(mapping)))
                db.execute("INSERT INTO linear_creation_scope VALUES (?,?,?)",
                           (issue_id, team, digest([issue_id, team, repository, fingerprint, mapping])))
        if existing and existing["sent"] == 1:
            return self.recover_creation(issue_id)
        if retry and not linear.run_preview(team, issue_id, absence=True):
            return self.recover_creation(issue_id)

        authorized = False
        def authorize():
            nonlocal authorized
            if retry and not linear.run_preview(team, issue_id, absence=True):
                return False
            with self.transaction() as db:
                if active and not active():
                    raise Conflict("Runner is shutting down")
                item = self.creation_record(db, issue_id)
                if not item["binding"]:
                    raise Conflict("The creation lacks a verified team mapping")
                if retry and not db.execute("DELETE FROM linear_retries WHERE id=? AND token=?",
                                            (issue_id, retry["token"])).rowcount:
                    raise Conflict("Retry authorization changed")
                if db.execute("""UPDATE linear_creations SET sent=1 WHERE id=? AND sent=? AND fingerprint=?
                                 AND mapping=? AND repository=?""",
                              (issue_id, existing["sent"] if retry else 0, fingerprint,
                               encode(mapping), repository)).rowcount != 1:
                    raise Conflict("The issue creation is already in progress")
            authorized = True
            if active and not active():
                raise linear.PreflightError("The desktop closed before approving the mutation")

        try:
            ticket = linear.write_issue(team, issue_id, title, description, authorize)
        except linear.PreflightError:
            with self.transaction() as db:
                if retry:
                    db.execute("UPDATE linear_creations SET sent=2 WHERE id=? AND job IS NULL", (issue_id,))
                    db.execute("INSERT OR IGNORE INTO linear_retries VALUES (?,?)", (issue_id, uuid.uuid4().hex))
                else:
                    db.execute("DELETE FROM linear_creations WHERE id=? AND job IS NULL AND sent=? AND fingerprint=?",
                               (issue_id, int(authorized), fingerprint))
            raise
        if ticket is None and retry and not authorized:
            return self.recover_creation(issue_id)
        return self.finish_creation(issue_id, ticket, repository, fingerprint, mapping)

    def creation_record(self, db, issue_id):
        item = db.execute("""SELECT c.*,s.binding,s.team FROM linear_creations c
                             LEFT JOIN linear_creation_scope s ON s.id=c.id WHERE c.id=?""",
                          (issue_id,)).fetchone()
        if not item or item["repository"] != linear.configured_repository():
            raise Conflict("Check the original repository mapping")
        if item["mapping"] and not item["binding"]:
            raise Conflict("The original Linear creation mapping could not be verified")
        if item["binding"] is not None:
            expected = digest([issue_id, item["team"], item["repository"], item["fingerprint"],
                               json.loads(item["mapping"])])
            if item["team"] != linear.configured_team() or item["binding"] != expected:
                raise Conflict("The original Linear creation mapping could not be verified")
        return item

    def acknowledge_creation(self, issue_id):
        """Resolve a possibly sent request only after an explicit, read-only absence check."""
        with self.transaction() as db:
            item = self.creation_record(db, issue_id)
            if item["job"] or item["sent"] != 1 or not item["binding"]:
                raise Conflict("Check the original creation record before confirming absence")
        if not linear.run_preview(item["team"], issue_id, absence=True):
            raise Conflict("The issue exists in Linear. Check its status before importing.")
        with self.transaction() as db:
            if self.creation_record(db, issue_id) != item:
                raise Conflict("The creation changed during the absence check")
            db.execute("UPDATE linear_creations SET sent=2 WHERE id=?", (issue_id,))
            db.execute("INSERT INTO linear_retries VALUES (?,?)", (issue_id, uuid.uuid4().hex))
            event(db, None, "Linear issue absence confirmed", {"id": issue_id, "team": item["team"]})

    def recover_creation(self, issue_id):
        with self.transaction() as db:
            item = self.creation_record(db, issue_id)
            if item["job"]:
                return item["job"]
            if not item["sent"] and not db.execute("SELECT 1 FROM linear_retries WHERE id=?", (issue_id,)).fetchone():
                raise Conflict("Resubmit the original issue to start creation")
        if not item["mapping"]:
            raise Conflict("This older request lacks its original mapping. Verify and import the issue in Linear.")
        mapping = json.loads(item["mapping"])
        return self.finish_creation(issue_id, linear.read_current(issue_id), item["repository"], item["fingerprint"],
                                    mapping)

    def finish_creation(self, issue_id, ticket, repository, fingerprint, mapping):
        if (not ticket or ticket.id != issue_id or
                digest([ticket.team, repository, ticket.title, ticket.description]) != fingerprint or
                not ticket.state_id or not ticket.label_id or
                mapping != {"state": ticket.state_id, "label": ticket.label_id}):
            raise Conflict("Creation is unconfirmed. Check the issue in Linear.")
        return self.import_linear(ticket, repository, creation=issue_id)

    def import_linear(self, ticket, repository, creation=None, sync_guard=None, receipt=None):
        """Bind a provider revision and queue transition in the same transaction."""
        if ticket.team != linear.configured_team() or repository != linear.configured_repository() or not repository:
            raise Conflict("Check the Linear team and repository mapping")
        intake_review.require_safe(ticket.title, ticket.description or "")
        identity = f"{ticket.team}:{ticket.id}"
        task = ticket.title + ("\n\n" + ticket.description if ticket.description else "")
        # Refresh a closed receipt before using it to unlock a newer revision.
        refreshed = None
        with self.transaction() as db:
            self.check_sync(db, sync_guard)
            prior_job = db.execute("SELECT * FROM jobs WHERE ticket=?", ("linear:" + identity,)).fetchone()
            if prior_job and prior_job["pr"] and self.publication_receipt(db, prior_job).get("pr_status") == "closed":
                prior = self.linear_input(db, prior_job)
                if prior and prior["ticket"] != ticket:
                    refreshed = approval(prior_job, self._machine(db)["generation"])
        if refreshed:
            if sync_guard:
                raise Conflict("Refresh the closed PR before importing a newer issue")
            refreshed = self.refresh_pr(prior_job["id"], refreshed)
        with self.dispatch_lock, self.transaction() as db:
            self.check_sync(db, sync_guard)
            if receipt:
                db.execute("INSERT OR IGNORE INTO inbox_acknowledgements VALUES (?,?,?,?,?)",
                           (receipt[0], ticket.team, repository, ticket.id, receipt[1]))
            pending = db.execute("SELECT 1 FROM linear_creations WHERE id=? AND job IS NULL",
                                 (ticket.id,)).fetchone()
            if pending:
                item = self.creation_record(db, ticket.id)
                retry = db.execute("SELECT 1 FROM linear_retries WHERE id=?", (ticket.id,)).fetchone()
                if ((not item["sent"] and not retry) or (not item["mapping"] and creation) or
                        item["fingerprint"] != digest([ticket.team, repository, ticket.title, ticket.description])
                        or (item["mapping"] and
                            json.loads(item["mapping"]) != {"state": ticket.state_id, "label": ticket.label_id})):
                    raise Conflict("Verify the pending Linear creation before importing this issue")
                creation = ticket.id
                if item["sent"] != 1:
                    db.execute("UPDATE linear_creations SET sent=1 WHERE id=?", (creation,))
                    db.execute("DELETE FROM linear_retries WHERE id=?", (creation,))
            def link_creation(job):
                if creation and db.execute("UPDATE linear_creations SET job=? WHERE id=? AND sent=1",
                                           (job, creation)).rowcount != 1:
                    raise Conflict("Issue creation record changed before import")

            current = db.execute("SELECT * FROM jobs WHERE ticket=?", ("linear:" + identity,)).fetchone()
            revision = 1
            if current:
                if db.execute("SELECT 1 FROM draft_intents WHERE job=?", (current["id"],)).fetchone():
                    raise Conflict("Reconcile the existing draft before importing a revision")
                prior = self.linear_input(db, current)
                if not prior or prior["repository"] != repository:
                    raise Conflict("The issue is already mapped to another repository")
                previous = prior["ticket"]
                if previous == ticket:
                    link_creation(current["id"])
                    return current["id"]
                if db.execute("SELECT 1 FROM linear_comments WHERE job=? AND status='pending'", (current["id"],)).fetchone():
                    raise Conflict("Check the pending Linear comment before importing another revision")
                def timestamp(value):
                    return datetime.fromisoformat(value.replace("Z", "+00:00"))
                if timestamp(ticket.updated_at) <= timestamp(previous.updated_at):
                    raise Conflict("Stale or conflicting Linear issue. Refresh the preview.")
                revision = current["revision"] + 1
                if current["pr"]:
                    receipt = self.publication_receipt(db, current)
                    if (receipt.get("pr_status") != "closed" or receipt.get("pr") != current["pr"]
                            or refreshed != approval(current, self._machine(db)["generation"])):
                        raise Conflict("Published ticket requires a follow-up")
                    event(db, current["id"], "closed PR archived", {"revision": current["revision"], **receipt})
                    db.execute("DELETE FROM publications WHERE job=?", (current["id"],))
                    db.execute("UPDATE jobs SET pr=NULL WHERE id=?", (current["id"],))
            job = self._file(task, identity, revision, None, "linear", "local", db)
            self._pin_profile(db, job, repository)
            db.execute("INSERT INTO linear_inputs VALUES (?,?,?,?)",
                       (job, revision, repository, encode(vars(ticket))))
            link_creation(job)
            event(db, job, "Linear import", {"identifier": ticket.identifier, "revision": revision,
                                             "repository": repository, "updated_at": ticket.updated_at})
            return job

    def check_sync(self, db, guard):
        if guard:
            epoch, deadline, automatic = guard
            machine = self._machine(db)
            if (epoch != self.sync_epoch or time.monotonic() >= deadline
                    or (self.stop_requested.is_set() and machine["mode"] != "off")
                    or (automatic and machine["mode"] != "on")):
                raise Conflict("Inbox sync stopped. Retry when ready.")

    def linear_queue(self, team, repository):
        with self.transaction() as db:
            rows = db.execute("""SELECT jobs.ticket,jobs.revision FROM jobs JOIN linear_inputs
                                 ON jobs.id=linear_inputs.job AND jobs.revision=linear_inputs.revision
                                 WHERE linear_inputs.repository=? AND jobs.ticket LIKE ?
                                 AND jobs.state IN ('queued','planning','approved','building','design','review','blocked')""",
                              (repository, f"linear:{team}:%"))
            return {row["ticket"].split(":", 2)[2]: row["revision"] for row in rows}

    def hold_ineligible(self, team, repository, issue, sync_guard=None, worker=None, receipt=None,
                        expected_revision=None):
        """Revoke active work when an issue leaves the eligible Linear queue."""
        with self.dispatch_lock, self.transaction() as db:
            self.check_sync(db, sync_guard)
            if receipt:
                db.execute("INSERT OR IGNORE INTO inbox_acknowledgements VALUES (?,?,?,?,?)",
                           (receipt[0], team, repository, issue, receipt[1]))
            row = db.execute("SELECT * FROM jobs WHERE ticket=?", (f"linear:{team}:{issue}",)).fetchone()
            if not row or row["state"] not in ("queued", "planning", "approved", "building", "design", "review", "blocked"):
                return
            if expected_revision is not None and row["revision"] != expected_revision:
                raise Conflict("The issue changed during the Linear lookup")
            if worker and (row["claim"], row["revision"], row["state"]) != worker:
                if row["claim"] == worker[0] and row["revision"] != worker[1]:
                    db.execute("UPDATE jobs SET claim=NULL WHERE id=?", (row["id"],))
                    event(db, row["id"], "superseded", worker[1])
                return
            source = self.linear_input(db, row)
            if not source or source["repository"] != repository:
                raise Conflict("Check the original repository mapping")
            db.execute("""UPDATE jobs SET state='held',previous='queued',claim=NULL,nonce=?,plan=NULL,evidence=NULL
                          WHERE id=?""", (uuid.uuid4().hex, row["id"]))
            event(db, row["id"], "held", {"error": "Issue is no longer eligible in Linear."})

    @staticmethod
    def repository_input(db, row):
        if not row["ticket"].startswith("story:"):
            return LinearStoreMixin.linear_input(db, row)
        story = db.execute("SELECT repository FROM stories WHERE job=?", (row["id"],)).fetchone()
        if not story:
            raise Conflict("Missing story repository")
        title, _, description = row["task"].partition("\n\n")
        return {"repository": story["repository"], "ticket": SimpleNamespace(title=title, description=description)}

    @staticmethod
    def linear_input(db, row):
        item = db.execute("SELECT repository,ticket FROM linear_inputs WHERE job=? AND revision=?",
                          (row["id"], row["revision"])).fetchone()
        if not item:
            return None
        try:
            ticket = linear.Ticket(**json.loads(item["ticket"]))
        except (ValueError, TypeError):
            return None
        if row["ticket"] != f"linear:{ticket.team}:{ticket.id}":
            return None
        return {"repository": item["repository"], "ticket": ticket}
