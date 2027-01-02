"""Multi-repo workspaces (flexible Org -> [Division] -> [Project] -> Repo), GitHub Issues intake & PR sign-off."""
import json
import re
import subprocess

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

ADLC_DISPLAY = {
    "Planner": "Architect",
    "Plan Review": "Plan Gate",
    "Developer": "Implementer",
    "Code Review": "Code Reviewer",
    "Tester": "QA Verifier",
    "Delivery": "Release",
}


def validate_workspace(payload):
    """Validate a workspace with flexible 2..4 level hierarchy (division & project optional)."""
    if not isinstance(payload, dict):
        raise ValueError("Workspace must be a JSON object")
    repo = str(payload.get("repository") or "").strip()
    if not REPO_RE.fullmatch(repo):
        raise ValueError("Repository must use owner/repo format")
    org = str(payload.get("org") or repo.split("/", 1)[0]).strip()
    division = str(payload.get("division") or "").strip() or None
    project = str(payload.get("project") or "").strip() or None
    for label, val in (("org", org), ("division", division), ("project", project)):
        if val is not None and not SLUG_RE.fullmatch(val):
            raise ValueError(f"Invalid {label} identifier")
    lineage = [part for part in (org, division, project, repo) if part]
    ws_id = str(payload.get("id") or repo).strip()
    return {
        "id": ws_id,
        "org": org,
        "division": division,
        "project": project,
        "repository": repo,
        "lineage": lineage,
        "default_branch": str(payload.get("default_branch") or "main").strip() or "main",
        "stack": str(payload.get("stack") or "auto").strip() or "auto",
        "test_command": str(payload.get("test_command") or "").strip(),
        "policy_path": str(payload.get("policy_path") or "saarang.yaml").strip(),
    }


def _validated_index_workspace(index):
    """Return a workspace with successful Graphify metadata, or None for an invalid record."""
    if not isinstance(index, dict):
        return None
    repo = index.get("repository")
    branch = index.get("default_branch")
    commit = index.get("commit")
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        return None
    owner, name = repo.split("/", 1)
    if not SLUG_RE.fullmatch(owner) or not owner[0].isalnum() or name in (".", ".."):
        return None
    if not isinstance(branch, str) or not branch.strip():
        return None
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    if any(type(index.get(field)) is not int for field in ("indexed_at", "nodes", "edges")):
        return None
    if index["nodes"] <= 0 or index["edges"] < 0:
        return None
    try:
        workspace = validate_workspace({"repository": repo, "default_branch": branch})
    except ValueError:
        return None
    workspace["graphify"] = {
        field: index[field] for field in ("commit", "indexed_at", "nodes", "edges")
    }
    return workspace


def merge_indexed_workspaces(workspaces, indexes):
    """Preserve manual workspace settings and add the newest valid index per repository."""
    latest = {}
    for index in indexes:
        candidate = _validated_index_workspace(index)
        if candidate is None:
            continue
        key = candidate["repository"].casefold()
        previous = latest.get(key)
        if previous is None or candidate["graphify"]["indexed_at"] > previous["graphify"]["indexed_at"]:
            latest[key] = candidate

    merged = []
    seen = set()
    for workspace in workspaces:
        key = workspace["repository"].casefold()
        if key in seen:
            continue
        seen.add(key)
        entry = workspace.copy()
        if key in latest:
            entry["graphify"] = latest[key]["graphify"]
        merged.append(entry)
    for key in sorted(latest.keys() - seen):
        merged.append(latest[key])
    return merged


def index_due(index, head, now):
    """Return whether an index is missing, invalid, out of date or due for daily refresh."""
    if _validated_index_workspace(index) is None:
        return True
    age = now - index["indexed_at"]
    return index["commit"] != head or age < 0 or age >= 86400


def detect_repo_stack(repo_path):
    """Infer tech stack and default deterministic test command from a local repository checkout."""
    from pathlib import Path

    root = Path(repo_path)
    if (root / "pyproject.toml").exists() or (root / "requirements.txt").exists():
        return {"stack": "python", "test_command": "python3 -m unittest discover -s tests"}
    if (root / "package.json").exists():
        return {"stack": "node", "test_command": "npm test"}
    if (root / "go.mod").exists():
        return {"stack": "go", "test_command": "go test ./..."}
    if (root / "Cargo.toml").exists():
        return {"stack": "rust", "test_command": "cargo test"}
    if (root / "pom.xml").exists() or (root / "build.gradle").exists():
        return {"stack": "java", "test_command": "./gradlew test"}
    return {"stack": "generic", "test_command": ""}


def fetch_github_issues(repository, state="open", label=None, limit=20):
    """Read GitHub issues via gh CLI without storing credentials."""
    if not REPO_RE.fullmatch(repository or ""):
        raise ValueError("Repository must use owner/repo format")
    cmd = [
        "gh", "issue", "list",
        "--repo", repository,
        "--state", state if state in ("open", "closed", "all") else "open",
        "--limit", str(max(1, min(50, int(limit)))),
        "--json", "number,title,body,url,labels,updatedAt,state",
    ]
    if label:
        cmd.extend(["--label", str(label)])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "gh issue list failed").strip())
    items = json.loads(proc.stdout or "[]")
    return [
        {
            "number": item["number"],
            "ticket": f"GH-{item['number']}",
            "title": item.get("title", ""),
            "body": item.get("body", ""),
            "url": item.get("url", ""),
            "state": item.get("state", "OPEN"),
            "labels": [lbl.get("name", "") for lbl in (item.get("labels") or [])],
            "updated_at": item.get("updatedAt"),
            "repository": repository,
        }
        for item in items
    ]


def format_pr_signoff_markdown(job, run_projection, conflict_report=None):
    """Format the 6-Agent ADLC Sign-Off Matrix + conflict advisory as a GitHub PR comment."""
    from . import adlc_policy

    matrix = (run_projection or {}).get("checklist_matrix") or {}
    agents = matrix.get("agents") or list(ADLC_DISPLAY.keys())
    summary = (run_projection or {}).get("check_summary") or {}
    tier = (run_projection or {}).get("tier") or adlc_policy.classify_job(job)["tier"]
    header = "| Check | " + " | ".join(ADLC_DISPLAY.get(a, a) for a in agents) + " |"
    sep = "| --- | " + " | ".join("---" for _ in agents) + " |"
    lines = [
        f"## Saarang ADLC Sign-Off — Run #{job.get('id')} (`{job.get('ticket') or 'RUN'}` · Tier `{tier}`)",
        "",
        f"**Deterministic checks**: `{summary.get('passed', 0)}/{summary.get('total', 0)}` passed"
        f" · {summary.get('failed', 0)} failed · {summary.get('pending', 0)} pending",
        "",
        header,
        sep,
    ]
    for row in matrix.get("rows") or []:
        cells = " | ".join(
            f"`{(row.get('cells') or {}).get(a, {}).get('status', 'pending')}`" for a in agents
        )
        lines.append(f"| **{row.get('id')}** {row.get('label')} | {cells} |")
        for child in row.get("children") or []:
            c_cells = " | ".join(
                f"`{(child.get('cells') or {}).get(a, {}).get('status', 'pending')}`" for a in agents
            )
            lines.append(f"| ↳ {child.get('id')} {child.get('label')} | {c_cells} |")
    if conflict_report and conflict_report.get("has_conflicts"):
        lines.extend(["", "---", "", conflict_report["pr_comment_markdown"]])
    return "\n".join(lines)
