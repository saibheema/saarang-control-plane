"""Enterprise governance: provider allowlists, spend budgets, secret redaction, hash-chained audit & rate limiting."""
import csv
from fnmatch import fnmatch
import hashlib
import io
import json
import os
import re
import threading
import time

DEFAULT_POLICY = {
    "allowed_providers": ["copilot", "codex", "claude"],
    "allowed_models": [],
    "require_four_eyes": False,
    "max_spend_usd": 0.0,
    "retention_days": 90,
}

# Approximate USD per 1M tokens (input, output) for FinOps cost governance.
MODEL_PRICING_PER_M = {
    "gemini-4-neon": (2.50, 10.00),
    "gemini-4-hydrogen": (0.75, 3.00),
    "gpt-6.1-terra": (5.00, 15.00),
    "gpt-5.6-sol": (3.00, 12.00),
    "gpt-5.4": (2.50, 10.00),
    "o3": (10.00, 40.00),
    "claude-opus-5.5": (15.00, 75.00),
    "claude-sonnet-5.5": (3.00, 15.00),
    "claude-opus-4-6": (15.00, 75.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-4-5": (0.80, 4.00),
}

_SECRET_PATTERNS = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
)

_MODEL_GLOB_RE = re.compile(r"^[A-Za-z0-9_.:/*?-]{1,100}$")
_RUNTIME_POLICY = dict(DEFAULT_POLICY)


class SpendLimitExceeded(RuntimeError):
    pass


def validate_policy(raw):
    from .providers import PROVIDERS

    if not isinstance(raw, dict):
        raise ValueError("Policy must be a JSON object")
    unknown = set(raw) - set(DEFAULT_POLICY)
    if unknown:
        raise ValueError("Unknown policy field: " + ", ".join(sorted(unknown)))
    merged = {**DEFAULT_POLICY, **raw}

    allowed_providers = merged["allowed_providers"]
    if (not isinstance(allowed_providers, list) or not allowed_providers
            or any(not isinstance(p, str) or p not in PROVIDERS for p in allowed_providers)):
        raise ValueError("allowed_providers must be a non-empty list of copilot, codex or claude")
    allowed_providers = list(dict.fromkeys(allowed_providers))

    allowed_models = merged["allowed_models"]
    if (not isinstance(allowed_models, list)
            or any(not isinstance(m, str) or not _MODEL_GLOB_RE.fullmatch(m) for m in allowed_models)):
        raise ValueError("allowed_models must be a list of valid model names or glob patterns")
    allowed_models = list(dict.fromkeys(allowed_models))

    require_four_eyes = merged["require_four_eyes"]
    if type(require_four_eyes) is not bool:
        raise ValueError("require_four_eyes must be a boolean")

    max_spend = merged["max_spend_usd"]
    if type(max_spend) not in (int, float) or max_spend < 0 or max_spend > 100000:
        raise ValueError("max_spend_usd must be a number between 0 and 100000")

    retention_days = merged["retention_days"]
    if type(retention_days) is not int or not 1 <= retention_days <= 3650:
        raise ValueError("retention_days must be an integer between 1 and 3650")

    return {
        "allowed_providers": allowed_providers,
        "allowed_models": allowed_models,
        "require_four_eyes": require_four_eyes,
        "max_spend_usd": round(float(max_spend), 4),
        "retention_days": retention_days,
    }


def env_policy_overrides():
    overrides = {}
    raw_providers = os.getenv("SAARANG_ALLOWED_PROVIDERS", "").strip()
    if raw_providers:
        overrides["allowed_providers"] = [p.strip().lower() for p in raw_providers.split(",") if p.strip()]
    raw_models = os.getenv("SAARANG_ALLOWED_MODELS", "").strip()
    if raw_models:
        overrides["allowed_models"] = [m.strip() for m in raw_models.split(",") if m.strip()]
    if os.getenv("SAARANG_REQUIRE_FOUR_EYES") in ("1", "true", "TRUE"):
        overrides["require_four_eyes"] = True
    raw_spend = os.getenv("SAARANG_MAX_SPEND_USD", "").strip()
    if raw_spend:
        overrides["max_spend_usd"] = float(raw_spend)
    raw_retention = os.getenv("SAARANG_RETENTION_DAYS", "").strip()
    if raw_retention:
        overrides["retention_days"] = int(raw_retention)
    return overrides


