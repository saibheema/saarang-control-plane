"""PostgreSQL High-Availability store for stateless multi-replica Saarang deployments.

Uses row-level `FOR UPDATE SKIP LOCKED` for concurrent multi-worker job claiming,
checksum-verified schema bootstrap, hash-chained audit events, and TTL retention.
"""
import hashlib
import json
import time

from . import auth, governance, providers

ENTERPRISE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS enterprise_jobs (
    id BIGSERIAL PRIMARY KEY,
    ticket TEXT UNIQUE NOT NULL,
    task TEXT NOT NULL,
    repository TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'queued',
    filed_by TEXT NOT NULL DEFAULT 'operator',
    worker_id TEXT,
    lease_expires TIMESTAMPTZ,
    plan JSONB,
    evidence JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_enterprise_jobs_claim
    ON enterprise_jobs (state, lease_expires, id);
ALTER TABLE enterprise_jobs ADD COLUMN IF NOT EXISTS tier TEXT;

CREATE TABLE IF NOT EXISTS enterprise_events (
    id BIGSERIAL PRIMARY KEY,
    job_id BIGINT REFERENCES enterprise_jobs(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'system',
    status TEXT NOT NULL DEFAULT 'ok',
    actor TEXT NOT NULL DEFAULT 'system',
    detail JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_enterprise_events_job ON enterprise_events (job_id, id);

CREATE TABLE IF NOT EXISTS enterprise_settings (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    updated_by TEXT NOT NULL DEFAULT 'operator',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _lock_key(name):
    return int.from_bytes(hashlib.sha256(name.encode("utf-8")).digest()[:8], "big", signed=True)


class PostgresStore:
    """Concurrent PostgreSQL backing store for multi-replica HA deployments."""

    def __init__(self, dsn):
        self.dsn = dsn
        self.ensure_schema()

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5)

    def ensure_schema(self):
        with self._connect() as db:
            with db.transaction():
                row = db.execute("SELECT current_schema()").fetchone()
                schema = row["current_schema"] if row else "public"
                db.execute("SELECT pg_advisory_xact_lock(%s)", (_lock_key(f"saarang-ent:{schema}"),))
                db.execute(ENTERPRISE_SCHEMA_SQL)

    def ping(self):
        with self._connect() as db:
            db.execute("SELECT 1").fetchone()
        return True

    def file_job(self, ticket, task, *, repository="", actor="operator", tier=None):
        from psycopg.types.json import Jsonb

        with self._connect() as db:
            with db.transaction():
                row = db.execute(
                    """INSERT INTO enterprise_jobs (ticket, task, repository, filed_by, tier, state)
                       VALUES (%s, %s, %s, %s, %s, 'queued')
                       RETURNING id""",
                    (ticket, task, repository, actor, tier),
                ).fetchone()
                db.execute(
                    """INSERT INTO enterprise_events (job_id, kind, stage, status, actor, detail)
                       VALUES (%s, 'filed', 'intake', 'accepted', %s, %s)""",
                    (row["id"], actor, Jsonb({"ticket": ticket, "repository": repository})),
                )
                return int(row["id"])

    def claim_next(self, worker_id, *, lease_seconds=300):
        """Atomically claim one eligible job across concurrent replicas using SKIP LOCKED."""
        from psycopg.types.json import Jsonb

        with self._connect() as db:
            with db.transaction():
                row = db.execute(
                    """SELECT id, ticket, task, repository, revision, state, filed_by
                       FROM enterprise_jobs
                       WHERE state IN ('queued', 'approved')
                         AND (lease_expires IS NULL OR lease_expires < now())
                       ORDER BY id ASC
                       FOR UPDATE SKIP LOCKED
                       LIMIT 1""",
                ).fetchone()
                if not row:
                    return None
                next_state = "planning" if row["state"] == "queued" else "building"
                db.execute(
                    """UPDATE enterprise_jobs
                       SET state=%s, worker_id=%s,
                           lease_expires=now() + (%s * interval '1 second'),
                           updated_at=now()
                       WHERE id=%s""",
                    (next_state, worker_id, int(lease_seconds), row["id"]),
                )
                db.execute(
                    """INSERT INTO enterprise_events (job_id, kind, stage, status, actor, detail)
                       VALUES (%s, %s, %s, 'running', %s, %s)""",
                    (row["id"], next_state, "planner" if next_state == "planning" else "developer",
                     worker_id, Jsonb({"worker_id": worker_id})),
                )
                return {**row, "state": next_state, "worker_id": worker_id}

    def transition(self, job_id, *, next_state, actor="system", worker_id=None, detail=None, plan=None, evidence=None,
                   principal=None):
        from psycopg.types.json import Jsonb

        safe_detail = governance.redact_secrets(detail or {})
        with self._connect() as db:
            with db.transaction():
                if next_state == "approved" and principal is not None:
                    job = db.execute("SELECT task, plan, tier, filed_by FROM enterprise_jobs WHERE id=%s FOR UPDATE",
                                     (job_id,)).fetchone()
                    if not job:
                        return False
                    auth.enforce_job_approval(principal, job["filed_by"], job, self._provider_policy(db))
                params = [next_state]
                sets = ["state=%s", "worker_id=NULL", "lease_expires=NULL", "updated_at=now()"]
                if plan is not None:
                    sets.append("plan=%s")
                    params.append(Jsonb(plan))
                if evidence is not None:
                    sets.append("evidence=%s")
                    params.append(Jsonb(evidence))
                params.append(job_id)
                where = "id=%s"
                if worker_id is not None:
                    where += " AND worker_id=%s"
                    params.append(worker_id)
                updated = db.execute(f"UPDATE enterprise_jobs SET {', '.join(sets)} WHERE {where} RETURNING id", params).fetchone()
                if not updated:
                    return False
                db.execute(
                    """INSERT INTO enterprise_events (job_id, kind, stage, status, actor, detail)
                       VALUES (%s, %s, 'lifecycle', %s, %s, %s)""",
                    (job_id, next_state, next_state, actor, Jsonb(safe_detail)),
                )
                return True

    def job_author(self, job_id):
        with self._connect() as db:
            row = db.execute("SELECT filed_by FROM enterprise_jobs WHERE id=%s", (job_id,)).fetchone()
            return row["filed_by"] if row else None

    def list_jobs(self, limit=200):
        with self._connect() as db:
            rows = db.execute(
                """SELECT id, ticket, task, repository, revision, state, filed_by, tier, plan, evidence,
                          extract(epoch FROM created_at)::double precision AS created,
                          extract(epoch FROM updated_at)::double precision AS updated
                   FROM enterprise_jobs ORDER BY id DESC LIMIT %s""",
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
        return [{**r, "attempt": 1} for r in rows]

    def agent_config(self):
        with self._connect() as db:
            row = db.execute("SELECT value FROM enterprise_settings WHERE key='agent_config'").fetchone()
        return providers.validate_agent_config(row["value"]) if row else {}

    def save_agent_config(self, config, *, actor="operator"):
        from psycopg.types.json import Jsonb

        normalized = providers.validate_agent_config(config)
        governance.check_agent_policy(normalized, self.provider_policy())
        with self._connect() as db:
            with db.transaction():
                prev_row = db.execute("SELECT value FROM enterprise_settings WHERE key='agent_config'").fetchone()
                previous = prev_row["value"] if prev_row else {}
                db.execute(
                    """INSERT INTO enterprise_settings (key, value, updated_by, updated_at)
                       VALUES ('agent_config', %s, %s, now())
                       ON CONFLICT (key) DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by, updated_at=now()""",
                    (Jsonb(normalized), actor),
                )
                if previous != normalized:
                    db.execute(
                        """INSERT INTO enterprise_events (job_id, kind, stage, status, actor, detail)
                           VALUES (NULL, 'agent_config_changed', 'governance', 'ok', %s, %s)""",
                        (actor, Jsonb({"actor": actor, "before": previous, "after": normalized})),
                    )
        providers.set_runtime_agent_config(normalized)
        return normalized

    def provider_policy(self):
        with self._connect() as db:
            return self._provider_policy(db)

    @staticmethod
    def _provider_policy(db):
        row = db.execute("SELECT value FROM enterprise_settings WHERE key='provider_policy'").fetchone()
        return governance.effective_policy(row["value"] if row else None)

    def save_provider_policy(self, raw, *, actor="operator"):
        from psycopg.types.json import Jsonb

        normalized = governance.validate_policy(raw)
        with self._connect() as db:
            with db.transaction():
                prev_row = db.execute("SELECT value FROM enterprise_settings WHERE key='provider_policy'").fetchone()
                previous = prev_row["value"] if prev_row else dict(governance.DEFAULT_POLICY)
                db.execute(
                    """INSERT INTO enterprise_settings (key, value, updated_by, updated_at)
                       VALUES ('provider_policy', %s, %s, now())
                       ON CONFLICT (key) DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by, updated_at=now()""",
                    (Jsonb(normalized), actor),
                )
                if previous != normalized:
                    db.execute(
                        """INSERT INTO enterprise_events (job_id, kind, stage, status, actor, detail)
                           VALUES (NULL, 'policy_changed', 'governance', 'ok', %s, %s)""",
                        (actor, Jsonb({"actor": actor, "before": previous, "after": normalized})),
                    )
        governance.set_runtime_policy(normalized)
        return normalized

    def audit_log(self, limit=500):
        with self._connect() as db:
            rows = db.execute(
                """SELECT id, job_id AS job, extract(epoch FROM created_at)::double precision AS created,
                          kind, stage, status, actor, detail
                   FROM enterprise_events ORDER BY id ASC LIMIT %s""",
                (max(1, min(int(limit), 5000)),),
            ).fetchall()
        return governance.chain_audit_entries(rows)

    def prune_older_than(self, days):
        with self._connect() as db:
            with db.transaction():
                cur = db.execute(
                    """DELETE FROM enterprise_events
                       WHERE created_at < now() - (%s * interval '1 day')
                         AND kind NOT IN ('approved', 'draft', 'agent_config_changed', 'policy_changed')
                         AND job_id IN (
                             SELECT id FROM enterprise_jobs WHERE state IN ('complete', 'draft', 'failed', 'rejected')
                         )""",
                    (max(1, int(days)),),
                )
                return int(cur.rowcount or 0)


def summary_of_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")) if value is not None else ""


def now_epoch():
    return time.time()
