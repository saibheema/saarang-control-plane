"""Structured JSON logging and Prometheus metrics exposition for Saarang."""
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import secrets
import sys
import threading
import time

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


class SpanTracer:
    """Zero-dependency OpenTelemetry-compatible span recorder with optional OTel SDK bridge."""

    def __init__(self, max_spans=200):
        self._lock = threading.Lock()
        self._spans = deque(maxlen=max_spans)
        self._otel_tracer = None
        try:
            from opentelemetry import trace as otel_trace  # type: ignore

            self._otel_tracer = otel_trace.get_tracer("saarang.control_plane")
        except Exception:
            self._otel_tracer = None

    @contextmanager
    def start_span(self, name, **attributes):
        trace_id = secrets.token_hex(16)
        span_id = secrets.token_hex(8)
        start_ns = time.time_ns()
        status = "OK"
        error_msg = None
        otel_cm = self._otel_tracer.start_as_current_span(name) if self._otel_tracer else None
        otel_span = otel_cm.__enter__() if otel_cm else None
        if otel_span is not None:
            for k, v in attributes.items():
                if v is not None:
                    otel_span.set_attribute(f"saarang.{k}", str(v))
        try:
            yield {"trace_id": trace_id, "span_id": span_id, "name": name}
        except Exception as exc:
            status = "ERROR"
            error_msg = str(exc)
            raise
        finally:
            end_ns = time.time_ns()
            if otel_cm is not None:
                otel_cm.__exit__(None, None, None)
            span_record = {
                "trace_id": trace_id,
                "span_id": span_id,
                "name": name,
                "start_time_unix_nano": start_ns,
                "end_time_unix_nano": end_ns,
                "duration_ms": round((end_ns - start_ns) / 1_000_000.0, 2),
                "status": status,
                "error": error_msg,
                "attributes": redact_secrets(attributes),
            }
            with self._lock:
                self._spans.appendleft(span_record)

    def recent_spans(self, limit=50):
        with self._lock:
            return list(self._spans)[: max(1, min(200, int(limit)))]


tracer = SpanTracer()


def compute_analytics(jobs, events):
    """Compute ADLC stage latency waterfall, first-pass rate, and cost-per-verified-run."""
    from . import dashboard

    total = len(jobs)
    verified = [run for run in dashboard.project(jobs, events)["runs"] if run["status"] == "passed"]
    first_pass = [j for j in verified if int(j.get("attempt") or 1) <= 1]
    by_job = {}
    for ev in events:
        by_job.setdefault(ev.get("job"), []).append(ev)

    stage_durations = {}
    for job_events in by_job.values():
        ordered = sorted(job_events, key=lambda e: (e.get("created") or 0, e.get("id") or 0))
        for idx in range(len(ordered) - 1):
            cur, nxt = ordered[idx], ordered[idx + 1]
            dt = max(0.0, float((nxt.get("created") or 0) - (cur.get("created") or 0))) * 1000.0
            stage = cur.get("stage") or "unknown"
            bucket = stage_durations.setdefault(stage, [])
            bucket.append(dt)

    waterfall = [
        {
            "stage": stage,
            "samples": len(vals),
            "avg_ms": round(sum(vals) / len(vals), 1),
            "max_ms": round(max(vals), 1),
        }
        for stage, vals in sorted(stage_durations.items())
    ]

    total_cost = 0.0
    total_input = 0
    total_output = 0
    for j in jobs:
        ev = j.get("evidence") or {}
        usage = ev.get("usage") or {}
        total_input += int(usage.get("input_tokens") or 0)
        total_output += int(usage.get("output_tokens") or 0)
        if isinstance(ev.get("cost"), (int, float)):
            total_cost += float(ev["cost"])

    return {
        "total_runs": total,
        "verified_runs": len(verified),
        "first_pass_rate": round((len(first_pass) / len(verified)) * 100.0, 1) if verified else 0.0,
        "total_input_tokens": total_input,
        "total_output_tokens": total_output,
        "total_cost_usd": round(total_cost, 4),
        "cost_per_verified_run_usd": round(total_cost / len(verified), 4) if verified else 0.0,
        "stage_waterfall": waterfall,
        "recent_spans": tracer.recent_spans(limit=25),
    }

