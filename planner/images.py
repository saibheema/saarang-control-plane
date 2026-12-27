"""Versioned image bindings. Organization and repository images have disjoint roles."""
import os
import re
from pathlib import Path


def validate(image):
    if not isinstance(image, str) or not re.fullmatch(
            r"(?:[a-z0-9][a-z0-9._:-]*(?:/[a-z0-9][a-z0-9._-]*)+@)?sha256:[a-f0-9]{64}", image):
        raise ValueError("Use a local sha256 image ID or a registry image pinned by digest")
    return image


def register(db, scope, image, *, active=True):
    validate(image)
    with db.transaction():
        owner = db.execute("SELECT level FROM scopes WHERE id=%s FOR UPDATE", (scope,)).fetchone()
        if not owner or owner["level"] not in ("org", "repo"):
            raise ValueError("Choose an organization or repository scope")
        current = db.execute("""SELECT version,image FROM scope_images WHERE scope=%s
                                ORDER BY version DESC LIMIT 1""", (scope,)).fetchone()
        if current and current["image"] == image:
            return current["version"]
        version = current["version"] + 1 if current else 1
        db.execute("""INSERT INTO scope_images(scope,level,version,image,active)
                      VALUES (%s,%s,%s,%s,%s)""", (scope, owner["level"], version, image, active))
        return version


def set_active(db, scope, version, active):
    with db.transaction():
        db.execute("SELECT id FROM scopes WHERE id=%s FOR UPDATE", (scope,))
        changed = db.execute("""UPDATE scope_images SET active=%s WHERE scope=%s AND version=%s""",
                             (active, scope, version))
        if not changed.rowcount:
            raise ValueError("Unknown scope image version")
        selected = db.execute("SELECT version FROM active_scope_images WHERE scope=%s", (scope,)).fetchone()
        return selected["version"] if selected else None


def resolve(db, scopes):
    """Receive the already validated repo → project → division → org lineage."""
    rows = db.execute("""SELECT scope,level,version,image FROM active_scope_images
                         WHERE scope=ANY(%s)""", ([scopes[0], scopes[-1]],)).fetchall()
    result = {"git": None, "developer": None}
    for row in rows:
        role = "git" if row["level"] == "org" else "developer"
        result[role] = {"scope": row["scope"], "version": row["version"], "image": validate(row["image"])}
    return result


def git_reader(binding, repository):
    """Use the trusted organization image for read-only GitHub API requests only."""
    from saarang import project

    image = validate(binding["image"])
    token_file = os.getenv("SAARANG_GITHUB_READ_FILE")
    token = Path(token_file).read_text().strip() if token_file else os.getenv("GH_TOKEN", "").strip()
    if not token:
        raise PermissionError("Configure a read-only GitHub token for the organization intake image")

    def read(path, active):
        prefix = f"repos/{repository}"
        if path != prefix and not path.startswith(prefix + "/"):
            raise PermissionError("Source request outside the configured repository")
        # Pass the token through stdin, never in the Docker command or container config.
        command = ["docker", "run", "--rm", "-i", "--pull=never", "--read-only",
                   "--user=65534:65534", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                   "--pids-limit=64", "--memory=256m", "--tmpfs=/tmp:rw,noexec,nosuid,size=32m",
                   "--env=HOME=/tmp", "--env=GH_PROMPT_DISABLED=1", "--entrypoint=python3", image,
                   "-I", "-B", "-c",
                   'import os,sys; os.environ["GH_TOKEN"]=sys.stdin.read(); '
                   'os.execvp("gh",["gh","api","--method","GET",sys.argv[1]])', path]
        result = project.run(command, active, 30, payload=token)
        if result.returncode:
            raise project.PlanningError("Organization image could not read the repository")
        return project.read_json(result.stdout)

    return read
