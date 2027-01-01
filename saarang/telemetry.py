"""Structured JSON logging and Prometheus metrics exposition for Saarang."""
from datetime import datetime, timezone
import json
import os
import sys
import threading

from .governance import redact_secrets


def log_event(level, event, **fields):
    """Emit a single-line structured JSON log record when JSON/access logging is enabled."""
    if os.getenv("SAARANG_LOG_FORMAT", "").lower() != "json" and os.getenv("SAARANG_ACCESS_LOG") != "1":
        return
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "event": event,
        **redact_secrets(fields),
    }
    sys.stderr.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")
    sys.stderr.flush()


class Metrics:
    """Zero-dependency thread-safe Prometheus metrics registry."""

    def __init__(self):
        self._lock = threading.Lock()
        self._http_requests = {}
        self._http_duration_ms = {}
        self._model_calls = {}
        self._model_tokens = {"input": 0, "output": 0}
        self._spend_usd = 0.0
        self._auth_failures = 0
        self._rate_limited = 0

    def observe_http(self, method, path, status, duration_ms):
        bucket = _normalize_path(path)
        key = (method, bucket, str(status))
        with self._lock:
            self._http_requests[key] = self._http_requests.get(key, 0) + 1
            self._http_duration_ms[bucket] = self._http_duration_ms.get(bucket, 0.0) + float(duration_ms)

    def observe_model(self, provider, model, input_tokens=0, output_tokens=0, cost_usd=0.0):
        key = (provider or "unknown", model or "unknown")
        with self._lock:
            self._model_calls[key] = self._model_calls.get(key, 0) + 1
            self._model_tokens["input"] += max(0, int(input_tokens or 0))
            self._model_tokens["output"] += max(0, int(output_tokens or 0))
            self._spend_usd += max(0.0, float(cost_usd or 0.0))

    def inc_auth_failure(self):
        with self._lock:
            self._auth_failures += 1

    def inc_rate_limited(self):
        with self._lock:
            self._rate_limited += 1

    def render_prometheus(self, dashboard_summary=None):
        lines = [
            "# HELP saarang_http_requests_total Total HTTP requests processed by Saarang.",
            "# TYPE saarang_http_requests_total counter",
        ]
        with self._lock:
            for (method, path, status), count in sorted(self._http_requests.items()):
                lines.append(f'saarang_http_requests_total{{method="{method}",path="{path}",status="{status}"}} {count}')
            lines.extend([
                "# HELP saarang_http_request_duration_ms_total Cumulative HTTP request latency in milliseconds.",
                "# TYPE saarang_http_request_duration_ms_total counter",
            ])
            for path, total_ms in sorted(self._http_duration_ms.items()):
                lines.append(f'saarang_http_request_duration_ms_total{{path="{path}"}} {total_ms:.2f}')
            lines.extend([
                "# HELP saarang_auth_failures_total Total rejected authentication or RBAC attempts.",
                "# TYPE saarang_auth_failures_total counter",
                f"saarang_auth_failures_total {self._auth_failures}",
                "# HELP saarang_rate_limited_total Total rate-limited HTTP requests.",
                "# TYPE saarang_rate_limited_total counter",
                f"saarang_rate_limited_total {self._rate_limited}",
                "# HELP saarang_model_calls_total Total model invocations by provider and model.",
                "# TYPE saarang_model_calls_total counter",
            ])
            for (provider, model), count in sorted(self._model_calls.items()):
                lines.append(f'saarang_model_calls_total{{provider="{provider}",model="{model}"}} {count}')
            lines.extend([
                "# HELP saarang_model_tokens_total Total tokens observed across model calls.",
                "# TYPE saarang_model_tokens_total counter",
                f'saarang_model_tokens_total{{type="input"}} {self._model_tokens["input"]}',
                f'saarang_model_tokens_total{{type="output"}} {self._model_tokens["output"]}',
                "# HELP saarang_spend_usd_total Estimated USD spend across model calls.",
                "# TYPE saarang_spend_usd_total counter",
                f"saarang_spend_usd_total {self._spend_usd:.6f}",
            ])
        if isinstance(dashboard_summary, dict):
            lines.extend([
                "# HELP saarang_runs_total Current runs grouped by status.",
                "# TYPE saarang_runs_total gauge",
            ])
            for status in ("total", "running", "waiting", "passed", "failed", "paused"):
                lines.append(f'saarang_runs_total{{status="{status}"}} {int(dashboard_summary.get(status, 0))}')
        return "\n".join(lines) + "\n"


def _normalize_path(path):
    base = path.split("?", 1)[0]
    if base in ("/", "/app.js", "/app.css", "/snapshot", "/runs/dashboard", "/agents/config",
                "/policy/providers", "/audit/export", "/metrics", "/livez", "/readyz", "/healthz",
                "/power", "/jobs", "/act", "/settings", "/planner/events", "/planner/graph", "/planner/control"):
        return base
    return "/other"


metrics = Metrics()
