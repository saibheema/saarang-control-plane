from . import runtime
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
from pathlib import Path

from . import audit, cloud, configurables, fixture, intake_review, linear, project, publish
from .store_cloud import CloudStoreMixin
from .store_common import (
    Conflict,
    approval,
    check_story_review,
    database_timeout,
    digest,
    encode,
    event,
    event_cursor,
    event_detail,
    event_fields,
    find,
    story_export_digest,
)
from .store_linear import LinearStoreMixin
from .store_publish import PublishStoreMixin
from .story_release import StoryReleaseMixin

DRAWIT_REVIEWER = "saarang-reviewer"
DRAWIT_LIMIT = 10
DRAWIT_BYTES = 131072
DRAWIT_ERRORS = (ValueError, TypeError, KeyError, RuntimeError, OSError, OverflowError)


class _DrawitBuild:
    """Keep local diagram records separate from model prompts and approval evidence."""

    def __init__(self, store, row, token):
        self.store = store
        self.row = row
        self.token = token
        self.reference = None
        self.qa_digest = None

    def check_claim(self, db):
        machine = self.store._machine(db)
        current = find(db, self.row["id"])
        if (self.store.stop_requested.is_set() or current["claim"] != self.token
                or current["state"] != "building" or not current["executing"]
                or current["generation"] != machine["generation"]
                or any(current[key] != self.row[key] for key in ("ticket", "generation", "revision", "attempt"))):
            raise Conflict("The Drawit build is no longer current")

    @staticmethod
    def identity(row, candidate, evidence):
        run_id, revision, attempt, _, _ = audit.metadata(row, "building", None)
        return {"run_id": run_id, "revision": revision, "attempt": attempt,
                "candidate": candidate, "evidence": evidence, "reviewer": DRAWIT_REVIEWER}

    @staticmethod
    def bounded(record, identity):
        if not isinstance(record, dict) or any(
                key in record and encode(record[key]) != encode(value) for key, value in identity.items()):
            raise ValueError("Invalid Drawit record identity")
        text = encode({**record, **identity})
        if len(text) > DRAWIT_BYTES:
            raise ValueError("Drawit record exceeds the storage limit")
        return project.read_json(text)

    @staticmethod
    def failed(identity):
        return {**identity, "status": "failed"}

    def review(self, sources, changes, candidate, evidence):
        from . import drawit

        patch = project.unified_patch(sources, changes)
        if (not patch or project.patch_evidence(patch) != evidence
                or project.candidate_digest(changes) != candidate):
            raise Conflict("The Drawit patch or candidate changed")
        identity = self.identity(self.row, candidate, evidence)
        try:
            record = self.bounded(drawit.review(dict(sources), dict(changes), **identity), identity)
        except DRAWIT_ERRORS:
            record = self.failed(identity)
        reference = {**identity, "job_id": self.row["id"], "digest": digest(record)}
        with self.store.transaction() as db:
            self.check_claim(db)
            db.execute("INSERT OR REPLACE INTO drawit_pending(job,record) VALUES (?,?)",
                       (self.row["id"], encode(record)))
            kind = "drawit review failed" if record.get("status") == "failed" else "drawit review"
            event(db, self.row["id"], kind, reference)
        self.reference = reference
        return dict(reference)

    def load_review(self, db):
        item = db.execute("SELECT record FROM drawit_pending WHERE job=?", (self.row["id"],)).fetchone()
        if not item or len(item["record"]) > DRAWIT_BYTES:
            raise ValueError("Missing Drawit review")
        record = project.read_json(item["record"])
        if not isinstance(record, dict) or digest(record) != self.reference["digest"]:
            raise ValueError("Drawit review digest changed")
        return record

    def qa(self, sources, changes, candidate, reference):
        from . import drawit

        if (self.reference is None or encode(reference) != encode(self.reference)
                or candidate != self.reference["candidate"] or project.candidate_digest(changes) != candidate
                or project.patch_evidence(project.unified_patch(sources, changes)) != self.reference["evidence"]):
            raise Conflict("The Drawit review reference changed")
        identity = self.identity(self.row, candidate, reference["evidence"])
        context = {key: identity[key] for key in ("run_id", "revision", "attempt", "candidate")}
        with self.store.transaction() as db:
            self.check_claim(db)
            try:
                record = self.load_review(db)
            except DRAWIT_ERRORS:
                record = self.failed(identity)
        if record.get("status") != "failed":
            try:
                checked = drawit.qa(record, dict(sources), dict(changes), **context)
                record = self.bounded(checked, identity)
                if record.get("status") not in ("ready", "failed"):
                    raise ValueError("Incomplete Drawit QA result")
            except DRAWIT_ERRORS:
                record = self.failed(identity)
        with self.store.transaction() as db:
            self.check_claim(db)
            if self.qa_digest is not None:
                return
            try:
                self.load_review(db)
            except DRAWIT_ERRORS:
                record = self.failed(identity)
            self.persist_qa(db, identity, record)
        self.qa_digest = digest(record)

    def __call__(self, phase, sources, changes, candidate, data):
        with self.store.transaction() as db:
            self.check_claim(db)
        if phase == "review":
            return self.review(sources, changes, candidate, data)
        if phase == "qa":
            return self.qa(sources, changes, candidate, data)
        raise Conflict("Unknown Drawit phase")

    def persist_qa(self, db, identity, record):
        job = self.row["id"]
        final = {**identity, "job_id": job, "digest": digest(record)}
        db.execute("DELETE FROM drawit_pending WHERE job=?", (job,))
        db.execute("INSERT OR REPLACE INTO drawit_artifacts(job,revision,attempt,record,digest,finish_digest) "
                   "VALUES (?,?,?,?,?,NULL)", (job, identity["revision"], identity["attempt"],
                                              encode(record), final["digest"]))
        db.execute("DELETE FROM drawit_artifacts WHERE job=? AND rowid NOT IN "
                   "(SELECT rowid FROM drawit_artifacts WHERE job=? "
                   "ORDER BY revision DESC,attempt DESC LIMIT ?)", (job, job, DRAWIT_LIMIT))
        kind = "drawit qa failed" if record.get("status") == "failed" else "drawit qa"
        event(db, job, kind, final)

    @staticmethod
    def matches(build, candidate, evidence):
        try:
            return (isinstance(build, dict) and type(build.get("passed")) is bool
                    and build.get("candidate") == candidate
                    and isinstance(build.get("changes"), dict) and bool(build["changes"])
                    and project.candidate_digest(build["changes"]) == candidate
                    and isinstance(build.get("diff"), str) and bool(build["diff"])
                    and project.patch_evidence(build["diff"]) == evidence)
        except DRAWIT_ERRORS:
            return False

    def finish(self, db, result):
        self.check_claim(db)
        reference = self.reference
        if reference is None:
            return
        job = self.row["id"]
        db.execute("DELETE FROM drawit_pending WHERE job=?", (job,))
        if self.qa_digest is None or not self.matches(result, reference["candidate"], reference["evidence"]):
            return
        db.execute("UPDATE drawit_artifacts SET finish_digest=? "
                   "WHERE job=? AND revision=? AND attempt=? AND digest=? AND finish_digest IS NULL",
                   (digest(result), job, reference["revision"], reference["attempt"], self.qa_digest))

    @classmethod
    def unfinished(cls, db, job):
        """Project unfinished direct reviews without granting artifact or finish authority."""
        if job["evidence"] is not None or job["state"] not in ("building", "interrupted", "held"):
            return None
        params = (job["id"], job["revision"], job["attempt"])
        events = db.execute(
            "SELECT id,kind,detail,run_id,stage,status,created FROM events "
            "WHERE job=? AND revision=? AND attempt=? AND kind IN "
            "('building','drawit review','drawit review failed','drawit qa','drawit qa failed','review','failed') "
            "ORDER BY id DESC LIMIT 3", params,
        ).fetchall()
        if not events:
            return None
        qa = events[0]["kind"] in ("drawit qa", "drawit qa failed")
        if qa and job["state"] not in ("interrupted", "held"):
            return None
        if len(events) < 2 + int(qa):
            return None
        review, building = events[int(qa):int(qa) + 2]
        failed_review = review["kind"] == "drawit review failed"
        if building["kind"] != "building":
            return None
        if failed_review:
            if not qa or events[0]["kind"] != "drawit qa failed":
                return None
        elif review["kind"] != "drawit review":
            return None
        pending = db.execute("SELECT record FROM drawit_pending WHERE job=?", (job["id"],)).fetchone()
        artifact = db.execute(
            "SELECT record,digest,finish_digest FROM drawit_artifacts WHERE job=? AND revision=? AND attempt=?",
            params,
        ).fetchone()
        if qa:
            if pending or not artifact or artifact["finish_digest"] is not None:
                return None
            item = artifact
        else:
            if not pending or artifact:
                return None
            item = pending
        try:
            from . import drawit

            if not isinstance(item["record"], str) or len(item["record"]) > DRAWIT_BYTES:
                return None
            record = project.read_json(item["record"])
            if not isinstance(record, dict) or "task" in record:
                return None
            candidate, evidence = record["candidate"], record["evidence"]
            if (not isinstance(candidate, str) or not re.fullmatch(r"[0-9a-f]{64}", candidate)
                    or not isinstance(evidence, str) or not re.fullmatch(r"diff:[0-9a-f]{64}", evidence)):
                return None
            identity = cls.identity(job, candidate, evidence)
            if any(key not in record or encode(record[key]) != encode(value) for key, value in identity.items()):
                return None
            status = ("failed" if events[0]["kind"] == "drawit qa failed" else "ready") if qa else "pending"
            if record.get("status") != status or building["run_id"] != identity["run_id"]:
                return None
            receipt = digest(record)
            if qa and artifact["digest"] != receipt:
                return None
            for entry in events[:1 + int(qa)]:
                _, _, _, stage, outcome = audit.metadata(job, entry["kind"], None)
                if (entry["run_id"] != identity["run_id"] or entry["stage"] != stage
                        or entry["status"] != outcome or not isinstance(entry["detail"], str)
                        or len(entry["detail"]) > DRAWIT_BYTES):
                    return None
                fingerprint = receipt
                if qa and not failed_review and entry["id"] == review["id"]:
                    if status == "ready":
                        original = dict(record, status="pending")
                        original.pop("svg", None)
                        fingerprint = digest(drawit._seal(original))
                    else:
                        fingerprint = project.read_json(entry["detail"])["digest"]
                        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                            return None
                expected = {**identity, "job_id": job["id"], "digest": fingerprint}
                if encode(expected) != entry["detail"]:
                    return None
            if failed_review and encode(record) == encode(cls.failed(identity)):
                created = events[0]["created"]
                if type(created) not in (int, float) or not 0 < created < float("inf"):
                    return None
                view = {**identity, "status": "failed", "created": created,
                        "sources": [], "reason": "Diagram unavailable"}
            else:
                view = drawit.public(record)
            if not isinstance(view, dict):
                return None
            if failed_review and ("svg" in record or "spec" in record or "svg" in view or "spec" in view):
                return None
            if (view.get("status") != status or view.get("evidence") != evidence
                    or view.get("candidate") != candidate or view.get("run_id") != identity["run_id"]):
                return None
            result = {**identity, "job_id": job["id"], "digest": receipt, "created": view["created"],
                      "status": "qa_recorded" if qa else "pending"}
            if qa:
                if len(encode(view)) > DRAWIT_BYTES * 4:
                    return None
                result["artifact"] = {**view, **identity, "job_id": job["id"], "digest": receipt}
            return result
        except DRAWIT_ERRORS:
            return None

    @classmethod
    def history(cls, db, job):
        rows = db.execute(
            "SELECT a.revision,a.attempt,a.record,a.digest,a.finish_digest,e.detail,e.run_id,e.created,e.kind "
            "FROM drawit_artifacts a "
            "JOIN events e ON e.id=(SELECT MAX(id) FROM events WHERE job=a.job AND revision=a.revision "
            "AND attempt=a.attempt AND kind IN ('drawit qa','drawit qa failed')) "
            "WHERE a.job=? AND (a.revision<? OR (a.revision=? AND a.attempt<=?)) "
            "ORDER BY a.revision DESC,a.attempt DESC LIMIT ?",
            (job["id"], job["revision"], job["revision"], job["attempt"], DRAWIT_LIMIT),
        )
        history = []
        for item in rows:
            reference = event_fields(item["detail"])
            candidate = reference.get("candidate")
            evidence = reference.get("evidence")
            if (not isinstance(candidate, str) or not re.fullmatch(r"[0-9a-f]{64}", candidate)
                    or not isinstance(evidence, str) or not re.fullmatch(r"diff:[0-9a-f]{64}", evidence)):
                continue
            attempt = {"ticket": job["ticket"], "revision": item["revision"], "attempt": item["attempt"]}
            identity = cls.identity(attempt, candidate, evidence)
            expected = {**identity, "job_id": job["id"], "digest": item["digest"]}
            if (item["run_id"] != identity["run_id"] or encode(expected) != item["detail"]
                    or not isinstance(item["digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["digest"])):
                continue
            current = item["revision"] == job["revision"] and item["attempt"] == job["attempt"]
            if current:
                build = job.get("evidence")
                if (not item["finish_digest"] or not cls.matches(build, candidate, evidence)
                        or digest(build) != item["finish_digest"]):
                    continue
            try:
                if len(item["record"]) > DRAWIT_BYTES:
                    raise ValueError("Oversized Drawit artifact")
                record = project.read_json(item["record"])
                status = "failed" if item["kind"] == "drawit qa failed" else "ready"
                if (not isinstance(record, dict) or record.get("status") != status
                        or digest(record) != item["digest"]
                        or any(key not in record for key in identity)):
                    raise ValueError("Drawit artifact binding changed")
                from . import drawit

                view = drawit.public(cls.bounded(record, identity))
                if not isinstance(view, dict) or len(encode(view)) > DRAWIT_BYTES * 4:
                    raise ValueError("Invalid Drawit public record")
            except DRAWIT_ERRORS:
                view = {"status": "failed"}
            if view.get("status") == "failed":
                created = view.get("created")
                if type(created) not in (int, float) or not 0 < created < float("inf"):
                    created = item["created"]
                if type(created) not in (int, float) or not 0 < created < float("inf"):
                    created = 0.0
                view = {"sources": [], **view, "created": created,
                        "reason": view.get("reason") or "Diagram validation failed"}
                view.pop("svg", None)
                view.pop("spec", None)
            history.append({**view, **expected, "current": current})
        return history


SCHEMA = """
CREATE TABLE IF NOT EXISTS drawit_pending (
    job INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE, record TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drawit_artifacts (
    job INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL, attempt INTEGER NOT NULL, record TEXT NOT NULL, digest TEXT NOT NULL,
    finish_digest TEXT,
    PRIMARY KEY(job, revision, attempt)
);
CREATE TABLE IF NOT EXISTS machine (
    id INTEGER PRIMARY KEY CHECK (id=1),
    mode TEXT NOT NULL, generation INTEGER NOT NULL, expires REAL NOT NULL, boot TEXT
);
CREATE TABLE IF NOT EXISTS workspace (
    id INTEGER PRIMARY KEY CHECK (id=1), settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_configs (
    id INTEGER PRIMARY KEY CHECK (id=1), settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_policies (
    id INTEGER PRIMARY KEY CHECK (id=1), settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_authors (
    job INTEGER PRIMARY KEY REFERENCES jobs(id), subject TEXT NOT NULL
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
CREATE TABLE IF NOT EXISTS story_releases (
    job INTEGER PRIMARY KEY REFERENCES stories(job), grant TEXT NOT NULL, next_check REAL NOT NULL DEFAULT 0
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


class Store(LinearStoreMixin, CloudStoreMixin, PublishStoreMixin, StoryReleaseMixin):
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
            columns = {col[1] for col in db.execute("PRAGMA table_info(drawit_artifacts)")}
            if "finish_digest" not in columns:
                db.execute("ALTER TABLE drawit_artifacts ADD COLUMN finish_digest TEXT")
                # Legacy QA writes shared the finish transaction. Require its build event as well.
                rows = db.execute(
                    "SELECT a.rowid,j.evidence FROM drawit_artifacts a JOIN jobs j ON j.id=a.job "
                    "AND j.revision=a.revision AND j.attempt=a.attempt WHERE EXISTS "
                    "(SELECT 1 FROM events e WHERE e.job=a.job AND e.revision=a.revision "
                    "AND e.attempt=a.attempt AND e.kind IN ('review','failed') AND e.detail=j.evidence)"
                ).fetchall()
                for rowid, evidence in rows:
                    try:
                        receipt = digest(project.read_json(evidence))
                    except DRAWIT_ERRORS:
                        continue
                    db.execute("UPDATE drawit_artifacts SET finish_digest=? WHERE rowid=?", (receipt, rowid))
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
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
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

    def agent_config(self):
        from . import providers

        with self.transaction() as db:
            row = db.execute("SELECT settings FROM agent_configs WHERE id=1").fetchone()
            if not row:
                return {}
            saved = project.read_json(row["settings"])
            return providers.validate_agent_config(saved)

    def save_agent_config(self, config, *, actor="operator"):
        from . import governance, providers

        normalized = providers.validate_agent_config(config)
        policy = self.provider_policy()
        governance.check_agent_policy(normalized, policy)
        with self.transaction() as db:
            row = db.execute("SELECT settings FROM agent_configs WHERE id=1").fetchone()
            previous = project.read_json(row["settings"]) if row else {}
            db.execute("INSERT OR REPLACE INTO agent_configs VALUES(1, ?)", (encode(normalized),))
            if previous != normalized:
                event(db, None, "agent_config_changed", {
                    "actor": actor, "before": previous, "after": normalized,
                })
                # Invalidate pending plan/candidate approvals when active agent models change.
                for pending_row in db.execute(
                    "SELECT id FROM jobs WHERE state IN ('design', 'review')"
                ).fetchall():
                    db.execute("UPDATE jobs SET nonce=? WHERE id=?", (uuid.uuid4().hex, pending_row["id"]))
        providers.set_runtime_agent_config(normalized)
        return normalized

    def provider_policy(self):
        with self.transaction() as db:
            return self._provider_policy(db)

    @staticmethod
    def _provider_policy(db):
        from . import governance

        row = db.execute("SELECT settings FROM provider_policies WHERE id=1").fetchone()
        saved = project.read_json(row["settings"]) if row else None
        return governance.effective_policy(saved)

    def save_provider_policy(self, raw, *, actor="operator"):
        from . import governance

        normalized = governance.validate_policy(raw)
        with self.transaction() as db:
            row = db.execute("SELECT settings FROM provider_policies WHERE id=1").fetchone()
            previous = project.read_json(row["settings"]) if row else dict(governance.DEFAULT_POLICY)
            db.execute("INSERT OR REPLACE INTO provider_policies VALUES(1, ?)", (encode(normalized),))
            if previous != normalized:
                event(db, None, "policy_changed", {"actor": actor, "before": previous, "after": normalized})
        governance.set_runtime_policy(normalized)
        return normalized

    def record_job_author(self, job_id, subject):
        if not subject:
            return
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO job_authors VALUES(?, ?)", (job_id, str(subject)))

    def job_author(self, job_id):
        with self.transaction() as db:
            row = db.execute("SELECT subject FROM job_authors WHERE job=?", (job_id,)).fetchone()
            return row["subject"] if row else None

    def audit_log(self, limit=500):
        from . import governance

        safe_limit = max(1, min(int(limit or 500), 5000))
        with self.transaction() as db:
            rows = db.execute(
                "SELECT id, job, created, kind, detail, stage, status FROM events ORDER BY id ASC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        records = [{
            "id": r["id"], "job": r["job"], "created": r["created"],
            "kind": r["kind"], "stage": r["stage"], "status": r["status"],
            "detail": event_detail(r["detail"]),
        } for r in rows]
        return governance.chain_audit_entries(records)

    def prune_older_than(self, days):
        cutoff = time.time() - max(1, int(days)) * 86400
        with self.transaction() as db:
            deleted = db.execute(
                """DELETE FROM events WHERE created < ? AND job IN (
                       SELECT id FROM jobs WHERE state IN ('complete', 'draft', 'failed', 'rejected')
                   ) AND kind NOT IN ('approved', 'draft', 'agent_config_changed', 'policy_changed')""",
                (cutoff,),
            ).rowcount
            return int(deleted or 0)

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

    def file(self, task, ticket=None, revision=1, delivery=None, source="demo", executor="local",
             *, author=None, target=None):
        with self.dispatch_lock:
            return self._file(task, ticket, revision, delivery, source, executor, author=author, target=target)

    @staticmethod
    def story_task(title, description):
        if not isinstance(title, str) or not isinstance(description, str) or not title.strip() or not description.strip():
            raise ValueError("Enter a title and acceptance criteria")
        if "\n" in title or "\r" in title or len(title) > 250:
            raise ValueError("Use a single-line title of up to 250 characters")
        intake_review.require_safe(title, description)
        return title.strip() + "\n\n" + description.strip()

    def file_story(self, delivery, repository, title, description, *, author=None, target=None):
        if not repository or (repository != linear.configured_repository() and not (
                target and any(item["repository"].lower() == repository for item in self.repository_indexes()))):
            raise Conflict("Select the configured repository")
        if not isinstance(delivery, str) or str(uuid.UUID(delivery, version=4)) != delivery:
            raise ValueError("Invalid story ID")
        with self.dispatch_lock, self.transaction() as db:
            job = self._file(self.story_task(title, description), delivery, 1, delivery, "story", "local", db,
                             author=author, target=target)
            db.execute("INSERT OR IGNORE INTO stories VALUES (?,?)", (job, repository))
            if db.execute("SELECT repository FROM stories WHERE job=?", (job,)).fetchone()[0] != repository:
                raise Conflict("This story belongs to another repository")
            self._pin_profile(db, job, repository)
            return job

    def _pin_profile(self, db, job, repository):
        self._ensure_kv_table(db)
        key = f"job_profile:{job}"
        if db.execute("SELECT 1 FROM saarang_kv WHERE k=?", (key,)).fetchone():
            return
        profile = configurables.local_profile(db, self, repository)
        profile.pop("test_command", None)
        db.execute("INSERT INTO saarang_kv VALUES (?,?)", (key, encode(profile)))

    def _file(self, task, ticket, revision, delivery, source, executor, transaction=None, *, author=None, target=None):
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
            # A replay must never replace the author or lower the risk of the same revision.
            if not current or revision > current["revision"]:
                if author:
                    db.execute("INSERT OR REPLACE INTO job_authors VALUES(?, ?)", (job, author))
                if target:
                    self._set_job_target(db, job, **target)
                    if source != "story" and target.get("repository"):
                        self._pin_profile(db, job, str(target["repository"]).strip())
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
                                 AND state IN ('approved','publish_pending','release_waiting') AND claim IS NULL"""):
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
            row = db.execute("""SELECT * FROM jobs WHERE (state IN ('approved','queued','publish_pending')
                                OR (state='release_waiting' AND id IN (SELECT job FROM story_releases WHERE next_check<=?)))
                                AND (ticket LIKE 'linear:%' OR ticket LIKE 'story:%') = ?
                                AND (state='queued' OR (ticket NOT LIKE 'linear:%' AND ticket NOT LIKE 'story:%')
                                     OR COALESCE(json_extract(plan, '$.image'), '') <> '')
                                AND (? OR id NOT IN (SELECT job FROM cloud_jobs))
                                ORDER BY state,id LIMIT 1""", (time.time(), queue == "repository", self.cloud_enabled)).fetchone()
            if not row:
                return None
            state = {"queued": "planning", "publish_pending": "publishing", "release_waiting": "publishing"}.get(
                row["state"], "building")
            token = uuid.uuid4().hex
            db.execute("""UPDATE jobs SET state=?,claim=?,generation=?,expires=?,executing=0,
                          attempt=attempt+? WHERE id=?""",
                       (state, token, generation, now+20,
                        int(state == "planning"), row["id"]))
            # A CI poll is a read of an existing PR, not a new publication.
            if row["state"] != "release_waiting":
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
        diagram = None
        try:
            if row["ticket"].startswith(("linear:", "story:")):
                with self.transaction() as db:
                    imported = self.repository_input(db, row)
                    profile = self._profile(db, row["id"])
                    feedback = None
                    if row["state"] == "planning" and row["attempt"] > 1:
                        previous = db.execute(
                            "SELECT kind,detail FROM events WHERE job=? AND revision=? AND attempt=? "
                            "AND kind IN ('blocked','failed') ORDER BY id DESC LIMIT 1",
                            (row["id"], row["revision"], row["attempt"] - 1),
                        ).fetchone()
                        if previous:
                            prior = event_fields(previous["detail"])
                            assessment = prior.get("assessment") or {}
                            if (previous["kind"] == "failed" and prior.get("passed") is False
                                    and prior.get("review") and prior.get("base")):
                                feedback = {"commit": prior["base"], "critic": prior.get("critic"),
                                            "judge": prior["review"]}
                            elif (previous["kind"] == "blocked" and assessment.get("passed") is False
                                  and assessment.get("judge") and prior.get("commit")):
                                feedback = {"commit": prior["commit"], "critic": assessment.get("critic"),
                                            "judge": assessment["judge"]}
                    if row["state"] == "publishing" and row["ticket"].startswith("linear:"):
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
                if not tracker:
                    with self.transaction() as db:
                        ticket.branch = self._job_meta(db, row["id"]).get("branch")
                needs_setup = not tracker and row["state"] == "planning" and imported["repository"] != linear.configured_repository()
                if not needs_setup and ((tracker and ticket.team != linear.configured_team())
                                        or imported["repository"] != linear.configured_repository()):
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
                if row["state"] == "publishing" and not tracker:
                    result = self.publish_story(row, imported, active)
                    state = "release_waiting"
                elif row["state"] == "publishing":
                    result = self._publish(row, ticket, imported["repository"], active, intent)
                    state = "draft"
                elif row["state"] == "planning":
                    if needs_setup:
                        result = {"question": f"Configure {imported['repository']} as the execution repository and retry."}
                    else:
                        options = {"feedback": feedback} if feedback else {}
                        if profile.get("skills"):
                            options["skills"] = profile["skills"]
                        if profile.get("instructions"):
                            options["skill_instructions"] = profile["instructions"]
                        if profile.get("graphify") is False:
                            options["use_graphify"] = False
                        result = project.plan(ticket, imported["repository"], active, lock_fd, reserve, **options)
                    state = "blocked" if "question" in result else "design"
                else:
                    plan = json.loads(row["plan"])
                    if plan["repository"] != imported["repository"]:
                        raise Conflict("The plan references a different repository")
                    from . import drawit

                    options = {}
                    if drawit.enabled():
                        diagram = _DrawitBuild(self, row, token)
                        options["diagram"] = diagram
                    result = project.build(ticket, plan, active, lock_fd, self.track_worker, reserve, progress,
                                           **options)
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
                if row["ticket"].startswith("story:"):
                    self.record_story_release(db, row, result)
                    return True
                if state == "draft":
                    db.execute("INSERT INTO publications VALUES (?,?,?)",
                               (row["id"], result["digest"], result["pr"]))
                    db.execute("UPDATE jobs SET pr=? WHERE id=?", (result["pr"], row["id"]))
                    db.execute("DELETE FROM draft_intents WHERE job=?", (row["id"],))
            elif row["state"] == "planning":
                db.execute("UPDATE jobs SET plan=? WHERE id=?", (detail, row["id"]))
                if result.get("graphify"):
                    event(db, row["id"], "graphify_index", {
                        key: result["graphify"][key] for key in ("commit", "nodes", "edges", "indexed_paths", "digest")
                    })
            else:
                if diagram is not None and diagram.reference is not None:
                    if (current["attempt"] != row["attempt"] or current["generation"] != row["generation"]
                            or current["generation"] != self._machine(db)["generation"] or not current["executing"]):
                        return False
                    diagram.finish(db, result)
                db.execute("UPDATE jobs SET evidence=? WHERE id=?", (detail, row["id"]))
            db.execute("UPDATE jobs SET state=?,claim=NULL WHERE id=?", (state, row["id"]))
            event(db, row["id"], state, result)
            return True

    def _approval_job(self, db, row):
        return {"task": row["task"], "plan": json.loads(row["plan"] or "null"), **self._job_meta(db, row["id"])}

    def act_as(self, principal, job_id, action, expected, task=None, *, directions=None):
        """Check public approvals against the journal revision being acted on."""
        from . import auth

        def authorize(db, row):
            author = db.execute("SELECT subject FROM job_authors WHERE job=?", (job_id,)).fetchone()
            job = self._approval_job(db, row)
            auth.enforce_job_approval(principal, author["subject"] if author else None, job, self._provider_policy(db))

        gate = authorize if action in ("approve", "publish", "continue_draft", "accept_story", "release_story") else None
        self.act(job_id, action, expected, task, authorize=gate)
        if directions and str(directions).strip():
            self.record_run_note(job_id, "steered", "operator", "accepted",
                                 {"actor": principal.subject if principal else "operator",
                                  "guidance": str(directions).strip()[:2000]})

    def act(self, job_id, action, expected, task=None, *, authorize=None):
        if action == "release_story":
            return self.approve_story_release(job_id, expected, task, authorize)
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
                if authorize:
                    authorize(db, row)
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
            return self._act(job_id, action, expected, task, generation, app_id, patch, continuation,
                             authorize=authorize)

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

    def _act(self, job_id, action, expected, task, generation=None, app_id=None, patch=None, continuation=None,
             *, authorize=None):
        with self.transaction() as db:
            machine = self._machine(db)
            row = find(db, job_id)
            if generation is not None and (self.stop_requested.is_set() or machine["mode"] != "on"
                                           or machine["generation"] != generation):
                raise Conflict("Runner stopped during approval")
            if expected != approval(row, machine["generation"]):
                raise Conflict("Job changed. Refresh before acting.")
            if authorize:
                authorize(db, row)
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
                    if row["pr"]:
                        job["pr_status"] = "merged" if row["state"] == "complete" else "open"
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
                if row["state"] == "publication_pending" and job.get("story"):
                    last = db.execute("SELECT detail FROM events WHERE job=? AND kind='publication_pending' "
                                      "ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
                    job["publication_error"] = event_fields(last["detail"]).get("error") if last else None
                elif row["state"] == "publication_pending":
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
                if job["executor"] == "repository":
                    diagrams = _DrawitBuild.history(db, job)
                    if diagrams:
                        job["drawit"] = diagrams
                    unfinished = _DrawitBuild.unfinished(db, job)
                    if unfinished:
                        job["drawit_unfinished"] = unfinished
                meta = self._job_meta(db, row["id"])
                profile = self._profile(db, row["id"])
                if profile.get("skills"):
                    job["assigned_skills"] = profile["skills"]
                if meta.get("repository") and not job.get("repository"):
                    job["repository"] = meta["repository"]
                for key in ("branch", "tier"):
                    if meta.get(key):
                        job[key] = meta[key]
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

    def file_job(self, task, ticket=None, executor="local"):
        """Convenience wrapper returning updated snapshot after filing a task."""
        self.file(task, ticket=ticket, executor=executor)
        return self.snapshot()

    def record_run_note(self, job_id, kind, stage, status, detail=None):
        """Record a structured v0.2 ADLC event (steer, consult, diff_comment, conflict, compare)."""
        with self.transaction() as db:
            row = find(db, int(job_id))
            event(db, row["id"], kind, {"stage": stage, "status": status, **(detail or {})})
        return self.snapshot()

    def edit_plan(self, job_id, expected, updates):
        """Interactive Plan Gate editor: update bounded plan fields under optimistic approval guard."""
        if not isinstance(updates, dict):
            raise ValueError("Plan updates must be a JSON object")
        with self.dispatch_lock, self.transaction() as db:
            machine = self._machine(db)
            row = find(db, int(job_id))
            if row["state"] not in ("design", "blocked", "held"):
                raise Conflict(f"Cannot edit plan while run is {row['state']}")
            if expected and approval(row, machine["generation"]) != expected:
                raise Conflict("Run changed; refresh before editing plan")
            plan = json.loads(row["plan"]) if row["plan"] else {}
            if "change" in updates and isinstance(updates["change"], str):
                plan["change"] = updates["change"].strip()
            if "files" in updates and isinstance(updates["files"], list):
                plan["files"] = [str(f).strip() for f in updates["files"] if str(f).strip()]
            if "checks" in updates and isinstance(updates["checks"], list):
                plan["checks"] = [str(c).strip() for c in updates["checks"] if str(c).strip()]
            if "test_command" in updates and isinstance(updates["test_command"], str):
                plan["test_command"] = updates["test_command"].strip()
            if "tier" in updates and updates["tier"] in ("T0", "T1", "T2", "T3") and plan.get("tier") != "T2":
                plan["tier"] = updates["tier"]
            db.execute("UPDATE jobs SET plan=?, nonce=? WHERE id=?",
                       (encode(plan), uuid.uuid4().hex, row["id"]))
            event(db, row["id"], "plan_edited", {"fields": sorted(updates.keys())})
        return self.snapshot()

    def ci_heal_job(self, job_id, expected, failure_log, max_attempts=2):
        """Trigger a bounded self-healing CI iteration (strictly capped at max_attempts)."""
        from . import auth

        log_text = str(failure_log or "").strip()
        if not log_text:
            raise ValueError("Provide the CI failure log to heal")
        cap = max(1, min(3, int(max_attempts)))
        with self.dispatch_lock, self.transaction() as db:
            machine = self._machine(db)
            row = find(db, int(job_id))
            if expected and approval(row, machine["generation"]) != expected:
                raise Conflict("Run changed; refresh before starting CI self-heal")
            if row["state"] not in ("failed", "draft", "review", "complete"):
                raise Conflict(f"Cannot self-heal CI from state {row['state']}")
            prior = db.execute(
                "SELECT count(*) FROM events WHERE job=? AND kind='ci_heal'", (row["id"],)
            ).fetchone()[0]
            if prior >= cap:
                raise Conflict(f"CI self-heal limit reached ({cap}/{cap} attempts); human intervention required")
            plan = json.loads(row["plan"]) if row["plan"] else {}
            plan["ci_failure_context"] = log_text[:4000]
            # A retry changes the plan. A webhook or operator cannot grant a new independent approval.
            independent = auth.requires_independent_approval(self._approval_job(db, row), self._provider_policy(db))
            state = "design" if independent else "approved"
            db.execute(
                "UPDATE jobs SET state=?, attempt=attempt+1, plan=?, nonce=? WHERE id=?",
                (state, encode(plan), uuid.uuid4().hex, row["id"]),
            )
            event(db, row["id"], "ci_heal", {
                "attempt": prior + 1, "max_attempts": cap, "failure_excerpt": log_text[:500],
            })
        return self.snapshot()

    def _ensure_kv_table(self, db):
        db.execute("CREATE TABLE IF NOT EXISTS saarang_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")

    def list_workspaces(self):
        with self.transaction() as db:
            self._ensure_kv_table(db)
            if db.execute("SELECT 1 FROM saarang_kv WHERE k=?", (configurables.KEY,)).fetchone():
                return configurables.workspace_defaults(db, self)
            return self._workspaces(db)

    def _workspaces(self, db):
        from .workspaces import merge_indexed_workspaces

        row = db.execute("SELECT v FROM saarang_kv WHERE k='workspaces_v02'").fetchone()
        manual = json.loads(row["v"]) if row else []
        return merge_indexed_workspaces(manual, self._repository_indexes(db))

    @staticmethod
    def _repository_indexes(db):
        return [json.loads(row["v"]) for row in db.execute(
            "SELECT v FROM saarang_kv WHERE k GLOB 'graphify:repository:*'")]

    def repository_indexes(self):
        with self.transaction() as db:
            self._ensure_kv_table(db)
            return self._repository_indexes(db)

    def save_repository_graph(self, index, graph):
        """Publish a completed graph and its small selector projection atomically."""
        repository = index["repository"].lower()
        with self.transaction() as db:
            self._ensure_kv_table(db)
            db.executemany("INSERT OR REPLACE INTO saarang_kv(k,v) VALUES(?,?)", [
                (f"graphify:graph:{repository}", encode(graph)),
                (f"graphify:repository:{repository}", encode(index)),
            ])
            event(db, None, "repository indexed", index)

    def save_workspace_entry(self, entry):
        with self.transaction() as db:
            return self._save_workspace_entry(db, entry)

    def _save_workspace_entry(self, db, entry):
        from . import workspaces

        validated = workspaces.validate_workspace(entry)
        self._ensure_kv_table(db)
        row = db.execute("SELECT v FROM saarang_kv WHERE k='workspaces_v02'").fetchone()
        items = json.loads(row["v"]) if row else []
        items = [item for item in items if item.get("id") != validated["id"]]
        items.append(validated)
        db.execute("INSERT OR REPLACE INTO saarang_kv VALUES('workspaces_v02', ?)", (encode(items),))
        event(db, None, "workspace_registered", {"workspace": validated["id"], "lineage": validated["lineage"]})
        return items

    def delete_workspace_entry(self, ws_id):
        with self.transaction() as db:
            self._ensure_kv_table(db)
            row = db.execute("SELECT v FROM saarang_kv WHERE k='workspaces_v02'").fetchone()
            items = [item for item in (json.loads(row["v"]) if row else []) if item.get("id") != ws_id]
            db.execute("INSERT OR REPLACE INTO saarang_kv VALUES('workspaces_v02', ?)", (encode(items),))
            return items

    @staticmethod
    def _job_meta(db, job_id):
        return Store._job_value(db, f"job_meta:{job_id}")

    @staticmethod
    def _profile(db, job_id):
        return Store._job_value(db, f"job_profile:{job_id}")

    @staticmethod
    def _job_value(db, key):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='saarang_kv'").fetchone():
            return {}
        row = db.execute("SELECT v FROM saarang_kv WHERE k=?", (key,)).fetchone()
        return json.loads(row["v"]) if row else {}

    def set_job_target(self, job_id, **target):
        """Attach target repository, branch, explicit risk tier, and initial directions to a run."""
        with self.transaction() as db:
            self._set_job_target(db, int(job_id), **target)

    def _set_job_target(self, db, job_id, *, repository="", branch="", tier=None, directions=""):
        meta = {}
        if repository:
            meta["repository"] = str(repository).strip()
        if branch:
            meta["branch"] = str(branch).strip()
        if tier in ("T0", "T1", "T2", "T3"):
            meta["tier"] = tier
        if meta:
            self._ensure_kv_table(db)
            previous = self._job_meta(db, job_id)
            if previous.get("tier") == "T2":
                meta["tier"] = "T2"
            updated = {**previous, **meta}
            if updated != previous:
                db.execute("INSERT OR REPLACE INTO saarang_kv VALUES(?, ?)", (f"job_meta:{job_id}", encode(updated)))
                db.execute("UPDATE jobs SET nonce=? WHERE id=?", (uuid.uuid4().hex, job_id))
        if directions and str(directions).strip():
            event(db, job_id, "steered", {"stage": "operator", "status": "accepted", "guidance": str(directions).strip()[:2000]})

    def list_playbooks(self):
        with self.transaction() as db:
            self._ensure_kv_table(db)
            row = db.execute("SELECT v FROM saarang_kv WHERE k='playbooks_v03'").fetchone()
            return json.loads(row["v"]) if row else []

    def add_playbook_rule(self, source_kind, text, *, repository="", scope="repo", file_hint="", actor="operator"):
        from . import playbooks

        rule = playbooks.distill_rule(
            source_kind, text, repository=repository, scope=scope, file_hint=file_hint, actor=actor,
        )
        with self.transaction() as db:
            self._ensure_kv_table(db)
            row = db.execute("SELECT v FROM saarang_kv WHERE k='playbooks_v03'").fetchone()
            existing = json.loads(row["v"]) if row else []
            updated, saved = playbooks.upsert_playbook_rule(existing, rule)
            db.execute("INSERT OR REPLACE INTO saarang_kv VALUES('playbooks_v03', ?)", (encode(updated),))
            event(db, None, "playbook_learned", {"id": saved["id"], "scope": saved["scope"], "repository": saved["repository"]})
            return updated, saved

    def toggle_playbook_rule(self, rule_id, enabled):
        with self.transaction() as db:
            self._ensure_kv_table(db)
            row = db.execute("SELECT v FROM saarang_kv WHERE k='playbooks_v03'").fetchone()
            items = json.loads(row["v"]) if row else []
            for item in items:
                if item.get("id") == rule_id:
                    item["enabled"] = bool(enabled)
            db.execute("INSERT OR REPLACE INTO saarang_kv VALUES('playbooks_v03', ?)", (encode(items),))
            return items

    def delete_playbook_rule(self, rule_id):
        with self.transaction() as db:
            self._ensure_kv_table(db)
            row = db.execute("SELECT v FROM saarang_kv WHERE k='playbooks_v03'").fetchone()
            items = [item for item in (json.loads(row["v"]) if row else []) if item.get("id") != rule_id]
            db.execute("INSERT OR REPLACE INTO saarang_kv VALUES('playbooks_v03', ?)", (encode(items),))
            return items
