from . import audit, runtime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from . import cloud, fixture, intake_review, linear, project, publish

SCHEMA = """
CREATE TABLE IF NOT EXISTS machine (
    id INTEGER PRIMARY KEY CHECK (id=1),
    mode TEXT NOT NULL, generation INTEGER NOT NULL, expires REAL NOT NULL, boot TEXT
);
CREATE TABLE IF NOT EXISTS workspace (
    id INTEGER PRIMARY KEY CHECK (id=1), settings TEXT NOT NULL
);
INSERT OR IGNORE INTO machine VALUES(1, 'off', 0, 0, NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, nonce TEXT NOT NULL, ticket TEXT UNIQUE NOT NULL, task TEXT NOT NULL,
    revision INTEGER NOT NULL, state TEXT NOT NULL, plan TEXT,
    evidence TEXT, claim TEXT, generation INTEGER, expires REAL,
    attempt INTEGER NOT NULL DEFAULT 0, previous TEXT, pr TEXT,
    executing INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, job INTEGER REFERENCES jobs(id),
    created REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL,
    run_id TEXT, revision INTEGER, attempt INTEGER, stage TEXT, status TEXT
);
CREATE INDEX IF NOT EXISTS events_job_kind ON events(job,kind);
CREATE TABLE IF NOT EXISTS stories (
    job INTEGER PRIMARY KEY REFERENCES jobs(id), repository TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS story_exports (
    job INTEGER PRIMARY KEY REFERENCES stories(job), patch TEXT, digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    source TEXT NOT NULL, delivery TEXT NOT NULL, job INTEGER REFERENCES jobs(id),
    fingerprint TEXT NOT NULL,
    PRIMARY KEY (source, delivery)
);
CREATE TABLE IF NOT EXISTS publications (
    job INTEGER PRIMARY KEY REFERENCES jobs(id), digest TEXT NOT NULL, pr TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS linear_comments (
    job INTEGER NOT NULL REFERENCES jobs(id), revision INTEGER NOT NULL,
    id TEXT NOT NULL UNIQUE, body TEXT NOT NULL, binding TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','confirmed','absent')),
    PRIMARY KEY(job, revision)
);
CREATE TABLE IF NOT EXISTS draft_intents (
    job INTEGER PRIMARY KEY REFERENCES jobs(id), revision INTEGER NOT NULL,
    digest TEXT NOT NULL, branch TEXT NOT NULL, head TEXT, pr_sent INTEGER NOT NULL DEFAULT 0,
    bot TEXT, app_id INTEGER
);
CREATE TABLE IF NOT EXISTS docker_workers (
    name TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS docker_targets (
    name TEXT PRIMARY KEY REFERENCES docker_workers(name) ON DELETE CASCADE, target TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cloud_jobs (
    job INTEGER PRIMARY KEY REFERENCES jobs(id)
);
CREATE TABLE IF NOT EXISTS linear_inputs (
    job INTEGER NOT NULL REFERENCES jobs(id), revision INTEGER NOT NULL,
    repository TEXT NOT NULL, ticket TEXT NOT NULL,
    PRIMARY KEY(job, revision)
);
CREATE TABLE IF NOT EXISTS linear_creations (
    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, repository TEXT NOT NULL, job INTEGER REFERENCES jobs(id)
);
CREATE TABLE IF NOT EXISTS linear_creation_scope (
    id TEXT PRIMARY KEY REFERENCES linear_creations(id) ON DELETE CASCADE,
    team TEXT NOT NULL, binding TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS linear_retries (
    id TEXT PRIMARY KEY REFERENCES linear_creations(id) ON DELETE CASCADE, token TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox_acknowledgements (
    origin TEXT NOT NULL, team TEXT NOT NULL, repository TEXT NOT NULL, issue TEXT NOT NULL, receipt TEXT NOT NULL,
    PRIMARY KEY(origin, team, repository, issue, receipt)
);
CREATE TABLE IF NOT EXISTS dispatches (
    request TEXT PRIMARY KEY, job INTEGER NOT NULL REFERENCES jobs(id),
    head TEXT NOT NULL, run INTEGER UNIQUE, conclusion TEXT
);
CREATE TABLE IF NOT EXISTS sent_dispatches (
    request TEXT PRIMARY KEY REFERENCES dispatches(request)
);
CREATE TABLE IF NOT EXISTS dispatch_inputs (
    request TEXT PRIMARY KEY REFERENCES dispatches(request), revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dispatch_refs (
    request TEXT PRIMARY KEY REFERENCES dispatches(request), ref TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS legacy_dispatches (
    request TEXT PRIMARY KEY REFERENCES dispatches(request)
);
CREATE TABLE IF NOT EXISTS duplicate_runs (
    request TEXT REFERENCES dispatches(request), run INTEGER NOT NULL, PRIMARY KEY(request,run)
);
CREATE TABLE IF NOT EXISTS dispatch_candidates (
    request TEXT PRIMARY KEY REFERENCES dispatches(request), run INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS observed_attempts (
    run INTEGER PRIMARY KEY, attempt INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS unresolved_attempts (
    run INTEGER PRIMARY KEY, attempt INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS excluded_runs (
    request TEXT REFERENCES dispatches(request), run INTEGER NOT NULL, PRIMARY KEY(request,run)
);
CREATE TABLE IF NOT EXISTS observed_refs (
    run INTEGER PRIMARY KEY, ref TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS verified_runs (
    request TEXT NOT NULL REFERENCES dispatches(request), run INTEGER NOT NULL,
    PRIMARY KEY(request, run)
);
"""

class Conflict(ValueError):
    """The action no longer matches the current job or machine."""


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def lease_time():
    # Use elapsed time including suspend on macOS and Linux.
    if os.name == "nt":
        return runtime.windows_elapsed()
    clock = time.CLOCK_MONOTONIC if sys.platform == "darwin" else time.CLOCK_BOOTTIME
    return time.clock_gettime(clock)


def boot_id():
    if os.name == "nt":
        return runtime.windows_boot_id()
    if sys.platform == "darwin":
        return subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
                                       text=True, timeout=project.docker_timeout(5)).strip()
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def approval(job, generation=None):
    values = [job["id"], job["nonce"], job["ticket"], job["revision"], job["attempt"], job["task"],
              job["state"], job["plan"], job["evidence"]]
    if job["ticket"].startswith(("linear:", "story:")):
        values.append(generation)
    return digest(values)


def event(db, job, kind, detail=None):
    row = db.execute("SELECT ticket,revision,attempt FROM jobs WHERE id=?", (job,)).fetchone() if job else None
    context = audit.metadata(row, kind, detail)
    db.execute("""INSERT INTO events(job,created,kind,detail,run_id,revision,attempt,stage,status)
                  VALUES (?,?,?,?,?,?,?,?,?)""", (job, time.time(), kind, encode(detail), *context))


def event_cursor(row):
    # A reused numeric ID in a restored or replacement journal must not match by accident.
    return f"{row['id']}:{digest(dict(row))}" if row else "0"


def event_detail(text):
    try:
        return project.read_json(text)
    except (ValueError, RecursionError, project.PlanningError):
        return {"error": "Unreadable journal event"}


def event_fields(text):
    data = event_detail(text)
    return data if isinstance(data, dict) else {"error": "Unreadable journal event"}


def check_story_review(db, row):
    """Check the latest build, allowing only explicit handbacks and resumes after review."""
    for item in db.execute("SELECT kind,detail FROM events WHERE job=? AND kind IN ('review','building') "
                           "ORDER BY id DESC", (row["id"],)):
        if item["kind"] == "building":
            break
        detail = event_detail(item["detail"])
        if (isinstance(detail, dict) and detail.get("action") in ("handback", "resume")
                and set(detail) == {"action", "approval"}):
            continue
        if item["detail"] == row["evidence"]:
            return
        break
    raise Conflict("The candidate differs from its recorded review")


def can_continue_draft(intent):
    return bool(intent and type(intent["app_id"]) is int and intent["app_id"] > 0
                and isinstance(intent["head"], str) and re.fullmatch("[0-9a-f]{40}", intent["head"])
                and intent["pr_sent"] in (0, 2, 3))


