"""Immutable artifact snapshots and PostgreSQL capability releases."""
import hashlib
import os
import re
import tempfile
from pathlib import Path

from psycopg.types.json import Jsonb

from . import skills


def root():
    return Path(os.getenv("SAARANG_ARTIFACT_DIR", Path.home() / ".saarang" / "artifacts")).resolve()


def snapshot(raw, suffix):
    checksum = hashlib.sha256(raw).hexdigest()
    reference = f"{checksum}{suffix}"
    folder = root()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / reference
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temporary:
            temporary.write(raw)
        try:
            os.chmod(temporary.name, 0o400)
            try:
                os.link(temporary.name, path)
            except FileExistsError:
                pass
        finally:
            Path(temporary.name).unlink()
    artifact({"digest": checksum, "artifact_path": reference})
    return reference, checksum


def artifact(release):
    reference = release["artifact_path"]
    checksum = release["digest"]
    if not reference or not checksum or not re.fullmatch(r"[a-f0-9]{64}\.(yaml|py)", reference):
        raise PermissionError("Invalid capability artifact")
    path = root() / reference
    if path.is_symlink() or not path.is_file():
        raise PermissionError("Missing or linked capability artifact")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != checksum or path.stem != checksum:
        raise PermissionError("Capability artifact checksum mismatch")
    return raw


def publish(db, name, kind, *, source=None, settings=None, active=True, initial=None):
    """Serialize publication per capability. Repeating setup never reactivates a release."""
    skills.path_for(name)
    with db.transaction():
        identity = db.execute("SELECT kind FROM capabilities WHERE name=%s FOR UPDATE", (name,)).fetchone()
        if not identity:
            db.execute("INSERT INTO capabilities(name,kind) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                       (name, kind))
            identity = db.execute("SELECT kind FROM capabilities WHERE name=%s FOR UPDATE", (name,)).fetchone()
        if identity["kind"] != kind:
            raise ValueError("Capability kind cannot change")
        current = db.execute("""SELECT * FROM capability_versions WHERE capability=%s
                               ORDER BY version DESC LIMIT 1""", (name,)).fetchone()
        if current and initial is not None:
            return current["version"]
        reference = checksum = None
        if source is not None:
            if kind == "skill":
                skills.parse(name, source)
            elif kind in ("tool", "script"):
                compile(source, name, "exec")
            reference, checksum = snapshot(source, ".yaml" if kind == "skill" else ".py")
        elif kind != "tool":
            raise ValueError("A skill or script requires an artifact")
        if source is not None and settings:
            raise ValueError("Choose either an executable or tool settings")
        settings = settings or {}
        if current and current["digest"] == checksum and current["settings"] == settings:
            return current["version"]
        version = current["version"] + 1 if current else (initial or 1)
        db.execute("""INSERT INTO capability_versions
                      (capability,version,active,artifact_path,digest,settings)
                      VALUES (%s,%s,%s,%s,%s,%s)""",
                   (name, version, active, reference, checksum, Jsonb(settings)))
        return version


def set_active(db, name, version, active):
    with db.transaction():
        db.execute("SELECT name FROM capabilities WHERE name=%s FOR UPDATE", (name,))
        row = db.execute("""SELECT * FROM capability_versions WHERE capability=%s AND version=%s""",
                         (name, version)).fetchone()
        if not row:
            raise ValueError(f"Unknown capability version: {name} v{version}")
        if active and "legacy_digest" in row["settings"]:
            raise ValueError("Legacy executable was unavailable during migration")
        if active and row["artifact_path"]:
            artifact(row)
        db.execute("""UPDATE capability_versions SET active=%s
                      WHERE capability=%s AND version=%s""", (active, name, version))
        selected = db.execute("SELECT version FROM active_capabilities WHERE capability=%s", (name,)).fetchone()
        return selected["version"] if selected else None
