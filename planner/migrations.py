"""Lightweight numbered PostgreSQL migration runner with checksum verification."""
import argparse
import hashlib
import os
import re
from pathlib import Path

import psycopg

PLANNER_ROOT = Path(__file__).resolve().parent
CONTROL_PLANE_ROOT = PLANNER_ROOT.parent / "control-plane"
MIGRATION_NAME = re.compile(r"^([0-9]{4}_[a-z0-9_]+)\.sql$")

TRACKER_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    checksum TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def discover(root=PLANNER_ROOT):
    """Return ordered (version, path) tuples: schema.sql baseline + numbered migrations/*.sql."""
    base = Path(root)
    schema = base / "schema.sql"
    if not schema.is_file():
        raise FileNotFoundError(f"Missing baseline schema: {schema}")
    found = [("0001_initial", schema)]
    migrations_dir = base / "migrations"
    if migrations_dir.is_dir():
        for path in sorted(migrations_dir.iterdir()):
            if not path.is_file() or path.suffix != ".sql":
                continue
            match = MIGRATION_NAME.fullmatch(path.name)
            if not match:
                raise ValueError(f"Invalid migration filename: {path.name}")
            version = match.group(1)
            if version == "0001_initial":
                raise ValueError("0001_initial is reserved for schema.sql")
            found.append((version, path))
    return found


def checksum_of(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _lock_key(name):
    return int.from_bytes(hashlib.sha256(name.encode("utf-8")).digest()[:8], "big", signed=True)


def _fetch_applied(db):
    rows = db.execute("SELECT version, checksum FROM schema_migrations ORDER BY version").fetchall()
    result = {}
    for row in rows:
        if isinstance(row, dict):
            result[row["version"]] = row["checksum"]
        else:
            result[row[0]] = row[1]
    return result


def apply(db, root=PLANNER_ROOT):
    """Apply pending migrations inside the caller's transaction (or start one if needed)."""
    entries = discover(root)
    base_name = Path(root).resolve().name

    def _run():
        schema_row = db.execute("SELECT current_schema()").fetchone()
        schema_name = schema_row["current_schema"] if isinstance(schema_row, dict) else schema_row[0]
        db.execute("SELECT pg_advisory_xact_lock(%s)", (_lock_key(f"saarang-migrations:{schema_name}:{base_name}"),))
        db.execute(TRACKER_SQL)
        applied = _fetch_applied(db)
        newly_applied = []
        for version, path in entries:
            sql = path.read_text(encoding="utf-8")
            digest = checksum_of(sql)
            if version in applied:
                if applied[version] != digest:
                    raise RuntimeError(f"Migration {version} checksum mismatch (expected {applied[version]}, got {digest})")
                continue
            db.execute(sql)
            db.execute("INSERT INTO schema_migrations(version, checksum) VALUES (%s, %s)", (version, digest))
            newly_applied.append(version)
        return newly_applied

    if db.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS:
        return _run()
    with db.transaction():
        return _run()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Apply numbered PostgreSQL migrations.")
    parser.add_argument("--root", default=str(PLANNER_ROOT), help="Directory containing schema.sql and optional migrations/")
    parser.add_argument("--dsn", default=os.environ.get("SAARANG_PLANNER_DB") or os.environ.get("DATABASE_URL"))
    args = parser.parse_args(argv)
    if not args.dsn:
        raise SystemExit("Set --dsn, SAARANG_PLANNER_DB or DATABASE_URL")
    with psycopg.connect(args.dsn) as db:
        applied = apply(db, Path(args.root))
    print(f"Applied {len(applied)} migration(s): {', '.join(applied) if applied else 'none'}")


if __name__ == "__main__":
    main()
