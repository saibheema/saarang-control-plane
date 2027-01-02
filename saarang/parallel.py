"""Bounded parallel execution pool (max 3) & same-repo branch conflict detection."""
from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import threading

MAX_PARALLEL_CAP = 3


def resolve_max_parallel(configured=None):
    """Clamp parallel story concurrency strictly to 1..3."""
    raw = configured if configured is not None else os.getenv("SAARANG_MAX_PARALLEL_RUNS", "3")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = MAX_PARALLEL_CAP
    return max(1, min(MAX_PARALLEL_CAP, value))


class ParallelRunPool:
    """Thread-safe bounded pool running up to 3 ADLC stories concurrently."""

    def __init__(self, max_workers=None):
        self.max_workers = resolve_max_parallel(max_workers)
        self._executor = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="saarang-run")
        self._lock = threading.Lock()
        self._active = {}  # job_id -> Future

    def submit(self, job_id, fn, *args, **kwargs):
        with self._lock:
            self._prune_locked()
            if job_id in self._active or len(self._active) >= self.max_workers:
                return None
            future = self._executor.submit(fn, *args, **kwargs)
            self._active[job_id] = future
            return future

    def _prune_locked(self):
        done = [jid for jid, fut in self._active.items() if fut.done()]
        for jid in done:
            self._active.pop(jid, None)

    def status(self):
        with self._lock:
            self._prune_locked()
            return {
                "max_workers": self.max_workers,
                "active_count": len(self._active),
                "active_job_ids": sorted(self._active.keys()),
                "available_slots": max(0, self.max_workers - len(self._active)),
            }

    def shutdown(self, wait=True):
        self._executor.shutdown(wait=wait)


def _job_files(job):
    plan = job.get("plan") or {}
    files = set()
    for item in plan.get("files") or []:
        if isinstance(item, str) and item.strip():
            files.add(item.strip())
    for item in plan.get("scope") or []:
        if isinstance(item, str) and item.strip():
            files.add(item.strip())
    single = plan.get("file")
    if isinstance(single, str) and single.strip():
        files.add(single.strip())
    diff = (job.get("evidence") or {}).get("diff") or ""
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            files.add(line[6:].strip())
    return sorted(files)


def _job_branch(job):
    plan = job.get("plan") or {}
    return plan.get("branch") or f"saarang/run-{job.get('id')}"


def _git_merge_tree_conflicts(repo_path, branch_a, branch_b):
    """Best-effort real git merge-tree conflict check when local repo & both refs exist."""
    if not repo_path:
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "merge-tree", "--write-tree", "--name-only", branch_a, branch_b],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            return []
        conflicts = []
        for line in (proc.stdout + "\n" + proc.stderr).splitlines():
            if "CONFLICT" in line:
                conflicts.append(line.strip())
        return conflicts
    except Exception:
        return []


def analyze_branch_conflicts(target_job, all_jobs, repo_path=None):
    """Detect overlapping files & branch dependencies against other active runs on the same repo."""
    target_id = target_job.get("id")
    target_repo = target_job.get("repository") or "default"
    target_branch = _job_branch(target_job)
    target_files = set(_job_files(target_job))
    conflicts = []

    for other in all_jobs:
        other_id = other.get("id")
        if other_id == target_id:
            continue
        if (other.get("repository") or "default") != target_repo:
            continue
        if other.get("state") in ("rejected", "stale"):
            continue
        other_branch = _job_branch(other)
        other_files = set(_job_files(other))
        overlapping = sorted(target_files & other_files)
        git_notes = _git_merge_tree_conflicts(repo_path, target_branch, other_branch) if repo_path else []
        if not overlapping and not git_notes:
            continue
        # Recommend merging the earlier-completed or lower-id run first to minimize rebase churn.
        merge_first = other if (other.get("state") in ("complete", "draft", "published") or other_id < target_id) else target_job
        merge_second = target_job if merge_first is other else other
        first_branch = _job_branch(merge_first)
        second_branch = _job_branch(merge_second)
        steps = [
            f"1. Merge Run #{merge_first['id']} (`{first_branch}`) into `main` first (smaller blast radius / earlier completion).",
            f"2. Rebase Run #{merge_second['id']} (`{second_branch}`) onto updated `main`:",
            f"   `git fetch origin && git checkout {second_branch} && git rebase origin/main`",
            f"3. Resolve overlapping file(s): {', '.join(f'`{f}`' for f in overlapping) or 'see git merge-tree output'}.",
            "4. Re-run deterministic checks (`python -m unittest` / `saarang` QA Verifier), then `git push --force-with-lease`.",
        ]
        conflicts.append({
            "other_job_id": other_id,
            "other_ticket": other.get("ticket") or f"ADLC-{other_id}",
            "other_state": other.get("state"),
            "other_branch": other_branch,
            "other_pr": other.get("pr"),
            "target_branch": target_branch,
            "overlapping_files": overlapping,
            "git_conflicts": git_notes,
            "merge_order": [merge_first["id"], merge_second["id"]],
            "clean_merge_guide": "\n".join(steps),
        })

    return {
        "job_id": target_id,
        "repository": target_repo,
        "branch": target_branch,
        "has_conflicts": bool(conflicts),
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
        "pr_comment_markdown": format_conflict_pr_comment(target_job, conflicts) if conflicts else "",
    }


def format_conflict_pr_comment(target_job, conflicts):
    """Build a human-ready PR advisory comment explaining branch conflicts & clean merge order."""
    if not conflicts:
        return ""
    lines = [
        f"## Saarang Branch Conflict & Clean-Merge Advisory — Run #{target_job.get('id')}",
        "",
        "Parallel runs on this repository touch overlapping files. Follow this merge order for a clean history:",
        "",
    ]
    for item in conflicts:
        files_md = ", ".join(f"`{f}`" for f in item["overlapping_files"]) or "detected via git merge-tree"
        pr_ref = f" ({item['other_pr']})" if item.get("other_pr") else ""
        lines.append(
            f"### Conflict with Run #{item['other_job_id']} (`{item['other_branch']}`{pr_ref} · state: `{item['other_state']}`)"
        )
        lines.append(f"- **Overlapping files**: {files_md}")
        lines.append("- **Recommended clean merge steps**:")
        lines.append("")
        lines.append(item["clean_merge_guide"])
        lines.append("")
    return "\n".join(lines).strip()
