"""Declarative saarang.yaml policy, T0-T3 risk-tiered routing, model sizing & fallback chains."""
import json
import os
from pathlib import Path
import re

from . import dashboard

TIERS = ("T0", "T1", "T2", "T3")
MODEL_SIZES = ("small", "medium", "large", "expert")
AVAILABLE_SKILLS = ("ui_testing", "cve_security", "runtime_inspection", "api_contract", "db_migration")

TIER_PROFILES = {
    "T0": {
        "name": "Fast-Track",
        "description": "Low-risk docs, copy, formatting, or test-only edits; deterministic checks still mandatory.",
        "model_size": "small",
        "require_human_plan_gate": False,
        "require_four_eyes": False,
        "stages": {
            "Planner": "run",
            "Plan Review": "bypass",
            "Developer": "run",
            "Code Review": "bypass",
            "Tester": "run",
            "Delivery": "run",
        },
    },
    "T1": {
        "name": "Standard Feature",
        "description": "Bounded feature, bug fix, or API/UI story across all 6 ADLC stages.",
        "model_size": "medium",
        "require_human_plan_gate": True,
        "require_four_eyes": False,
        "stages": {stage: "run" for stage in dashboard.STAGES},
    },
    "T2": {
        "name": "High-Risk / Regulated",
        "description": "Auth, IAM, secrets, migrations, payments, or CVE fixes with mandatory 4-eyes & security gates.",
        "model_size": "expert",
        "require_human_plan_gate": True,
        "require_four_eyes": True,
        "stages": {stage: "run" for stage in dashboard.STAGES},
    },
    "T3": {
        "name": "Parallel Fan-Out",
        "description": "Cross-cutting multi-module story decomposed into up to 3 parallel tasks.",
        "model_size": "large",
        "require_human_plan_gate": True,
        "require_four_eyes": False,
        "stages": {stage: "run" for stage in dashboard.STAGES},
    },
}

DEFAULT_POLICY = {
    "version": "0.2",
    "max_parallel_runs": 3,
    "protected_paths": ["auth/", "migrations/", ".github/workflows/", "terraform/", "infra/"],
    "budgets": {"max_usd_per_run": 5.0, "max_usd_per_day": 50.0, "max_ci_heal_attempts": 2},
    "deterministic_gates": {
        "unit_tests": True,
        "independent_acceptance": True,
        "security_scan": True,
        "lint": True,
        "max_diff_lines": 1500,
    },
    "model_tiers": {
        "copilot": {
            "small": ["gemini-4-hydrogen", "gemini-4-neon"],
            "medium": ["gemini-4-neon", "claude-sonnet-5.5", "gpt-5.6-sol"],
            "large": ["gpt-5.6-sol", "claude-sonnet-5.5", "gemini-4-neon"],
            "expert": ["claude-opus-5.5", "gpt-5.6-sol", "gemini-4-neon"],
        },
        "codex": {
            "small": ["gpt-5.4", "gpt-6.1-terra"],
            "medium": ["gpt-6.1-terra", "gpt-5.4"],
            "large": ["gpt-6.1-terra", "o3"],
            "expert": ["o3", "gpt-6.1-terra"],
        },
        "claude": {
            "small": ["claude-haiku-4-5", "claude-sonnet-4-6"],
            "medium": ["claude-sonnet-4-6", "claude-opus-4-6"],
            "large": ["claude-sonnet-4-6", "claude-opus-4-6"],
            "expert": ["claude-opus-4-6", "claude-sonnet-4-6"],
        },
    },
}

_HIGH_RISK_RE = re.compile(
    r"\b(auth|jwt|oauth|oidc|rbac|iam|secret|token|crypto|cve|vulnerab|migration|schema|payment|billing|pci|security|sql)\b",
    re.IGNORECASE,
)
_LOW_RISK_RE = re.compile(
    r"\b(typo|readme|docstring|comment|changelog|docs|copy|formatting|rename label)\b",
    re.IGNORECASE,
)
_MULTI_MODULE_RE = re.compile(
    r"\b(across|multi-repo|end-to-end|full-stack|parallel|epic|refactor all|migrate all)\b",
    re.IGNORECASE,
)
_SKILL_PATTERNS = {
    "ui_testing": re.compile(r"\b(ui|frontend|react|css|button|dashboard|modal|playwright|browser|layout|page)\b", re.I),
    "cve_security": re.compile(r"\b(cve|vulnerab|security|secret|sast|dependency|audit|owasp|auth|jwt|rbac)\b", re.I),
    "runtime_inspection": re.compile(r"\b(docker|env|java_home|path|port|runtime|health|probe|metrics|ci)\b", re.I),
    "api_contract": re.compile(r"\b(api|endpoint|rest|graphql|openapi|webhook|sse|http|status code)\b", re.I),
    "db_migration": re.compile(r"\b(sql|postgres|sqlite|migration|schema|index|skip locked|table)\b", re.I),
}