def set_runtime_policy(policy):
    global _RUNTIME_POLICY
    _RUNTIME_POLICY = validate_policy(policy) if policy else dict(DEFAULT_POLICY)
    return dict(_RUNTIME_POLICY)


def effective_policy(saved=None):
    base = dict(_RUNTIME_POLICY)
    if saved:
        base.update(saved)
    base.update(env_policy_overrides())
    return validate_policy(base)


def check_agent_policy(config, policy):
    allowed_providers = set(policy["allowed_providers"])
    allowed_models = policy["allowed_models"]
    for role, entry in config.items():
        provider = entry["provider"]
        model = entry["model"]
        if provider not in allowed_providers:
            raise ValueError(f"Policy forbids provider '{provider}' for {role}")
        if allowed_models and not any(fnmatch(model, pattern) for pattern in allowed_models):
            raise ValueError(f"Policy forbids model '{model}' for {role}")


def estimate_cost_usd(model, input_tokens, output_tokens):
    in_tok = max(0, int(input_tokens or 0))
    out_tok = max(0, int(output_tokens or 0))
    in_rate, out_rate = MODEL_PRICING_PER_M.get(model or "", (2.00, 8.00))
    return round((in_tok * in_rate + out_tok * out_rate) / 1_000_000.0, 6)


def check_spend_budget(spent_usd, policy):
    cap = float(policy.get("max_spend_usd") or 0.0)
    if cap > 0 and spent_usd >= cap:
        raise SpendLimitExceeded(f"Job spend ${spent_usd:.4f} reached policy cap ${cap:.2f}")


def redact_secrets(value):
    if isinstance(value, str):
        out = value
        for pattern in _SECRET_PATTERNS:
            out = pattern.sub("[REDACTED]", out)
        return out
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    if isinstance(value, dict):
        return {k: redact_secrets(v) for k, v in value.items()}
    return value


def chain_audit_entries(rows):
    """Create a tamper-evident SHA-256 hash chain over ordered audit events."""
    prev = "0" * 64
    chained = []
    for seq, row in enumerate(rows, start=1):
        safe_detail = redact_secrets(row.get("detail") or {})
        record = {
            "seq": seq,
            "event_id": row.get("id"),
            "job_id": row.get("job"),
            "created": row.get("created"),
            "kind": row.get("kind"),
            "stage": row.get("stage"),
            "status": row.get("status"),
            "actor": row.get("actor") or (safe_detail.get("actor") if isinstance(safe_detail, dict) else None) or "system",
            "detail": safe_detail,
            "prev_hash": prev,
        }
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        entry_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        record["entry_hash"] = entry_hash
        prev = entry_hash
        chained.append(record)
    return chained


def verify_audit_chain(entries):
    prev = "0" * 64
    for entry in entries:
        if entry.get("prev_hash") != prev:
            return False
        body = {k: v for k, v in entry.items() if k != "entry_hash"}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if entry.get("entry_hash") != expected:
            return False
        prev = expected
    return True


def format_audit_csv(entries):
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=["seq", "event_id", "job_id", "created", "kind", "stage", "status", "actor", "prev_hash", "entry_hash", "detail"],
    )
    writer.writeheader()
    for entry in entries:
        row = {**entry, "detail": json.dumps(entry["detail"], sort_keys=True, separators=(",", ":"))}
        writer.writerow(row)
    return buf.getvalue()


class RateLimiter:
    """Thread-safe sliding-window per-client rate limiter."""

    def __init__(self, limit=120, window_seconds=60.0):
        self.limit = int(limit)
        self.window = float(window_seconds)
        self._lock = threading.Lock()
        self._hits = {}

    def allow(self, key, now=None):
        if self.limit <= 0:
            return True, self.limit, 0.0
        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - self.window
        with self._lock:
            bucket = [t for t in self._hits.get(key, ()) if t > cutoff]
            if len(bucket) >= self.limit:
                retry_after = max(0.0, bucket[0] + self.window - ts)
                self._hits[key] = bucket
                return False, 0, round(retry_after, 2)
            bucket.append(ts)
            self._hits[key] = bucket
            return True, self.limit - len(bucket), 0.0
