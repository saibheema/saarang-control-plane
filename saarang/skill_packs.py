"""Pluggable deterministic skill packs (CVE security audit, runtime inspection, UI check)."""
import json
from pathlib import Path
import re
import shutil

_SECRET_PATTERNS = (
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|github_pat)_[A-Za-z0-9_]{20,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)


def run_runtime_inspection():
    """Deterministically inspect local runtime tools and binaries."""
    binaries = ("python3", "git", "docker", "node", "gh", "copilot", "codex", "claude")
    found = {name: bool(shutil.which(name)) for name in binaries}
    passed = found["python3"] and found["git"]
    return {
        "skill": "runtime_inspection",
        "kind": "deterministic",
        "passed": passed,
        "summary": f"Available tools: {', '.join(k for k, v in found.items() if v) or 'none'}",
        "details": found,
    }


def run_cve_security_scan(root=None, diff_text=""):
    """Deterministic lightweight secret & dependency hygiene check (no network required)."""
    findings = []
    for label, pat in _SECRET_PATTERNS:
        if pat.search(diff_text or ""):
            findings.append({"severity": "high", "kind": "secret", "rule": label, "location": "candidate_diff"})
    if root:
        base = Path(root)
        req = base / "requirements.txt"
        if req.is_file():
            for lineno, line in enumerate(req.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and "==" not in stripped and not stripped.startswith("-"):
                    findings.append({
                        "severity": "medium",
                        "kind": "unpinned_dependency",
                        "rule": "pin_requirements",
                        "location": f"requirements.txt:{lineno}",
                    })
        pkg = base / "package.json"
        if pkg.is_file():
            try:
                data = json.loads(pkg.read_text(encoding="utf-8"))
                for dep, ver in (data.get("dependencies") or {}).items():
                    if str(ver).strip() in ("*", "latest"):
                        findings.append({
                            "severity": "high",
                            "kind": "wildcard_dependency",
                            "rule": "no_wildcard_versions",
                            "location": f"package.json:{dep}",
                        })
            except ValueError:
                pass
    high_count = sum(1 for f in findings if f["severity"] == "high")
    return {
        "skill": "cve_security",
        "kind": "deterministic",
        "passed": high_count == 0,
        "summary": "No high-severity secrets or dependency risks detected" if high_count == 0 else f"{high_count} high-severity security finding(s)",
        "findings": findings,
    }


def run_ui_testing_check(root=None):
    """Verify Playwright smoke harness presence and Node availability for UI stories."""
    has_node = bool(shutil.which("node"))
    smoke_exists = bool(root and (Path(root) / "tests" / "browser_smoke.cjs").is_file())
    return {
        "skill": "ui_testing",
        "kind": "deterministic",
        "passed": has_node,
        "summary": (
            "Node + browser smoke harness ready"
            if (has_node and smoke_exists)
            else ("Node ready for Playwright UI checks" if has_node else "Node.js not found on PATH")
        ),
        "details": {"node": has_node, "browser_smoke_present": smoke_exists},
    }


def run_declared_skills(skills, *, root=None, diff_text=""):
    """Execute deterministic skill checks declared by Architect."""
    results = []
    for name in skills or []:
        if name == "runtime_inspection":
            results.append(run_runtime_inspection())
        elif name == "cve_security":
            results.append(run_cve_security_scan(root=root, diff_text=diff_text))
        elif name == "ui_testing":
            results.append(run_ui_testing_check(root=root))
    return results