def story_export_digest(db, row, patch):
    """Bind the exact patch, completed job and acceptance event without the live power generation."""
    check_story_review(db, row)
    receipt = db.execute("SELECT detail FROM events WHERE job=? AND kind='complete' ORDER BY id DESC",
                         (row["id"],)).fetchone()
    detail = event_detail(receipt["detail"]) if receipt else {}
    if (not isinstance(detail, dict) or set(detail) != {"action", "approval"}
            or detail["action"] != "accept_story" or not isinstance(detail["approval"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", detail["approval"])):
        raise Conflict("Missing story acceptance")
    repository = db.execute("SELECT repository FROM stories WHERE job=?", (row["id"],)).fetchone()
    return digest([approval(row), repository["repository"], detail, patch])


def find(db, job_id):
    if type(job_id) is not int or not 1 <= job_id < 2**63:
        raise Conflict("Invalid job identifier")
    job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job is None:
        raise Conflict("Unknown job")
    return job


def database_timeout():
    deadline = project.recovery_deadline.get()
    timeout = min(5, deadline - time.monotonic()) if deadline is not None else 5
    if timeout <= 0:
        raise sqlite3.OperationalError("Database recovery deadline reached")
    return timeout


class Store:
    def __init__(self, path, cloud_enabled=False):
        limit = os.environ.get("SAARANG_MAX_MODEL_CALLS", "12")
        if not re.fullmatch(r"[1-9][0-9]{0,2}", limit):
            raise ValueError("Set SAARANG_MAX_MODEL_CALLS to an integer from 1 to 999")
        self.model_limit = int(limit)
        self.cloud_enabled = cloud_enabled
        self.stop_requested = threading.Event()
        self.sync_epoch = 0
        self.dispatch_lock = threading.RLock()
        self.boot = boot_id()
        self.path = Path(path).resolve()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=database_timeout())) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(f"PRAGMA busy_timeout={int(database_timeout()*1000)}")
            # Hold the same write lock across schema creation and all migrations.
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            # Old events have no reliable attempt context. Keep their history intact.
            columns = {col[1] for col in db.execute("PRAGMA table_info(events)")}
            for name, datatype in (("run_id", "TEXT"), ("revision", "INTEGER"), ("attempt", "INTEGER"),
                                   ("stage", "TEXT"), ("status", "TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE events ADD COLUMN {name} {datatype}")
            # Existing journals predate the send marker. Treat them as possibly sent.
            if not db.execute("PRAGMA user_version").fetchone()[0]:
                db.execute("INSERT OR IGNORE INTO sent_dispatches SELECT request FROM dispatches")
                db.execute("PRAGMA user_version=1")
            if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                db.execute("""INSERT OR IGNORE INTO dispatch_refs
                              SELECT request,'legacy'
                              FROM dispatches""")
                db.execute("PRAGMA user_version=2")
            if db.execute("PRAGMA user_version").fetchone()[0] < 3:
                db.execute("""INSERT OR IGNORE INTO verified_runs
                              SELECT request,run FROM dispatches WHERE run IS NOT NULL
                              AND (run IN (SELECT run FROM observed_refs)
                                   OR run IN (SELECT run FROM observed_attempts))""")
                db.execute("PRAGMA user_version=3")
            if db.execute("PRAGMA user_version").fetchone()[0] < 4:
                if "mapping" not in {col[1] for col in db.execute("PRAGMA table_info(linear_creations)")}:
                    db.execute("ALTER TABLE linear_creations ADD COLUMN mapping TEXT")
                db.execute("PRAGMA user_version=4")
            if db.execute("PRAGMA user_version").fetchone()[0] < 5:
                if "sent" not in {col[1] for col in db.execute("PRAGMA table_info(linear_creations)")}:
                    db.execute("ALTER TABLE linear_creations ADD COLUMN sent INTEGER NOT NULL DEFAULT 1")
                db.execute("PRAGMA user_version=5")
            if db.execute("PRAGMA user_version").fetchone()[0] < 6:
                if "bot" not in {col[1] for col in db.execute("PRAGMA table_info(draft_intents)")}:
                    db.execute("ALTER TABLE draft_intents ADD COLUMN bot TEXT")
                db.execute("PRAGMA user_version=6")
            if db.execute("PRAGMA user_version").fetchone()[0] < 7:
                if "app_id" not in {col[1] for col in db.execute("PRAGMA table_info(draft_intents)")}:
                    db.execute("ALTER TABLE draft_intents ADD COLUMN app_id INTEGER")
                db.execute("PRAGMA user_version=7")
            if db.execute("PRAGMA user_version").fetchone()[0] < 8:
                # Only pre-upgrade completed stories may use pinned-source reconstruction.
                db.row_factory = sqlite3.Row
                for row in db.execute("SELECT jobs.* FROM jobs JOIN stories ON stories.job=jobs.id "
                                      "WHERE jobs.state='complete'"):
                    try:
                        receipt = story_export_digest(db, row, None)
                    except ValueError:
                        # Leave unverifiable stories in history without authorizing their export.
                        continue
                    db.execute("INSERT OR IGNORE INTO story_exports VALUES (?,NULL,?)", (row["id"], receipt))
                db.execute("PRAGMA user_version=8")
            db.commit()

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=database_timeout())
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def workspace(self):
        with self.transaction() as db:
            row = db.execute("SELECT settings FROM workspace WHERE id=1").fetchone()
            if not row:
                return None
            saved = project.read_json(row["settings"])
            if not isinstance(saved, dict):
                raise ValueError("Invalid workspace settings")
            return saved

    def save_workspace(self, values, generation):
        with self.transaction() as db:
            machine = self._machine(db)
            if machine["mode"] != "off" or type(generation) is not int or machine["generation"] != generation:
                raise Conflict("Turn Off and refresh before saving settings")
            if (db.execute("SELECT 1 FROM docker_workers").fetchone()
                    or db.execute("SELECT 1 FROM dispatches WHERE conclusion IS NULL").fetchone()):
                raise Conflict("Resolve pending work before changing the workspace")
            # Preserve the identities needed to recover pending requests.
            bindings = db.execute("""SELECT c.repository,s.team FROM linear_creations c
                                     LEFT JOIN linear_creation_scope s ON s.id=c.id
                                     WHERE c.job IS NULL AND (c.sent IN (1,2) OR
                                     EXISTS (SELECT 1 FROM linear_retries WHERE id=c.id))""").fetchall()
            for draft in db.execute("SELECT job FROM draft_intents"):
                source = self.linear_input(db, find(db, draft["job"]))
                if not source:
                    raise Conflict("Missing original draft mapping")
                bindings.append((source["repository"], source["ticket"].team))
            if bindings and any(
                    repository != values["repository"] or not team or team != values["team"]
                    for repository, team in bindings):
                raise Conflict("Restore the repository and Linear team for pending work")
            db.execute("INSERT OR REPLACE INTO workspace VALUES (1,?)", (encode(values),))
            db.execute("UPDATE machine SET generation=generation+1 WHERE id=1")
            event(db, None, "Workspace saved", {"repository": values["repository"], "cloud": values["cloud"]})
            return generation + 1

    def file(self, task, ticket=None, revision=1, delivery=None, source="demo", executor="local"):
        with self.dispatch_lock:
            return self._file(task, ticket, revision, delivery, source, executor)

    @staticmethod
    def story_task(title, description):
        if not isinstance(title, str) or not isinstance(description, str) or not title.strip() or not description.strip():
            raise ValueError("Enter a title and acceptance criteria")
        if "\n" in title or "\r" in title or len(title) > 250:
            raise ValueError("Use a single-line title of up to 250 characters")
        intake_review.require_safe(title, description)
        return title.strip() + "\n\n" + description.strip()

    def file_story(self, delivery, repository, title, description):
        if not repository or repository != linear.configured_repository():
            raise Conflict("Select the configured repository")
        if not isinstance(delivery, str) or str(uuid.UUID(delivery, version=4)) != delivery:
            raise ValueError("Invalid story ID")
        with self.dispatch_lock, self.transaction() as db:
            job = self._file(self.story_task(title, description), delivery, 1, delivery, "story", "local", db)
            db.execute("INSERT OR IGNORE INTO stories VALUES (?,?)", (job, repository))
            if db.execute("SELECT repository FROM stories WHERE job=?", (job,)).fetchone()[0] != repository:
                raise Conflict("This story belongs to another repository")
            return job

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
                timestamp = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))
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
            return Store.linear_input(db, row)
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

    def _file(self, task, ticket, revision, delivery, source, executor, transaction=None):
        task = task.strip()
        if ticket is not None and (not isinstance(ticket, str) or not ticket.strip()):
            raise ValueError("Invalid ticket identifier")
        if delivery is not None and (not isinstance(delivery, str) or not delivery.strip()):
            raise ValueError("Invalid delivery identifier")
        if not isinstance(source, str) or not source.strip() or ":" in source:
            raise ValueError("Invalid tracker name")
        if type(revision) is not int or not 1 <= revision < 2**63:
            raise ValueError("Invalid revision")
        if not task or len(task) > 4000:
            raise ValueError("Provide a task of 1–4000 characters and a positive revision")
        if executor not in ("cloud", "local"):
            raise ValueError("Unknown executor")
        if executor == "cloud" and not self.cloud_enabled:
            raise Conflict("Cloud execution is disabled")
        with (nullcontext(transaction) if transaction is not None else self.transaction()) as db:
            if delivery:
                fingerprint = digest([ticket, revision, task, executor])
                seen = db.execute("SELECT job,fingerprint FROM deliveries WHERE source=? AND delivery=?",
                                  (source, delivery)).fetchone()
                if seen:
                    old_local = executor == "local" and seen["fingerprint"] == digest([ticket, revision, task])
                    if seen["fingerprint"] != fingerprint and not old_local:
                        raise Conflict("Conflicting delivery ID")
                    return seen["job"]
            key = f"{source}:{ticket or uuid.uuid4().hex}"
            current = db.execute("SELECT * FROM jobs WHERE ticket=?", (key,)).fetchone()
            if not current:
                job = db.execute(
                    "INSERT INTO jobs(nonce,ticket,task,revision,state) VALUES (?,?,?,?,'queued')",
                    (uuid.uuid4().hex, key, task, revision)).lastrowid
                event(db, job, "filed", {"task": task, "revision": revision})
                if executor == "cloud":
                    db.execute("INSERT INTO cloud_jobs VALUES (?)", (job,))
            else:
                job = current["id"]
                remote = db.execute("SELECT 1 FROM cloud_jobs WHERE job=?", (job,)).fetchone()
                if bool(remote) != (executor == "cloud"):
                    raise Conflict("Execution target is fixed for this ticket")
                if revision > current["revision"]:
                    if current["pr"]:
                        raise Conflict("Published ticket requires a follow-up")
                    held = current["state"] in ("held", "interrupted")
                    db.execute("""UPDATE jobs SET task=?,revision=?,state=?,
                                  plan=NULL,evidence=NULL,previous=?
                                  WHERE id=?""", (task, revision, current["state"] if held else "queued",
                                                  "queued" if held else None, job))
                    event(db, job, "revised", {"task": task, "revision": revision})
                elif revision == current["revision"] and task != current["task"]:
                    raise Conflict("Different task for the same revision")
            if delivery:
                db.execute("INSERT INTO deliveries VALUES (?,?,?,?)", (source, delivery, job, fingerprint))
            return job

    def _machine(self, db, now=None):
        machine = db.execute("SELECT * FROM machine").fetchone()
        if now is None:
            now = lease_time()
        overdue = db.execute("SELECT 1 FROM jobs WHERE claim IS NOT NULL AND expires<=?", (now,)).fetchone()
        expired = machine["boot"] != self.boot or machine["expires"] <= now or overdue
        if machine["mode"] != "off" and expired:
            self._stop(db, "expired")
            # Persist revocation independently of any rejected action that follows.
            db.commit()
            db.execute(f"PRAGMA busy_timeout={int(database_timeout()*1000)}")
            db.execute("BEGIN IMMEDIATE")
            return self._machine(db)
        return machine

    def _stop(self, db, reason):
        self.sync_epoch += 1
        db.execute("UPDATE machine SET mode='off',generation=generation+1,expires=0")
        db.execute("""UPDATE jobs SET previous='design' WHERE (ticket LIKE 'linear:%' OR ticket LIKE 'story:%')
                      AND state IN ('held','interrupted') AND previous='approved'""")
        for row in db.execute("""SELECT id,state FROM jobs WHERE (ticket LIKE 'linear:%' OR ticket LIKE 'story:%')
                                 AND state IN ('approved','publish_pending') AND claim IS NULL"""):
            state = "design" if row["state"] == "approved" else "publication_pending"
            db.execute("UPDATE jobs SET state=?,nonce=? WHERE id=?", (state, uuid.uuid4().hex, row["id"]))
            event(db, row["id"], state, {"error": "Runner stopped. Review before continuing."})
        for row in db.execute("SELECT id,state,ticket FROM jobs WHERE claim IS NOT NULL"):
            if row["state"] == "queued":
                db.execute("UPDATE jobs SET claim=NULL WHERE id=?", (row["id"],))
                continue
            previous = {"planning": "queued", "publishing": "publication_pending"}.get(row["state"], "approved")
            if row["ticket"].startswith(("linear:", "story:")) and previous == "approved":
                previous = "design"
            if row["state"] == "publishing":
                event(db, row["id"], "publication_pending", {"error": "Check GitHub before continuing."})
            db.execute("""UPDATE jobs SET state='interrupted',previous=?,claim=NULL,nonce=?
                          WHERE id=?""", (previous, uuid.uuid4().hex, row["id"]))
            event(db, row["id"], "interrupted", reason)
        event(db, None, reason)

    def power(self, mode, expected=None):
        if mode == "off":
            self.sync_epoch += 1
            self.stop_requested.set()
        with self.dispatch_lock:
            return self._power(mode, expected)

    def _power(self, mode, expected):
        with self.transaction() as db:
            now = lease_time()
            machine = self._machine(db, now)
            if mode != "off" and expected is not None and expected != machine["generation"]:
                raise Conflict("Power state changed. Check status before retrying.")
            self.sync_epoch += 1
            if mode == "off":
                if machine["mode"] != "off":
                    self._stop(db, "off")
                else:
                    db.execute("UPDATE machine SET generation=generation+1")
                return None
            if mode not in ("on", "pause"):
                raise ValueError("Unknown machine mode")
            if mode == "on" and db.execute("SELECT 1 FROM dispatches WHERE conclusion IS NULL").fetchone():
                raise Conflict("Awaiting confirmation of cloud worker termination")
            if mode == "on" and db.execute("SELECT 1 FROM docker_workers").fetchone():
                raise Conflict("Awaiting confirmation of Docker worker termination")
            if mode == "pause" and machine["mode"] == "off":
                raise Conflict("Machine is off")
            if mode == "on":
                self.stop_requested.clear()
            if machine["mode"] != mode:
                db.execute("UPDATE machine SET mode=?,expires=?,boot=?",
                           (mode, now+30, self.boot))
                event(db, None, mode)
            return machine["generation"]

    def heartbeat(self, generation):
        with self.transaction() as db:
            now = lease_time()
            machine = self._machine(db, now)
            if self.stop_requested.is_set() or machine["generation"] != generation or machine["mode"] == "off":
                return False
            db.execute("UPDATE machine SET expires=?", (now+30,))
            return True

    def claim(self, generation, queue="demo"):
        if queue not in ("demo", "repository"):
            raise ValueError("Unknown execution queue")
        with self.transaction() as db:
            now = lease_time()
            machine = self._machine(db, now)
            if self.stop_requested.is_set() or machine["mode"] != "on" or machine["generation"] != generation:
                return None
            if db.execute("SELECT 1 FROM jobs WHERE claim IS NOT NULL").fetchone():
                return None
            if db.execute("SELECT 1 FROM dispatches WHERE conclusion IS NULL").fetchone():
                return None
            if db.execute("SELECT 1 FROM docker_workers").fetchone():
                return None
            row = db.execute("""SELECT * FROM jobs WHERE state IN ('approved','queued','publish_pending')
                                AND (ticket LIKE 'linear:%' OR ticket LIKE 'story:%') = ?
                                AND (state='queued' OR (ticket NOT LIKE 'linear:%' AND ticket NOT LIKE 'story:%')
                                     OR COALESCE(json_extract(plan, '$.image'), '') <> '')
                                AND (? OR id NOT IN (SELECT job FROM cloud_jobs))
                                ORDER BY state,id LIMIT 1""", (queue == "repository", self.cloud_enabled)).fetchone()
            if not row:
                return None
            state = {"queued": "planning", "publish_pending": "publishing"}.get(row["state"], "building")
            token = uuid.uuid4().hex
            db.execute("""UPDATE jobs SET state=?,claim=?,generation=?,expires=?,executing=0,
                          attempt=attempt+? WHERE id=?""",
                       (state, token, generation, now+20,
                        int(state == "planning"), row["id"]))
            event(db, row["id"], state)
            return token

    def run_claim(self, token):
        """Only this trusted local path can supply a result for the current reservation."""
        with self.transaction() as db:
            self._machine(db)
            reserved = db.execute("UPDATE jobs SET executing=1 WHERE claim=? AND executing=0",
                                  (token,)).rowcount
            if not reserved:
                return False
        # Hold the OS lock until the worker exits, even if its database lease is revoked.
        with self.path.with_name(self.path.name + ".worker.lock").open("a") as lock:
            deadline = lease_time() + 12
            while True:
                try:
                    runtime.lock_exclusive(lock)
                    break
                except BlockingIOError:
                    if lease_time() >= deadline:
                        with self.transaction() as db:
                            if db.execute("SELECT 1 FROM jobs WHERE claim=?", (token,)).fetchone():
                                self._stop(db, "worker busy")
                        return False
                    time.sleep(0.05)
            return self._execute(token, lock.fileno())

    def _active(self, token):
        if self.stop_requested.is_set():
            return False
        with self.transaction() as db:
            self._machine(db)
            return db.execute("SELECT 1 FROM jobs WHERE claim=? AND state='building'",
                              (token,)).fetchone() is not None

    def renew_claim(self, token):
        with self.transaction() as db:
            now = lease_time()
            machine = self._machine(db, now)
            if self.stop_requested.is_set() or machine["mode"] == "off":
                return False
            count = db.execute("UPDATE jobs SET expires=? WHERE claim=? AND state IN ('planning','building','publishing')",
                               (now+30, token)).rowcount
            if count:
                db.execute("UPDATE machine SET expires=?", (now+30,))
            return bool(count)

    def reserve_model(self, token, role):
        """Charge before dispatch, including calls interrupted before usage is reported."""
        with self.dispatch_lock, self.transaction() as db:
            machine = self._machine(db)
            row = db.execute("SELECT * FROM jobs WHERE claim=?", (token,)).fetchone()
            if (self.stop_requested.is_set() or not row or row["generation"] != machine["generation"]
                    or row["state"] not in ("planning", "building") or not row["executing"]):
                raise project.PlanningError("The job claim was revoked")
            used = db.execute("SELECT count(*) FROM events WHERE job=? AND kind='model call'",
                              (row["id"],)).fetchone()[0]
            if used >= self.model_limit:
                raise project.PlanningError("Model call limit reached. Ask the factory operator to increase the budget.")
            event(db, row["id"], "model call", {"role": role, "phase": row["state"],
                                                "attempt": row["attempt"], "revision": row["revision"]})

    def record_check(self, token, phase, label, passed):
        with self.transaction() as db:
            machine = self._machine(db)
            row = db.execute("SELECT * FROM jobs WHERE claim=? AND state='building'", (token,)).fetchone()
            if self.stop_requested.is_set() or not row or row["generation"] != machine["generation"] or not row["executing"]:
                raise project.PlanningError("The job claim was revoked")
            build = db.execute("SELECT id FROM events WHERE job=? AND kind='building' ORDER BY id DESC LIMIT 1",
                               (row["id"],)).fetchone()
            event(db, row["id"], "verification check", {"phase": phase, "case": label, "passed": passed,
                                                       "build": build["id"],
                                                       "revision": row["revision"], "attempt": row["attempt"]})

    def reserve_cloud(self, token, request, head):
        with self.transaction() as db:
            self._machine(db)
            row = db.execute("SELECT id,revision FROM jobs WHERE claim=? AND state='building'", (token,)).fetchone()
            if not row:
                raise Conflict("Cloud claim revoked")
            db.execute("INSERT INTO dispatches(request,job,head) VALUES (?,?,?)",
                       (request, row["id"], head))
            db.execute("INSERT INTO dispatch_inputs VALUES (?,?)", (request, row["revision"]))
            db.execute("INSERT INTO dispatch_refs VALUES (?,?)", (request, cloud.REF))
            event(db, row["id"], "dispatch", {"request": request, "head": head})
            return {"request": request, "head": head, "run": None}

    def link_cloud(self, request, run):
        cloud.check_run_id(run)
        with self.transaction() as db:
            db.execute("UPDATE dispatches SET run=? WHERE request=?", (run, request))
            row = db.execute("SELECT job FROM dispatches WHERE request=?", (request,)).fetchone()
            event(db, row["job"], "cloud started", {"run": run})

    def record_candidate(self, request, run):
        cloud.check_run_id(run)
        with self.transaction() as db:
            db.execute("INSERT INTO dispatch_candidates VALUES (?,?)", (request, run))

    def observe_attempt(self, run):
        with self.transaction() as db:
            return self._observe(db, run)

    def _observe(self, db, run, request=None):
        if request is not None:
            db.execute("INSERT OR IGNORE INTO verified_runs VALUES (?,?)", (request, run["id"]))
        db.execute("INSERT OR IGNORE INTO observed_refs VALUES (?,?)", (run["id"], run["head_branch"]))
        previous = db.execute("SELECT attempt FROM unresolved_attempts WHERE run=?", (run["id"],)).fetchone()
        result = db.execute("""INSERT INTO observed_attempts VALUES (?,?)
                               ON CONFLICT(run) DO UPDATE SET attempt=excluded.attempt
                               WHERE excluded.attempt>=observed_attempts.attempt""",
                            (run["id"], run["run_attempt"]))
        return result.rowcount == 1 and (not previous or previous["attempt"] <= run["run_attempt"])

    def observed_ref(self, run_id):
        with self.transaction() as db:
            row = db.execute("SELECT ref FROM observed_refs WHERE run=?", (run_id,)).fetchone()
            return row["ref"] if row else None

    def record_unresolved(self, request, run):
        self.record_observations(request, [run])

    def record_observations(self, request, entries, associate=True):
        """Journal a complete listing before handling any individual run."""
        if not entries:
            return
        with self.transaction() as db:
            for run in entries:
                identifier = cloud.check_run_id(run["id"])
                attempt = run.get("run_attempt")
                if associate:
                    db.execute("INSERT OR IGNORE INTO duplicate_runs VALUES (?,?)", (request, identifier))
                if type(attempt) is int and 1 <= attempt < 2**63:
                    db.execute("""INSERT INTO unresolved_attempts VALUES (?,?)
                                  ON CONFLICT(run) DO UPDATE SET attempt=max(attempt,excluded.attempt)""",
                               (identifier, attempt))

    def observe_matches(self, request, matches, unresolved=()):
        """Persist all verified identities and attempts in one transaction before any further I/O."""
        with self.transaction() as db:
            accepted = True
            db.executemany("INSERT OR IGNORE INTO duplicate_runs VALUES (?,?)",
                           [(request, run_id) for run_id in unresolved])
            for run in matches:
                db.execute("INSERT OR IGNORE INTO duplicate_runs VALUES (?,?)", (request, run["id"]))
                if not self._observe(db, run, request):
                    accepted = False
            return accepted

    def cloud_candidate(self, request):
        with self.transaction() as db:
            row = db.execute("SELECT run FROM dispatch_candidates WHERE request=?", (request,)).fetchone()
            return row["run"] if row else None

    def mark_sent(self, token, request):
        with self.transaction() as db:
            self._machine(db)
            if self.stop_requested.is_set() or not db.execute(
                    """SELECT 1 FROM dispatches JOIN jobs ON jobs.id=dispatches.job
                       WHERE request=? AND claim=? AND state='building'""", (request, token)).fetchone():
                raise Conflict("Cloud claim revoked")
            db.execute("INSERT INTO sent_dispatches VALUES (?)", (request,))

    def finish_cloud(self, request, conclusion):
        with self.transaction() as db:
            updated = db.execute("""UPDATE dispatches SET conclusion=?
                                  WHERE request=? AND conclusion IS NULL""", (conclusion, request))
            if not updated.rowcount:
                return
            row = db.execute("SELECT job FROM dispatches WHERE request=?", (request,)).fetchone()
            event(db, row["job"], "cloud ended", {"conclusion": conclusion})

    def repair_cloud_link(self, record, verified):
        run = verified["id"]
        cloud.check_run_id(run)
        with self.transaction() as db:
            self._observe(db, verified, record["request"])
            changed = db.execute("""UPDATE dispatches SET run=? WHERE request=? AND run=?
                                    AND conclusion IS NULL""",
                                 (run, record["request"], record["run"])).rowcount
            if not changed:
                raise Conflict("Dispatch changed before repair")
            # An unverified historical link can be retired after the CLI disproves it.
            # Never discard an independently verified observation.
            db.execute("""INSERT OR IGNORE INTO duplicate_runs
                          SELECT ?,? WHERE EXISTS (SELECT 1 FROM observed_refs WHERE run=?)
                          OR EXISTS (SELECT 1 FROM observed_attempts WHERE run=?)""",
                       (record["request"], record["run"], record["run"], record["run"]))
            db.execute("""DELETE FROM duplicate_runs WHERE request=? AND run=?
                          AND NOT EXISTS (SELECT 1 FROM observed_refs WHERE run=?)
                          AND NOT EXISTS (SELECT 1 FROM observed_attempts WHERE run=?)""",
                       (record["request"], record["run"], record["run"], record["run"]))
            event(db, record["job"], "cloud link corrected", {"previous": record["run"], "run": run})

    def reopen_cloud(self, request):
        with self.transaction() as db:
            row = db.execute("SELECT job FROM dispatches WHERE request=?", (request,)).fetchone()
            db.execute("UPDATE dispatches SET conclusion=NULL WHERE request=?", (request,))
            event(db, row["job"], "cloud work resumed", {"request": request})

    def record_duplicates(self, request, matches):
        with self.transaction() as db:
            db.executemany("INSERT OR IGNORE INTO verified_runs VALUES (?,?)",
                           [(request, r["id"]) for r in matches])
            db.executemany("INSERT OR IGNORE INTO observed_refs VALUES (?,?)",
                           [(r["id"], r["head_branch"]) for r in matches])
            db.executemany("""INSERT INTO observed_attempts VALUES (?,?)
                              ON CONFLICT(run) DO UPDATE SET attempt=max(attempt,excluded.attempt)""",
                           [(r["id"], r["run_attempt"]) for r in matches])
            row = db.execute("SELECT job FROM dispatches WHERE request=?", (request,)).fetchone()
            db.executemany("INSERT OR IGNORE INTO duplicate_runs VALUES (?,?)",
                           [(request, r["id"]) for r in matches])
            event(db, row["job"], "duplicate runs", [{"run": r["id"], "status": r["status"]} for r in matches])

    def duplicate_ids(self, request):
        with self.transaction() as db:
            return [row["run"] for row in db.execute(
                "SELECT run FROM duplicate_runs WHERE request=?", (request,))]

    def excluded_ids(self, request):
        with self.transaction() as db:
            return {row["run"] for row in db.execute(
                "SELECT run FROM excluded_runs WHERE request=?", (request,))}

    def retire_unverified(self, request, run_id):
        with self.transaction() as db:
            job = db.execute("""SELECT job FROM dispatches WHERE request=? AND conclusion IS NULL
                                AND (run IS NULL OR run<>?)""", (request, run_id)).fetchone()
            owners = {row["request"] for row in db.execute("SELECT request FROM verified_runs WHERE run=?", (run_id,))}
            # Preserve older, unscoped observations unless ownership can be established.
            if not owners and db.execute("""SELECT 1 FROM observed_refs WHERE run=?
                                            UNION SELECT 1 FROM observed_attempts WHERE run=?""",
                                         (run_id, run_id)).fetchone():
                owners.add(request)
            if not job or request in owners:
                raise Conflict("Only unverified, non-primary runs can be removed")
            removed = db.execute("DELETE FROM duplicate_runs WHERE request=? AND run=?",
                                 (request, run_id)).rowcount
            if not removed:
                raise Conflict("Unverified ID was not recorded")
            db.execute("INSERT OR IGNORE INTO excluded_runs VALUES (?,?)", (request, run_id))
            db.execute("DELETE FROM dispatch_candidates WHERE request=? AND run=?", (request, run_id))
            event(db, job["job"], "unrelated workflow excluded", {"request": request, "run": run_id})

    def pending_cloud(self):
        with self.transaction() as db:
            row = db.execute("""SELECT d.*,r.ref,d.request IN (SELECT request FROM sent_dispatches) AS sent,
                                d.request IN (SELECT request FROM legacy_dispatches) AS historical
                                FROM dispatches d JOIN dispatch_refs r ON d.request=r.request
                                WHERE conclusion IS NULL""").fetchone()
            return dict(row) if row else None

    def recoverable_cloud(self, job):
        with self.transaction() as db:
            record = db.execute("""SELECT d.*,i.revision,r.ref,
                                   d.request IN (SELECT request FROM legacy_dispatches) AS historical
                                   FROM dispatches d
                                   JOIN dispatch_refs r ON d.request=r.request
                                   LEFT JOIN dispatch_inputs i
                                   ON d.request=i.request WHERE d.job=?
                                   ORDER BY d.rowid DESC LIMIT 1""",
                                (job["id"],)).fetchone()
            if record and record["revision"] is None and record["conclusion"] == "success":
                raise Conflict("Legacy run lacks a verified revision. Review its history before a new job.")
            if record and record["revision"] == job["revision"] and record["conclusion"] == "success":
                return dict(record)
            return None

    def bind_legacy_ref(self, request, ref):
        if ref not in ("main", cloud.REF):
            raise Conflict("Invalid historical worker ref")
        with self.transaction() as db:
            changed = db.execute("UPDATE dispatch_refs SET ref=? WHERE request=? AND ref='legacy'",
                                 (ref, request))
            if changed.rowcount:
                db.execute("INSERT OR IGNORE INTO legacy_dispatches VALUES (?)", (request,))

    def bind_legacy_run(self, request, verified):
        with self.transaction() as db:
            current = db.execute("""SELECT d.job FROM dispatches d JOIN dispatch_refs r
                                    ON r.request=d.request WHERE d.request=? AND d.run IS NULL
                                    AND d.conclusion IS NULL AND r.ref='legacy'""", (request,)).fetchone()
            if not current:
                raise Conflict("Legacy dispatch changed")
            self._observe(db, verified, request)
            db.execute("INSERT OR IGNORE INTO legacy_dispatches VALUES (?)", (request,))
            db.execute("UPDATE dispatches SET run=? WHERE request=?", (verified["id"], request))
            db.execute("UPDATE dispatch_refs SET ref=? WHERE request=?", (verified["head_branch"], request))
            event(db, current["job"], "legacy run linked", {"run": verified["id"], "ref": verified["head_branch"]})

    def acknowledge_missing(self, request, disproven_candidate=None):
        """Only for an operator who independently checked the project's Actions history."""
        with self.transaction() as db:
            machine = self._machine(db)
            row = db.execute("SELECT * FROM dispatches WHERE request=?", (request,)).fetchone()
            if machine["mode"] != "off" or not row or row["run"] or row["conclusion"]:
                raise Conflict("Only unresolved dispatches without a run ID can be acknowledged")
            if db.execute("SELECT 1 FROM duplicate_runs WHERE request=?", (request,)).fetchone():
                raise Conflict("Previously discovered runs require terminal confirmation")
            candidate = db.execute("SELECT run FROM dispatch_candidates WHERE request=?", (request,)).fetchone()
            if candidate:
                if candidate["run"] != disproven_candidate:
                    raise Conflict("The provider returned a run ID. Verify it before reconciliation.")
                event(db, row["job"], "unrelated candidate", {"run": disproven_candidate})
            db.execute("UPDATE dispatches SET conclusion='operator confirmed absent' WHERE request=?",
                       (request,))
            event(db, row["job"], "operator confirmed absent", {"request": request})

    def publication_receipt(self, db, row):
        receipt = db.execute("SELECT detail FROM events WHERE job=? AND kind='draft' "
                             "ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
        return event_fields(receipt["detail"]) if receipt else {}

    def verification_summary(self, db, row, source):
        """Only fixed labels, verified identifiers and counts enter the tracker."""
        receipt = self.publication_receipt(db, row)
        plan, evidence = json.loads(row["plan"]), json.loads(row["evidence"])
        if (receipt.get("pr_status") != "draft" or receipt.get("base_changed") is not False
                or receipt.get("digest") != digest([plan, evidence]) or receipt.get("pr") != row["pr"]
                or not re.fullmatch(r"[a-f0-9]{40}", receipt.get("head", ""))
                or not re.fullmatch(r"https://github.com/" + re.escape(source["repository"]) + r"/pull/[1-9][0-9]*",
                                    row["pr"] or "")):
            raise Conflict("Refresh the verified draft before sharing the summary")
        publish.validate(plan, evidence, source["repository"])
        before = evidence["before"]["checks"]
        after = evidence["after"]["checks"]
        return (f"**Saarang verification**\n\nDraft PR {row['pr']}\n\n"
                f"Base `{plan['commit']}` · Head `{receipt['head']}`\n\n"
                f"Baseline passed {sum(before.values())} of {len(before)} checks. "
                f"Candidate passed {sum(after.values())} of {len(after)} checks. "
                "Independent review passed.")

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

    def worker_receipt(self, name):
        if not re.fullmatch(r"saarang-[0-9a-f]{32}", name):
            raise Conflict("Invalid Docker worker name")
        return self.path.with_name(self.path.name + "." + name + ".observed")

    def track_worker(self, name, started, target=None):
        # An observed ID must survive a busy SQLite writer or a crash before the journal update.
        receipt = self.worker_receipt(name)
        if started and target.get("observed") and not target.get("container"):
            identifier = target["observed"]
            if not re.fullmatch(r"[0-9a-f]{64}", identifier):
                raise Conflict("Invalid Docker container ID")
            # Publish only a complete, synced record. A crash during the write leaves no partial receipt.
            try:
                with tempfile.NamedTemporaryFile(dir=receipt.parent, mode="w") as handle:
                    handle.write(identifier)
                    handle.flush()
                    os.fsync(handle.fileno())
                    os.link(handle.name, receipt)
            except OSError:
                # Preserve the observed ID in SQLite even when the sidecar cannot be written.
                with self.transaction() as db:
                    db.execute("UPDATE docker_targets SET target=? WHERE name=?", (encode(target), name))
                raise
        with self.transaction() as db:
            if started:
                db.execute("INSERT OR IGNORE INTO docker_workers VALUES (?)", (name,))
                db.execute("INSERT OR REPLACE INTO docker_targets VALUES (?,?)", (name, encode(target)))
            else:
                db.execute("DELETE FROM docker_workers WHERE name=?", (name,))
        if not started or target.get("observed") or target.get("container"):
            receipt.unlink(missing_ok=True)

    def pending_workers(self):
        with self.transaction() as db:
            return [row["name"] for row in db.execute("SELECT name FROM docker_workers")]

    def worker_target(self, name):
        with self.transaction() as db:
            row = db.execute("SELECT target FROM docker_targets WHERE name=?", (name,)).fetchone()
            target = json.loads(row["target"]) if row else None
            receipt = self.worker_receipt(name)
            if target and receipt.exists():
                identifier = receipt.read_text()
                if not re.fullmatch(r"[0-9a-f]{64}", identifier) or (
                        target.get("observed", identifier) != identifier or
                        target.get("container", identifier) != identifier):
                    raise Conflict("Check the recorded Docker container ID")
                target["observed"] = identifier
            return target

    def _execute(self, token, lock_fd):
        with self.transaction() as db:
            machine = self._machine(db)
            row = db.execute("SELECT * FROM jobs WHERE claim=?", (token,)).fetchone()
            if self.stop_requested.is_set() or not row or row["generation"] != machine["generation"]:
                return False
            if row["state"] not in ("planning", "building", "publishing"):
                db.execute("UPDATE jobs SET claim=NULL WHERE id=?", (row["id"],))
                return False
            remote = db.execute("SELECT 1 FROM cloud_jobs WHERE job=?", (row["id"],)).fetchone()
        usage = []
        try:
            if row["ticket"].startswith(("linear:", "story:")):
                with self.transaction() as db:
                    imported = self.repository_input(db, row)
                    if row["state"] == "publishing":
                        intent = self.queued_intent(db, row, json.loads(row["plan"]), json.loads(row["evidence"]))
                if not imported:
                    raise Conflict("Missing Linear revision metadata")
                def active():
                    return self.renew_claim(token)
                def reserve(role):
                    self.reserve_model(token, role)
                    return usage.append
                def progress(phase, label, passed):
                    self.record_check(token, phase, label, passed)
                ticket = imported["ticket"]
                tracker = row["ticket"].startswith("linear:")
                if (tracker and ticket.team != linear.configured_team()) or imported["repository"] != linear.configured_repository():
                    raise Conflict("Restore the original Linear team and repository mapping")
                reconcile = row["state"] == "publishing" and row["previous"] == "reconcile"
                if tracker and not reconcile:
                    current = linear.read_current(ticket.id, active)
                    if current is None and row["state"] in ("planning", "building") and os.environ.get("SAARANG_INTAKE_URL"):
                        self.hold_ineligible(ticket.team, imported["repository"], ticket.id,
                                             worker=(token, row["revision"], row["state"]))
                        return False
                    if current != ticket:
                        raise Conflict("Issue changed or is no longer eligible. Refresh the Linear preview.")
                if row["state"] == "publishing":
                    result = self._publish(row, ticket, imported["repository"], active, intent)
                    state = "draft"
                elif row["state"] == "planning":
                    result = project.plan(ticket, imported["repository"], active, lock_fd, reserve)
                    state = "blocked" if "question" in result else "design"
                else:
                    plan = json.loads(row["plan"])
                    if plan["repository"] != imported["repository"]:
                        raise Conflict("The plan references a different repository")
                    result = project.build(ticket, plan, active, lock_fd, self.track_worker, reserve, progress)
                    state = "review" if result["passed"] else "failed"
            elif row["state"] == "planning":
                result = fixture.plan(row["task"])
                state = "design" if row["task"] == fixture.TASK else "blocked"
            else:
                if remote and not self.cloud_enabled:
                    raise Conflict("Cloud execution is disabled")
                if remote:
                    previous = self.recoverable_cloud(row)
                    if previous:
                        result = cloud.recover(previous, lambda: self.renew_claim(token), self)
                    else:
                        result = cloud.dispatch(self, token, lambda: self.renew_claim(token), lock_fd)
                elif os.environ.get("SAARANG_KUBE_IMAGE"):
                    result = fixture.build(lock_fd, lambda: self.renew_claim(token), self.track_worker)
                else:
                    result = fixture.build(lock_fd, lambda: self._active(token))
                passed = result.get("passed") is True and fixture.valid(result)
                state = "review" if passed else "failed"
            detail = encode(result)
        except Exception as error:
            result = {"error": str(error)}
            if usage:
                result["usage"] = usage
            state = "publication_pending" if row["state"] == "publishing" else "failed"
            detail = encode(result)
        with self.transaction() as db:
            self._machine(db)
            current = find(db, row["id"])
            if self.stop_requested.is_set() or current["claim"] != token:
                return False
            if current["revision"] != row["revision"] or current["state"] != row["state"]:
                db.execute("UPDATE jobs SET claim=NULL WHERE id=?", (row["id"],))
                event(db, row["id"], "superseded", row["revision"])
                return False
            if row["state"] == "publishing":
                if state == "draft":
                    db.execute("INSERT INTO publications VALUES (?,?,?)",
                               (row["id"], result["digest"], result["pr"]))
                    db.execute("UPDATE jobs SET pr=? WHERE id=?", (result["pr"], row["id"]))
                    db.execute("DELETE FROM draft_intents WHERE job=?", (row["id"],))
            elif row["state"] == "planning":
                db.execute("UPDATE jobs SET plan=? WHERE id=?", (detail, row["id"]))
            else:
                db.execute("UPDATE jobs SET evidence=? WHERE id=?", (detail, row["id"]))
            db.execute("UPDATE jobs SET state=?,claim=NULL WHERE id=?", (state, row["id"]))
            event(db, row["id"], state, result)
            return True

    def act(self, job_id, action, expected, task=None):
        if action in ("refresh_pr", "refresh_ci"):
            return self.refresh_pr(job_id, expected, check_ci=action == "refresh_ci")
        if action in ("confirm_missing", "retire_branch"):
            return self.confirm_missing(job_id, expected, retire=action == "retire_branch")
        generation = None
        app_id = None
        patch = None
        continuation = None
        if action in ("approve", "publish", "continue_draft", "accept_story"):
            if action in ("publish", "continue_draft") and not publish.enabled():
                raise Conflict("Enable GitHub App publication before requesting a draft")
            with self.transaction() as db:
                machine = self._machine(db)
                row = find(db, job_id)
                if approval(row, machine["generation"]) != expected:
                    raise Conflict("Job changed. Refresh before acting.")
                if row["ticket"].startswith("story:") and (action, row["state"]) not in (
                        ("approve", "design"), ("accept_story", "review")):
                    raise Conflict("Check the story state before approving")
                if action == "publish" and (row["state"] != "review" or not row["ticket"].startswith("linear:")):
                    raise Conflict("Review a verified Linear candidate before publishing.")
                if action == "continue_draft":
                    continuation = self.check_draft_continuation(db, row)
                if action == "accept_story":
                    check_story_review(db, row)
                imported = self.repository_input(db, row)
            if imported:
                if action == "approve" and row["state"] != "design":
                    raise Conflict("Check the repository plan before approving")
                if machine["mode"] != "on" or self.stop_requested.is_set():
                    raise Conflict("Turn On before approving a repository job")
                generation = machine["generation"]
                deadline = time.monotonic() + 12
                def active():
                    if self.stop_requested.is_set() or time.monotonic() >= deadline:
                        return False
                    with self.transaction() as db:
                        current = self._machine(db)
                        return current["generation"] == generation and current["mode"] == "on"
                ticket = imported["ticket"]
                tracker = row["ticket"].startswith("linear:")
                if (tracker and ticket.team != linear.configured_team()) or imported["repository"] != linear.configured_repository():
                    raise Conflict("Check the original Linear team and repository before approval")
                if tracker and linear.read_current(ticket.id, active) != ticket:
                    raise Conflict("Issue changed or is no longer eligible. Refresh the Linear preview.")
                plan = json.loads(row["plan"])
                if plan["repository"] != imported["repository"]:
                    raise Conflict("The plan references a different repository")
                project.check_settings(plan)
                paths = plan["scope"] if action in ("publish", "continue_draft", "accept_story") else []
                branch, sha, sources = project.context(imported["repository"], paths, active)
                if action in ("publish", "continue_draft", "accept_story"):
                    patch = publish.validate(plan, json.loads(row["evidence"]), imported["repository"], sources)
                    if action == "publish":
                        app_id = publish.app_identity(publish.app_jwt(), publish.api)["id"]
                if branch != plan["branch"] or sha != plan["commit"]:
                    raise Conflict("The repository changed. Replan before approving.")
                project.check_settings(plan)
                if not active():
                    raise Conflict("Approval expired or stopped")
        with self.dispatch_lock:
            return self._act(job_id, action, expected, task, generation, app_id, patch, continuation)

    def story_patch(self, job_id, expected):
        with self.transaction() as db:
            row = find(db, job_id)
            machine = self._machine(db)
            if (row["state"] != "complete" or not row["ticket"].startswith("story:")
                    or approval(row, machine["generation"]) != expected):
                raise Conflict("Refresh the accepted story before downloading the patch")
            receipt = db.execute("SELECT patch,digest FROM story_exports WHERE job=?", (job_id,)).fetchone()
            if not receipt or receipt["digest"] != story_export_digest(db, row, receipt["patch"]):
                raise Conflict("The accepted story or patch has changed")
            repository = self.repository_input(db, row)["repository"]
            plan, evidence = json.loads(row["plan"]), json.loads(row["evidence"])
            publish.validate(plan, evidence, repository)
            if receipt["patch"] is not None:
                return receipt["patch"]
        # A migrated story predates stored patches. Reconstruct against its original commit.
        deadline = time.monotonic() + 12
        sources = project.pinned_sources(repository, plan["commit"], plan["scope"], lambda: time.monotonic() < deadline)
        patch = publish.validate(plan, evidence, repository, sources)
        with self.transaction() as db:
            current = find(db, job_id)
            saved = db.execute("SELECT patch,digest FROM story_exports WHERE job=?", (job_id,)).fetchone()
            if (approval(current, self._machine(db)["generation"]) != expected
                    or saved != receipt or receipt["digest"] != story_export_digest(db, current, None)):
                raise Conflict("The accepted story has changed")
        return patch

    def confirm_missing(self, job_id, expected, retire=False):
        """Record a read-only recovery decision. Any new write needs another approval."""
        with self.transaction() as db:
            machine = self._machine(db)
            row = find(db, job_id)
            if row["state"] != "publication_pending" or approval(row, machine["generation"]) != expected:
                raise Conflict("Refresh the pending publication")
            source = self.linear_input(db, row)
            intent = self.draft_intent(db, row, json.loads(row["plan"]), json.loads(row["evidence"]))
            if not source or source["repository"] != linear.configured_repository() or not publish.enabled():
                raise Conflict("Restore the original publication configuration")
            if not intent["head"]:
                raise Conflict("No branch was requested. Return to review.")
            if retire and intent["pr_sent"]:
                raise Conflict("Reconcile the draft request before retiring a branch")
        def active():
            with self.transaction() as db:
                current = self._machine(db)
                return approval(find(db, job_id), current["generation"]) == expected
        head = publish.confirm_absence(source["repository"], intent, active)
        if retire:
            ticket = source["ticket"]
            if ticket.team != linear.configured_team():
                raise Conflict("Restore the original Linear team before retiring the branch")
            if intent["app_id"] is not None and linear.read_current(ticket.id) == ticket:
                branch, sha, _ = project.context(source["repository"], [], active)
                plan = json.loads(row["plan"])
                if branch == plan["branch"] and sha == plan["commit"]:
                    try:
                        project.check_settings(plan)
                    except project.SettingsChanged:
                        pass
                    else:
                        raise Conflict("The issue, base or verification settings must change before retirement")
        with self.dispatch_lock, self.transaction() as db:
            machine = self._machine(db)
            row = find(db, job_id)
            if approval(row, machine["generation"]) != expected:
                raise Conflict("Publication changed during recovery")
            if self.draft_intent(db, row, json.loads(row["plan"]), json.loads(row["evidence"])) != intent:
                raise Conflict("Draft intent changed during recovery")
            if retire:
                db.execute("DELETE FROM draft_intents WHERE job=?", (job_id,))
                target = "review"
            elif head or intent["pr_sent"]:
                if not intent["pr_sent"]:
                    raise Conflict("The branch exists. Use Continue draft.")
                # Preserve the ability to reconcile a late PR after a confirmed absence.
                db.execute("UPDATE draft_intents SET pr_sent=? WHERE job=?", (2 if head else 3, job_id))
                target = "publication_pending"
            else:
                db.execute("DELETE FROM draft_intents WHERE job=?", (job_id,))
                target = "review"
            db.execute("UPDATE jobs SET state=?,nonce=? WHERE id=?", (target, uuid.uuid4().hex, job_id))
            event(db, job_id, "branch retired locally" if retire else "publication absence confirmed",
                  {"branch": intent["branch"],
                  "expected_head": intent["head"], "remote_head": head, "draft_requested": bool(intent["pr_sent"])})

    def _act(self, job_id, action, expected, task, generation=None, app_id=None, patch=None, continuation=None):
        with self.transaction() as db:
            machine = self._machine(db)
            row = find(db, job_id)
            if generation is not None and (self.stop_requested.is_set() or machine["mode"] != "on"
                                           or machine["generation"] != generation):
                raise Conflict("Runner stopped during approval")
            if expected != approval(row, machine["generation"]):
                raise Conflict("Job changed. Refresh before acting.")
            state = row["state"]
            if row["ticket"].startswith("story:") and action in ("approve", "accept_story"):
                if generation is None or (action == "approve" and state != "design"):
                    raise Conflict("Check the story plan and evidence")
                if action == "approve" and not json.loads(row["plan"]).get("image"):
                    raise Conflict("Configure a verification image and replan before approving")
            if row["ticket"].startswith("linear:") and action in ("revise", "fresh"):
                raise Conflict("Edit the issue in Linear and import the new revision")
            if row["ticket"].startswith("linear:") and action == "approve":
                if not self.linear_input(db, row) or state == "review":
                    raise Conflict("Repository jobs require verified repository evidence")
            if action in ("resume", "handback") and db.execute(
                    "SELECT 1 FROM dispatches WHERE job=? AND conclusion IS NULL", (job_id,)).fetchone():
                raise Conflict("Confirm cloud termination before resuming")
            if action == "publish" and state == "review" and row["ticket"].startswith("linear:"):
                if not publish.enabled() or self.stop_requested.is_set() or machine["mode"] != "on":
                    raise Conflict("Enable publication and turn On before requesting a draft")
                source = self.linear_input(db, row)
                if not source:
                    raise Conflict("Missing Linear revision metadata")
                plan, evidence = json.loads(row["plan"]), json.loads(row["evidence"])
                publish.validate(plan, evidence, source["repository"])
                approved = digest([plan, evidence])
                branch = "saarang/" + digest([row["ticket"], row["revision"], approved])[:24]
                db.execute("INSERT INTO draft_intents(job,revision,digest,branch,bot,app_id) VALUES (?,?,?,?,?,?)",
                           (job_id, row["revision"], approved, branch, publish.bot_login(), app_id))
                target = "publish_pending"
            elif action == "continue_draft" and state == "publication_pending":
                if self.check_draft_continuation(db, row) != continuation:
                    raise Conflict("Draft intent changed. Refresh before continuing.")
                target = "publish_pending"
            elif action == "abandon" and state == "publication_pending":
                if not db.execute("DELETE FROM draft_intents WHERE job=? AND head IS NULL AND pr_sent=0",
                                  (job_id,)).rowcount:
                    raise Conflict("A branch may exist. Check GitHub before proceeding.")
                target = "review"
            elif action == "reconcile" and state == "publication_pending":
                if not publish.enabled():
                    raise Conflict("Enable GitHub App publication before reconciling")
                if not db.execute("SELECT 1 FROM draft_intents WHERE job=? AND pr_sent IN (1,2,3)", (job_id,)).fetchone():
                    raise Conflict("A draft was never requested. Review the approved branch.")
                target = "publish_pending"
            elif action == "accept_story" and state == "review" and row["ticket"].startswith("story:"):
                if self.repository_input(db, row)["repository"] != json.loads(row["plan"])["repository"]:
                    raise Conflict("The story repository mapping changed")
                target = "complete"
            elif action == "approve" and state == "design":
                target = "approved"
            elif action == "approve" and state == "review":
                if self.stop_requested.is_set() or machine["mode"] != "on":
                    raise Conflict("Turn on the runner before publishing")
                evidence = json.loads(row["evidence"])
                if evidence.get("passed") is not True or not fixture.valid(evidence):
                    raise Conflict("Invalid evidence")
                latest = self._machine(db)
                if latest["mode"] != "on" or latest["generation"] != machine["generation"]:
                    raise Conflict("Machine lease expired")
                pr = f"demo-pr/{job_id}"
                db.execute("INSERT INTO publications VALUES (?,?,?)", (job_id, expected, pr))
                db.execute("UPDATE jobs SET pr=? WHERE id=?", (pr, job_id))
                target = "draft"
            elif action == "reject" and state in ("design", "review"):
                target = "rejected"
            elif action == "fresh" and state == "failed":
                prior = db.execute("""SELECT d.request,d.conclusion,i.revision FROM dispatches d
                                      LEFT JOIN dispatch_inputs i ON i.request=d.request
                                      WHERE d.job=? ORDER BY d.rowid DESC LIMIT 1""", (job_id,)).fetchone()
                if not prior or prior["conclusion"] != "success" or prior["revision"] not in (None, row["revision"]):
                    raise Conflict("No completed run to replace")
                if prior["revision"] is None:
                    # Zero is reserved for explicitly abandoned evidence of unknown revision.
                    db.execute("INSERT INTO dispatch_inputs VALUES (?,0)", (prior["request"],))
                    event(db, job_id, "legacy evidence abandoned", {"request": prior["request"]})
                if row["revision"] == 2**63-1:
                    raise Conflict("Revision limit reached")
                target = "queued"
                db.execute("""UPDATE jobs SET revision=revision+1,plan=NULL,evidence=NULL
                              WHERE id=?""", (job_id,))
                event(db, job_id, "revised", {"task": row["task"], "revision": row["revision"]+1})
            elif action == "replan" and state in ("approved", "design", "review") and row["ticket"].startswith(("linear:", "story:")):
                target = "queued"
                db.execute("UPDATE jobs SET plan=NULL,evidence=NULL WHERE id=?", (job_id,))
            elif action == "retry" and (state in ("failed", "rejected") or
                                        (state == "blocked" and row["ticket"].startswith(("linear:", "story:")))):
                target = "queued"
                db.execute("UPDATE jobs SET plan=NULL,evidence=NULL WHERE id=?", (job_id,))
            elif action == "resume" and state == "interrupted":
                target = row["previous"]
            elif action in ("interrupt", "takeover") and state in (
                    "queued", "planning", "approved", "building", "design", "review", "blocked"):
                previous = {"planning": "queued", "building": "approved"}.get(state, state)
                if row["ticket"].startswith(("linear:", "story:")) and previous == "approved":
                    previous = "design"
                target = "held" if action == "takeover" else "interrupted"
                db.execute("""UPDATE jobs SET state=?,previous=?,claim=NULL,nonce=? WHERE id=?""",
                           (target, previous, uuid.uuid4().hex, job_id))
                event(db, job_id, target, {"action": action, "previous": previous})
                return
            elif action == "handback" and state == "held":
                target = row["previous"]
            elif action == "revise" and state in ("held", "blocked", "design", "review"):
                if not isinstance(task, str) or not task.strip() or len(task) > 4000:
                    raise Conflict("Enter a task of 1–4000 characters")
                if row["ticket"].startswith("story:"):
                    title, _, description = task.partition("\n\n")
                    task = self.story_task(title, description)
                if row["revision"] == 2**63-1:
                    raise Conflict("Revision limit reached")
                db.execute("""UPDATE jobs SET task=?,revision=revision+1,plan=NULL,evidence=NULL
                              WHERE id=?""", (task.strip(), job_id))
                target = "held" if state == "held" else "queued"
                event(db, job_id, "revised", {"task": task.strip(), "revision": row["revision"]+1})
            else:
                raise Conflict(f"Cannot {action} a {state} job")
            previous = action if target == "publish_pending" else "queued" if target == "held" else None
            db.execute("UPDATE jobs SET state=?,previous=?,nonce=? WHERE id=?",
                       (target, previous, uuid.uuid4().hex, job_id))
            event(db, job_id, target, {"action": action, "approval": expected})
            if action == "accept_story":
                if not patch:
                    raise Conflict("Missing verified patch")
                db.execute("INSERT INTO story_exports VALUES (?,?,?)",
                           (job_id, patch, story_export_digest(db, find(db, job_id), patch)))

    def snapshot(self, cursor=None):
        with self.transaction() as db:
            machine = self._machine(db)
            try:
                policy = publish.ci_policy()
                ci_error = None
            except publish.PublicationError as error:
                policy = None
                ci_error = str(error)
            pending_creations = [row["id"] for row in db.execute(
                "SELECT id FROM linear_creations WHERE job IS NULL AND sent=1")]
            retries = dict(db.execute("SELECT id,token FROM linear_retries"))
            retry_ids = dict(db.execute("SELECT fingerprint,id FROM linear_creations WHERE id IN "
                                        "(SELECT id FROM linear_retries)"))
            jobs = []
            for row in db.execute("SELECT * FROM jobs ORDER BY id DESC"):
                job = {key: row[key] for key in ("id", "ticket", "task", "state",
                       "revision", "attempt", "pr")}
                job["approval"] = approval(row, machine["generation"])
                remote = db.execute("SELECT 1 FROM cloud_jobs WHERE job=?", (row["id"],)).fetchone()
                job["executor"] = "cloud" if remote else "local"
                imported = self.linear_input(db, row)
                if row["ticket"].startswith("story:"):
                    job["executor"] = "repository"
                    job["repository"] = self.repository_input(db, row)["repository"]
                    job["story"] = True
                if row["ticket"].startswith("linear:"):
                    job["executor"] = "repository"
                if job["executor"] == "repository":
                    job["model_limit"] = self.model_limit
                    job["model_calls"] = db.execute("SELECT count(*) FROM events WHERE job=? AND kind='model call'",
                                                    (row["id"],)).fetchone()[0]
                if imported:
                    job["repository"] = imported["repository"]
                    job["linear"] = vars(imported["ticket"])
                if row["state"] == "draft" and imported:
                    receipt = self.publication_receipt(db, row)
                    ci = receipt.get("ci")
                    job["ci_available"] = type(receipt.get("app_id")) is int and receipt["app_id"] > 0
                    if policy and receipt.get("pr_status") in ("open", "draft") and receipt.get("base_changed") is False:
                        last = db.execute("SELECT kind,created,detail FROM events WHERE job=? AND "
                                          "(kind='draft' OR kind LIKE 'CI %') ORDER BY id DESC LIMIT 1",
                                          (row["id"],)).fetchone()
                        if last["kind"] == "CI requested" or ci is not None:
                            job["ci"] = {"status": "unconfirmed"}
                        if isinstance(ci, dict) and ci.get("policy") != policy:
                            job.pop("ci", None)
                        elif isinstance(ci, dict) and last["kind"] == "CI " + str(ci.get("status")):
                            plan, evidence = json.loads(row["plan"]), json.loads(row["evidence"])
                            approved = digest([plan, evidence])
                            proof = event_fields(last["detail"])
                            if (receipt.get("digest") == approved and receipt.get("pr") == row["pr"]
                                    and proof.get("head") == receipt.get("head") and job["ci_available"]
                                    and receipt.get("base_sha") == plan["commit"] and ci.get("head") == receipt.get("head")
                                    and proof.get("receipt") == digest([row["id"], row["revision"], receipt])):
                                job["ci"] = ci
                    comment = db.execute("SELECT id,body,status FROM linear_comments WHERE job=? AND revision=?",
                                         (row["id"], row["revision"])).fetchone()
                    if comment:
                        job["comment"] = {**dict(comment), "confirmed": comment["status"] == "confirmed"}
                    if (not comment or comment["status"] == "absent") and receipt.get("pr_status") == "draft" and receipt.get("base_changed") is False:
                        try:
                            body = self.verification_summary(db, row, imported)
                            if comment and comment["body"] != body:
                                raise Conflict("The summary has changed")
                            job.setdefault("comment", {"body": body})
                            if machine["mode"] == "on":
                                job["comment"]["approval"] = self.comment_approval(
                                    row, machine["generation"], imported, body, comment["id"] if comment else None)
                        except (Conflict, publish.PublicationError, TypeError, ValueError, KeyError):
                            job["publication_error"] = "Check the draft and verification evidence before posting."
                    job["pr_status"] = receipt.get("pr_status", "draft")
                    if receipt.get("error"):
                        job["publication_error"] = receipt["error"]
                    job["base_changed"] = bool(receipt.get("base_changed"))
                if row["state"] == "publication_pending":
                    intent = db.execute("SELECT branch,head,pr_sent,app_id FROM draft_intents WHERE job=?",
                                        (row["id"],)).fetchone()
                    job["draft_branch"] = intent["branch"] if intent else None
                    job["draft_head"] = intent["head"] if intent else None
                    job["draft_sent"] = bool(intent and intent["pr_sent"])
                    job["branch_sent"] = bool(intent and intent["head"])
                    try:
                        self.check_draft_continuation(db, row)
                        job["can_continue"] = True
                    except (Conflict, TypeError, ValueError):
                        job["can_continue"] = False
                    job["can_retire"] = bool(intent and intent["head"] and not intent["pr_sent"])
                    last = db.execute("SELECT detail FROM events WHERE job=? AND kind='publication_pending' "
                                      "ORDER BY id DESC", (row["id"],)).fetchone()
                    job["publication_error"] = event_fields(last["detail"]).get("error") if last else None
                    if not intent:
                        job["publication_error"] = "Missing publication intent. Inspect the journal before recovery."
                dispatch = db.execute("SELECT run,conclusion FROM dispatches WHERE job=? ORDER BY rowid DESC",
                                      (row["id"],)).fetchone()
                if dispatch:
                    job["cloud"] = dict(dispatch)
                for key in ("plan", "evidence"):
                    job[key] = json.loads(row[key]) if row[key] else None
                jobs.append(job)
            after = 0
            matched = None
            if cursor and re.fullmatch(r"[1-9][0-9]{0,17}:[0-9a-f]{64}", cursor):
                anchor = db.execute("SELECT * FROM events WHERE id=?", (int(cursor.split(":")[0]),)).fetchone()
                if anchor and event_cursor(anchor) == cursor:
                    matched = cursor
                    after = anchor["id"]
            events = [dict(row) for row in db.execute("SELECT * FROM events WHERE id>? ORDER BY id DESC", (after,))]
            latest = event_cursor(events[0]) if events else matched or "0"
            for item in events:
                item["detail"] = event_detail(item["detail"])
            return {"mode": machine["mode"], "generation": machine["generation"],
                    "cloud_enabled": self.cloud_enabled, "jobs": jobs, "events": events,
                    "event_cursor": latest, "events_since": matched, "ci_enabled": bool(policy), "ci_error": ci_error,
                    "pending_creations": pending_creations, "linear_retries": retries,
                    "linear_retry_ids": retry_ids, "linear_team": linear.configured_team()}
