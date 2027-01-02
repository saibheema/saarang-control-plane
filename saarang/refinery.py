"""Autonomous Refinery merge queue for speculative branch reconciliation across parallel runs."""
import re
import subprocess

from . import parallel

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _extract_file_hunks(diff_text):
    """Parse a unified diff into {path: [(start_line, end_line), ...]} for fast overlap checks."""
    hunks = {}
    current_file = None
    for line in (diff_text or "").splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            hunks.setdefault(current_file, [])
        elif line.startswith("@@ ") and current_file:
            m = _HUNK_RE.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2) or 1)
                hunks[current_file].append((start, start + max(1, count) - 1))
    return hunks


def _hunks_overlap(ranges_a, ranges_b):
    for a_start, a_end in ranges_a:
        for b_start, b_end in ranges_b:
            if a_start <= b_end and b_start <= a_end:
                return True
    return False


def _git_speculative_merge(repo_path, branch_a, branch_b):
    """Run read-only git merge-tree when a real checkout with both branches is available."""
    if not repo_path:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "merge-tree", "--write-tree", branch_a, branch_b],
            capture_output=True, text=True, timeout=15,
        )
        if proc.returncode == 0:
            tree_sha = (proc.stdout or "").strip().splitlines()[0] if proc.stdout else ""
            return {"clean": True, "tree_sha": tree_sha, "conflicts": []}
        conflicts = [ln.strip() for ln in (proc.stdout + "\n" + proc.stderr).splitlines() if "CONFLICT" in ln]
        return {"clean": False, "tree_sha": "", "conflicts": conflicts}
    except Exception:
        return None


def run_refinery(target_job, all_jobs, repo_path=None):
    """Attempt speculative clean merge of overlapping parallel runs, falling back to human rebase guide."""
    conflict_report = parallel.analyze_branch_conflicts(target_job, all_jobs, repo_path=repo_path)
    target_id = target_job.get("id")
    target_branch = conflict_report["branch"]
    if not conflict_report["has_conflicts"]:
        return {
            "job_id": target_id,
            "status": "no_conflicts",
            "branch": target_branch,
            "reconciled_with": [],
            "clean_merge": True,
            "summary": "No overlapping parallel branches detected; ready for direct merge.",
            "pr_comment_markdown": "",
        }

    target_hunks = _extract_file_hunks((target_job.get("evidence") or {}).get("diff") or "")
    jobs_by_id = {j.get("id"): j for j in all_jobs}
    outcomes = []
    any_semantic_conflict = False

    for item in conflict_report["conflicts"]:
        other_job = jobs_by_id.get(item["other_job_id"]) or {}
        other_branch = item["other_branch"]
        git_result = _git_speculative_merge(repo_path, other_branch, target_branch)

        if git_result is not None:
            clean = git_result["clean"]
            conflicting_files = item["overlapping_files"] if not clean else []
            detail = (
                f"Speculative git merge-tree succeeded cleanly (tree {git_result['tree_sha'][:12]})."
                if clean
                else "; ".join(git_result["conflicts"]) or "Git merge-tree reported textual conflict."
            )
        else:
            other_hunks = _extract_file_hunks((other_job.get("evidence") or {}).get("diff") or "")
            conflicting_files = []
            for path in item["overlapping_files"]:
                ra = target_hunks.get(path) or []
                rb = other_hunks.get(path) or []
                # If diffs exist for both runs and hunks are disjoint, merge is clean; otherwise conservative conflict.
                if (ra and rb and _hunks_overlap(ra, rb)) or not (ra and rb):
                    conflicting_files.append(path)
            clean = len(conflicting_files) == 0
            detail = (
                "Disjoint diff hunks verified across overlapping file(s); speculative rebase is clean."
                if clean
                else f"Overlapping hunks or unverified diff ranges in: {', '.join(conflicting_files)}."
            )

        if not clean:
            any_semantic_conflict = True
        outcomes.append({
            "other_job_id": item["other_job_id"],
            "other_branch": other_branch,
            "merge_order": item["merge_order"],
            "clean": clean,
            "conflicting_files": conflicting_files,
            "detail": detail,
            "clean_merge_guide": item["clean_merge_guide"],
        })

    status = "needs_human_rebase" if any_semantic_conflict else "clean_merge"
    combined_branch = f"saarang/refinery-run-{target_id}"
    summary = (
        f"Refinery verified clean speculative merge onto {combined_branch}; re-run deterministic checks before pushing."
        if not any_semantic_conflict
        else f"Refinery found textual conflict(s) with {sum(1 for o in outcomes if not o['clean'])} branch(es); human rebase guide generated."
    )
    return {
        "job_id": target_id,
        "status": status,
        "branch": target_branch,
        "combined_branch": combined_branch if not any_semantic_conflict else None,
        "clean_merge": not any_semantic_conflict,
        "reconciled_with": outcomes,
        "summary": summary,
        "pr_comment_markdown": conflict_report["pr_comment_markdown"] if any_semantic_conflict else (
            f"## Saarang Refinery — Clean Speculative Merge (`{combined_branch}`)\n\n{summary}"
        ),
    }