def _parse_policy_text(raw):
    """Parse JSON or YAML policy text without requiring PyYAML in minimal installs."""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        # ponytail: minimal stdlib fallback when PyYAML is absent; covers flat key: value lines.
        parsed = {}
        for line in text.splitlines():
            stripped = line.split("#", 1)[0].strip()
            if ":" in stripped and not stripped.startswith("-"):
                k, v = stripped.split(":", 1)
                val = v.strip().strip("\"'")
                if val.lower() in ("true", "false"):
                    parsed[k.strip()] = val.lower() == "true"
                elif val.isdigit():
                    parsed[k.strip()] = int(val)
                elif val:
                    parsed[k.strip()] = val
        return parsed


def _deep_merge(base, override):
    merged = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def load_policy(root=None):
    """Load declarative saarang.yaml / saarang.json policy merged with safe defaults."""
    candidates = []
    env_file = os.getenv("SAARANG_POLICY_FILE", "").strip()
    if env_file:
        candidates.append(Path(env_file))
    base = Path(root) if root else Path.cwd()
    candidates.extend([base / "saarang.yaml", base / "saarang.yml", base / ".saarang.yaml", base / "saarang.json"])
    override = {}
    source = "defaults"
    for path in candidates:
        if path.is_file():
            override = _parse_policy_text(path.read_text(encoding="utf-8"))
            source = str(path)
            break
    policy = _deep_merge(DEFAULT_POLICY, override)
    policy["max_parallel_runs"] = max(1, min(3, int(policy.get("max_parallel_runs", 3))))
    policy["source"] = source
    return policy


def declare_skills(task, files=None):
    """Infer minimal deterministic skills[] required by a story."""
    haystack = f"{task or ''} {' '.join(files or [])}"
    declared = [skill for skill, pat in _SKILL_PATTERNS.items() if pat.search(haystack)]
    return declared


def classify_story(task, files=None, policy=None, explicit_tier=None):
    """Classify a story into T0-T3 risk tier, model size, skills[], and stage execution plan."""
    pol = policy or load_policy()
    files = list(files or [])
    protected = pol.get("protected_paths") or []
    touches_protected = any(
        any(f.startswith(prefix) or f"/{prefix}" in f for prefix in protected) for f in files
    )
    reasons = []
    if touches_protected or _HIGH_RISK_RE.search(task or ""):
        tier = "T2"
        if touches_protected:
            reasons.append("protected_path")
        if _HIGH_RISK_RE.search(task or ""):
            reasons.append("security_or_schema_keyword")
    elif explicit_tier in TIERS:
        tier = explicit_tier
        reasons.append(f"explicit:{explicit_tier}")
    elif len(files) >= 5 or _MULTI_MODULE_RE.search(task or ""):
        tier = "T3"
        reasons.append("multi_module_parallelizable")
    elif _LOW_RISK_RE.search(task or "") and len(files) <= 1:
        tier = "T0"
        reasons.append("low_risk_fast_track")
    else:
        tier = "T1"
        reasons.append("standard_bounded_story")

    profile = TIER_PROFILES[tier]
    skills = declare_skills(task, files)
    if tier == "T2" and "cve_security" not in skills:
        skills.append("cve_security")

    return {
        "tier": tier,
        "tier_name": profile["name"],
        "model_size": profile["model_size"],
        "require_human_plan_gate": profile["require_human_plan_gate"],
        "require_four_eyes": profile["require_four_eyes"],
        "stages": dict(profile["stages"]),
        "skills": skills,
        "reasons": reasons,
        "deterministic_gates": dict(pol.get("deterministic_gates") or DEFAULT_POLICY["deterministic_gates"]),
    }


def classify_job(job, policy=None):
    """Resolve the same risk profile for approvals, dashboard rows and exports."""
    plan = job.get("plan") or {}
    paths = [plan.get("file")]
    for key in ("files", "scope"):
        value = plan.get(key)
        if isinstance(value, str):
            paths.append(value)
        elif isinstance(value, (list, tuple)):
            paths.extend(value)
    files = list(dict.fromkeys(path for path in paths if isinstance(path, str) and path))
    tiers = (job.get("tier"), plan.get("tier"))
    explicit = "T2" if "T2" in tiers else next((tier for tier in tiers if tier in TIERS), None)
    result = classify_story(job.get("task"), files=files, policy=policy, explicit_tier=explicit)
    for skill in job.get("assigned_skills") or []:
        if skill in AVAILABLE_SKILLS and skill not in result["skills"]:
            result["skills"].append(skill)
    return result


def fallback_chain(provider, model_size="medium", primary_model=None, policy=None):
    """Return ordered deduplicated fallback model list for a provider and complexity tier."""
    pol = policy or DEFAULT_POLICY
    size = model_size if model_size in MODEL_SIZES else "medium"
    tiers = (pol.get("model_tiers") or DEFAULT_POLICY["model_tiers"]).get(provider) or {}
    models = list(tiers.get(size) or [])
    chain = []
    for candidate in ([primary_model] if primary_model else []) + models:
        if candidate and candidate not in chain:
            chain.append(candidate)
    return chain
