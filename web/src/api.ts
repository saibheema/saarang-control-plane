import type { DashboardPayload, JobRecord, SnapshotData } from './types';

export function getToken(): string {
  if (location.hash.length > 1) {
    const token = decodeURIComponent(location.hash.slice(1));
    sessionStorage.setItem('session', token);
    history.replaceState(null, '', location.pathname + location.search);
    return token;
  }
  return sessionStorage.getItem('session') || '';
}

export function setToken(token: string): void {
  if (token) {
    sessionStorage.setItem('session', token);
  } else {
    sessionStorage.removeItem('session');
  }
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function apiRequest<T = unknown>(
  path: string,
  options: { method?: string; body?: unknown; headers?: Record<string, string> } = {},
): Promise<T> {
  const token = getToken();
  const headers: Record<string, string> = { ...(options.headers || {}) };
  if (token) headers.Authorization = `Bearer ${token}`;
  let body: string | undefined;
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(options.body);
  }
  const res = await fetch(path, {
    method: options.method || (body ? 'POST' : 'GET'),
    headers,
    body,
  });
  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = text;
  }
  if (!res.ok) {
    const msg =
      typeof parsed === 'object' && parsed !== null && 'error' in parsed
        ? String((parsed as { error: unknown }).error)
        : `Request failed (${res.status})`;
    throw new ApiError(res.status, msg);
  }
  return parsed as T;
}

export async function fetchSnapshot(cursor?: string): Promise<SnapshotData> {
  const headers: Record<string, string> = {};
  if (cursor) headers['X-Saarang-Cursor'] = cursor;
  return apiRequest<SnapshotData>('/snapshot', { headers });
}

export async function fetchDashboard(params: {
  status?: string;
  provider?: string;
  q?: string;
  limit?: number;
} = {}): Promise<DashboardPayload> {
  const qs = new URLSearchParams();
  if (params.status && params.status !== 'all') qs.set('status', params.status);
  if (params.provider && params.provider !== 'all') qs.set('provider', params.provider);
  if (params.q) qs.set('q', params.q);
  qs.set('limit', String(params.limit ?? 100));
  return apiRequest<DashboardPayload>(`/runs/dashboard?${qs.toString()}`);
}

export function isInboxJob(job: JobRecord): boolean {
  return ['design', 'review', 'blocked', 'held', 'publish_pending', 'publication_pending'].includes(
    job.state,
  );
}

export function formatTimestamp(value: number | string | null | undefined): string {
  if (value == null || value === '') return '—';
  const d =
    typeof value === 'number'
      ? new Date(value < 1e12 ? value * 1000 : value)
      : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  return d.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}

export function downloadTextFile(filename: string, content: string, mime = 'application/json'): void {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function buildJobExport(snapshot: SnapshotData, job: JobRecord): Record<string, unknown> {
  const jobEvents = snapshot.events
    .filter((e) => e.job === job.id && e.revision === job.revision)
    .slice()
    .sort((a, b) => a.id - b.id);
  const runId = jobEvents[0]?.run_id || `job-${job.id}-r${job.revision}`;
  const events = jobEvents.map((e) => ({
    id: e.id,
    stage: e.stage,
    status: e.status,
    created: e.created,
    attempt: e.attempt,
  }));
  const approvals = jobEvents
    .filter((e) => e.stage === 'approval' && e.detail && typeof e.detail.action === 'string')
    .map((e) => ({
      id: e.id,
      kind: e.kind,
      action: e.detail?.action,
    }));
  const result: Record<string, unknown> = {
    job_id: job.id,
    revision: job.revision,
    run_id: runId,
    outcome: job.state,
    requirements: { job_id: job.id, revision: job.revision },
    events,
    approvals,
  };
  if (job.plan) {
    result.planned_checks = (job.plan.expected_checks || job.plan.checks || []).map((_, idx) => idx);
  }
  if (job.evidence && job.state !== 'held') {
    const ev: Record<string, unknown> = {};
    if (job.evidence.candidate) ev.candidate = job.evidence.candidate;
    if (job.evidence.before) {
      const checks = job.evidence.before.checks;
      ev.before = {
        exit: job.evidence.before.exit,
        checks: Array.isArray(checks)
          ? checks
          : checks
            ? Object.values(checks)
            : [],
      };
    }
    if (job.evidence.after) {
      const checks = job.evidence.after.checks;
      ev.after = {
        exit: job.evidence.after.exit,
        checks: Array.isArray(checks)
          ? checks
          : checks
            ? Object.values(checks)
            : [],
      };
    }
    result.evidence = ev;
  }
  return result;
}
