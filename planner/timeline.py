"""Read-only projection from the existing authorized Planner history route."""

import os
import re

from . import policy, trace


def connection(url):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    from psycopg.rows import dict_row

    options = conninfo_to_dict(url).get("options", "")
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=2,
                          options=options + " -c default_transaction_read_only=on -c statement_timeout=2000")



def authorized_scope(db, scope):
    row = db.execute("SELECT repository FROM scopes WHERE id=%s", (scope,)).fetchone()
    if row and row["repository"]:
        grants = policy.resolve(db, scope, row["repository"])
        policy.require(grants, "trace", "script")
        return row["repository"]
    return None


def current_run(scope, job):
    """Resolve the same current identity as Timeline, without reading event details."""
    url = os.getenv("SAARANG_PLANNER_TIMELINE_DB")
    with (connection(url) if url else trace.read_connection()) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if authorized_scope(db, scope) != job["repository"]:
            return None
        row = trace.current_timeline_run(db, scope, job)
        return row["id"] if row and re.fullmatch(r"[0-9a-f]{64}", row["id"]) else None

def snapshot(scope, jobs):
    """Return history plus the exact current-run identity, never raw step data.

    A configured Timeline reader is only used here. It is never passed to
    the Graphify reader, and a failure cannot cause a fallback to it there.
    """
    url = os.getenv("SAARANG_PLANNER_TIMELINE_DB")
    if not url:
        histories, metrics = trace.for_jobs(scope, jobs)
    else:
        histories, metrics = {}, {}
        with connection(url) as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            repository = authorized_scope(db, scope)
            if not repository:
                return histories, metrics, {}
            for job in jobs:
                if job["executor"] != "repository" or job["repository"] != repository:
                    continue
                result = trace.history(db, scope, {"id": job["ticket"], "revision": job["revision"]})
                histories[job["id"]] = result["timeline"]
                if result["run_id"]:
                    metrics[job["id"]] = result["metrics"]

    current = {}
    for job in jobs:
        rows = histories.get(job["id"], [])
        if rows:
            run = rows[0]["run_id"]
            if isinstance(run, str) and re.fullmatch(r"[0-9a-f]{64}", run) and all(row["scope"] == scope and row["request_id"] == job["ticket"]
                   and row["revision"] == job["revision"] and row["run_id"] == run for row in rows):
                current[job["id"]] = {"run": run, "ticket": job["ticket"], "revision": job["revision"]}
    return histories, metrics, current
