"""Versioned image bindings. Organization and repository images have disjoint roles."""
import hashlib
import os
import subprocess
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


def read_snapshot(repository, paths, options, git_image, active):
    """Read a pinned GitHub snapshot or the explicitly authorized local checkout."""
    from saarang import project

    if options.get("local"):
        if git_image:
            raise PermissionError("Local reads cannot override an organization intake image")
        return local_snapshot(repository, paths, options["commit"], options.get("max_bytes", 128000), active)
    reader = git_reader(git_image, repository) if git_image else None
    _, commit, files = project.context(repository, paths, active, max_bytes=options.get("max_bytes", 128000),
                                       reader=reader, commit_sha=options.get("commit"))
    return commit, files


def local_snapshot(repository, paths, commit, limit, active):
    """Read only regular blobs from this checkout's pinned HEAD, with no network fallback."""
    from saarang import project, runtime

    root = Path(__file__).resolve().parents[1]
    git = runtime.executable("git")
    if not git or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise PermissionError("Require a local Git checkout and pinned commit")

    def read(*args):
        project.require_active(active)
        command = [git, "--no-lazy-fetch", "--no-replace-objects", "--literal-pathspecs", *args]
        result = subprocess.run(command, cwd=root, env=runtime.environment(), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=15)
        if result.returncode:
            raise PermissionError("Unable to verify pinned local repository")
        return result.stdout

    origin = read("config", "--local", "--get", "remote.origin.url").decode().strip()
    if origin not in (f"https://github.com/{repository}.git", f"https://github.com/{repository}",
                      f"git@github.com:{repository}.git"):
        raise PermissionError("Local repository does not match the approved mapping")
    if Path(read("rev-parse", "--show-toplevel").decode().strip()).resolve() != root:
        raise PermissionError("Require the planner's own checkout root")
    if read("rev-parse", "--verify", "HEAD").decode().strip() != commit:
        raise PermissionError("Local HEAD changed. Replan before execution.")
    if not paths or any(not re.fullmatch(r"[a-zA-Z0-9_./-]+", path)
                        or set(path.split("/")) & {"", ".", "..", ".git"} for path in paths):
        raise PermissionError("Require approved repository paths")
    files = {}
    for entry in read("ls-tree", "-z", "-l", "--full-tree", commit, "--", *paths).split(b"\0"):
        if not entry:
            continue
        header, name = entry.split(b"\t", 1)
        mode, kind, blob, size = header.split()
        path = name.decode()
        if (path not in paths or mode != b"100644" or kind != b"blob" or not size.isdigit()
                or int(size) > limit or not re.fullmatch(rb"[0-9a-f]{40}", blob)):
            raise PermissionError("Require approved, bounded regular files")
        data = read("cat-file", "blob", blob.decode())
        if (len(data) != int(size) or b"\0" in data
                or hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest().encode() != blob):
            raise PermissionError("Invalid pinned local blob")
        files[path] = data.decode()
    if set(files) != set(paths) or read("rev-parse", "--verify", "HEAD").decode().strip() != commit:
        raise PermissionError("Incomplete or changed local snapshot")
    return commit, files
