"""Refresh the local Graphify repository catalog from committed GitHub source."""
import argparse
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from saarang import linear, runtime, workspaces
from saarang.store import Store

from . import tools


SOURCE_TYPES = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".java", ".rs", ".cs", ".rb", ".c", ".cpp"}
EXCLUDED_DIRS = {"node_modules", "vendor", "dist", "build", "fixtures", "coverage", "astryx"}


def git(root, *args, data=None):
    command = ["git", "--no-replace-objects", *args]
    env = runtime.environment()
    env["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(command, cwd=root, input=data, capture_output=True, env=env, timeout=90)
    if result.returncode:
        raise ValueError(f"git {args[0]} failed")
    return result.stdout


def remote_head(root, repository):
    url = f"https://github.com/{repository}.git"
    output = git(root, "ls-remote", "--symref", url, "HEAD").decode()
    match = re.fullmatch(r"ref: refs/heads/([^\t\n]+)\tHEAD\n([a-f0-9]{40})\tHEAD\n", output)
    if not match:
        raise ValueError("Cannot resolve the default branch")
    return match.groups()


def source_files(root, repository, branch, commit):
    """Fetch to an empty bare repository and read only bounded, tracked source blobs."""
    git(root, "init", "--bare", "--quiet")
    git(root, "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules",
        f"https://github.com/{repository}.git", f"refs/heads/{branch}")
    if git(root, "rev-parse", "FETCH_HEAD").decode().strip() != commit:
        raise ValueError("Default branch moved during indexing")
    paths = []
    total = 0
    for entry in git(root, "ls-tree", "-rlz", commit).split(b"\0"):
        if not entry:
            continue
        header, raw = entry.split(b"\t", 1)
        mode, kind, blob, size = header.split()
        path = Path(raw.decode("utf-8"))
        if kind != b"blob" or mode not in (b"100644", b"100755") or path.suffix not in SOURCE_TYPES:
            continue
        if any(part.startswith(".") or part in EXCLUDED_DIRS for part in path.parts):
            continue
        if path.name.endswith((".min.js", ".bundle.js")) or int(size) > 512 * 1024:
            continue
        total += int(size)
        if total > 16 * 1024 * 1024 or len(paths) >= 2000:
            raise ValueError("Repository exceeds the source budget")
        paths.append((path.as_posix(), blob))
    if not paths:
        raise ValueError("No supported source files")
    output = git(root, "cat-file", "--batch", data=b"".join(blob + b"\n" for _, blob in paths))
    sources = {}
    offset = 0
    for name, blob in paths:
        end = output.index(b"\n", offset)
        actual, kind, size = output[offset:end].split()
        if actual != blob or kind != b"blob":
            raise ValueError("Unverified source blob")
        offset = end + 1
        data = output[offset:offset + int(size)]
        if b"\0" in data or output[offset + len(data):offset + len(data) + 1] != b"\n":
            raise ValueError("Invalid source blob")
        sources[name] = data.decode("utf-8")
        offset += len(data) + 1
    return sources


def refresh(store, repository, previous, image):
    with tempfile.TemporaryDirectory(prefix="saarang-index-") as tmp:
        root = Path(tmp)
        branch, commit = remote_head(root, repository)
        if previous and previous["default_branch"] == branch and not workspaces.index_due(
                previous, commit, int(time.time())):
            return "current"
        sources = source_files(root, repository, branch, commit)
        graph = tools.index(sources, image=image, script=Path(__file__).with_name("graphify_index.py").read_bytes())
    if not isinstance(graph.get("nodes"), list) or not graph["nodes"] or not isinstance(graph.get("edges"), list):
        raise ValueError("Graphify returned an incomplete graph")
    index = {"repository": repository, "default_branch": branch, "commit": commit,
             "indexed_at": int(time.time()), "nodes": len(graph["nodes"]), "edges": len(graph["edges"])}
    store.save_repository_graph(index, graph)
    return f"indexed {commit[:12]} ({len(sources)} files, {index['nodes']} nodes, {index['edges']} edges)"


def run(store, repositories, image):
    """One writer per journal. A failure leaves the last good index available."""
    with store.path.with_suffix(".graphify.lock").open("a") as lock:
        runtime.lock_exclusive(lock)
        targets = {item["repository"].lower() for item in store.list_workspaces()}
        targets.update(name.lower() for name in repositories)
        if linear.configured_repository():
            targets.add(linear.configured_repository())
        if not targets:
            raise ValueError("Connect a workspace or specify a repository")
        previous = {item["repository"].lower(): item for item in store.repository_indexes()}
        failed = False
        for name in sorted(targets):
            try:
                repo = linear.configured_repository(name)
                if not repo:
                    raise ValueError("Use owner/repository")
                result = refresh(store, repo, previous.get(repo), image)
                print(f"{repo} {result}", flush=True)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                failed = True
                reason = str(error) if isinstance(error, ValueError) else type(error).__name__
                print(f"{name} failed ({reason})", flush=True)
        return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path.home() / ".saarang" / "demo.sqlite")
    parser.add_argument("--repository", action="append", default=[])
    parser.add_argument("--image", default=os.getenv("SAARANG_GRAPHIFY_IMAGE"))
    args = parser.parse_args()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", args.image or ""):
        parser.error("Provide the local Graphify image ID via --image or SAARANG_GRAPHIFY_IMAGE")
    try:
        return run(Store(args.db), args.repository, args.image)
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
