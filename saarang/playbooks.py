"""Closed-loop institutional playbook learning from human reviews, steering, and PR comments."""
from datetime import datetime, timezone
import hashlib
import re

VALID_SCOPES = ("org", "division", "project", "repo")


def _clean_rule_text(raw):
    text = re.sub(r"\s+", " ", str(raw or "").strip())
    if not text:
        raise ValueError("Playbook rule text is required")
    return text[:400]


def rule_fingerprint(rule_text, repository="", scope="repo"):
    normalized = re.sub(r"[^a-z0-9 ]+", "", rule_text.lower()).strip()
    raw = f"{scope}|{(repository or '').lower()}|{normalized}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def distill_rule(source_kind, text, *, repository="", scope="repo", file_hint="", actor="operator"):
    """Distill human review feedback or steering guidance into a compact, reusable Playbook rule."""
    if scope not in VALID_SCOPES:
        scope = "repo"
    cleaned = _clean_rule_text(text)
    prefix = f"[{file_hint}] " if file_hint else ""
    rule = f"{prefix}{cleaned}" if not cleaned.startswith(prefix) else cleaned
    rid = rule_fingerprint(rule, repository=repository, scope=scope)
    return {
        "id": rid,
        "rule": rule,
        "scope": scope,
        "repository": (repository or "").strip(),
        "file_hint": (file_hint or "").strip(),
        "source_kind": source_kind,
        "actor": actor,
        "enabled": True,
        "hits": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def upsert_playbook_rule(existing, new_rule):
    """Deduplicate by rule fingerprint; increment hits if the same lesson recurs."""
    items = [dict(r) for r in (existing or [])]
    for item in items:
        if item.get("id") == new_rule["id"]:
            item["hits"] = int(item.get("hits") or 1) + 1
            item["updated_at"] = datetime.now(timezone.utc).isoformat()
            return items, item
    items.insert(0, new_rule)
    return items[:200], new_rule


def select_relevant_rules(rules, *, repository="", files=None, limit=10):
    """Return enabled playbook rules matching the story's repo lineage or target files."""
    repo = (repository or "").strip().lower()
    org = repo.split("/", 1)[0] if "/" in repo else repo
    file_set = {f.strip().lower() for f in (files or []) if isinstance(f, str) and f.strip()}
    matched = []
    for item in rules or []:
        if not item.get("enabled", True):
            continue
        r_repo = (item.get("repository") or "").strip().lower()
        r_scope = item.get("scope", "repo")
        r_file = (item.get("file_hint") or "").strip().lower()
        if r_scope == "org" and (not r_repo or r_repo == org or r_repo.startswith(org + "/")):
            matched.append(item)
        elif not r_repo or r_repo == repo:
            if not r_file or not file_set or any(r_file in f for f in file_set):
                matched.append(item)
    return matched[:limit]
