import type { DashboardRun, JobRecord } from './types';

export function storySummary(task: string): string {
  const title = task.trimStart().split(/[\r\n\u2028\u2029]/, 1)[0]?.trim() || 'Untitled story';
  const characters = Array.from(title);
  return characters.length > 120 ? `${characters.slice(0, 119).join('')}…` : title;
}

export function jobSignoffStatus(job: JobRecord, run?: DashboardRun | null): string {
  if (job.state !== 'draft' && job.state !== 'complete') return job.state;
  return run?.status || 'pending';
}

export interface AdlcStageMeta {
  /** Backend stage key from saarang/dashboard.py STAGES */
  key: string;
  /** ADLC display name */
  label: string;
  /** Compact pill label for pipeline progress bars */
  shortLabel: string;
  /** Role key in agent_config */
  roleKey: 'planner' | 'developer' | 'reviewer' | 'tester';
  /** Gate category highlighting deterministic vs agentic verification */
  gateKind: 'Agent' | 'Human Gate' | 'Deterministic';
  /** One-line ADLC responsibility */
  summary: string;
}

export const ADLC_STAGES: readonly AdlcStageMeta[] = [
  {
    key: 'Planner',
    label: 'Architect',
    shortLabel: 'Arch',
    roleKey: 'planner',
    gateKind: 'Agent',
    summary: 'Repository analysis, bounded specification, and deterministic acceptance plan',
  },
  {
    key: 'Plan Review',
    label: 'Plan Gate',
    shortLabel: 'Gate',
    roleKey: 'planner',
    gateKind: 'Human Gate',
    summary: '4-eyes human/policy sign-off on scope and test criteria before code edits',
  },
  {
    key: 'Developer',
    label: 'Implementer',
    shortLabel: 'Impl',
    roleKey: 'developer',
    gateKind: 'Agent',
    summary: 'Scoped code changes, anchored edits, and unit tests in an isolated workspace',
  },
  {
    key: 'Code Review',
    label: 'Code Reviewer',
    shortLabel: 'Review',
    roleKey: 'reviewer',
    gateKind: 'Agent',
    summary: 'Independent static analysis, diff review, and line-level defect detection',
  },
  {
    key: 'Tester',
    label: 'QA Verifier',
    shortLabel: 'Verify',
    roleKey: 'tester',
    gateKind: 'Deterministic',
    summary: 'Sandboxed Docker test execution, independent acceptance fixtures, and security gates',
  },
  {
    key: 'Delivery',
    label: 'Release',
    shortLabel: 'Ship',
    roleKey: 'developer',
    gateKind: 'Deterministic',
    summary: 'Branch push, pull request publication, CI check verification, and audit attestation',
  },
] as const;

const STAGE_BY_KEY = new Map<string, AdlcStageMeta>(ADLC_STAGES.map((s) => [s.key, s]));

export function getStageMeta(backendKey: string): AdlcStageMeta {
  return (
    STAGE_BY_KEY.get(backendKey) ?? {
      key: backendKey,
      label: backendKey,
      shortLabel: backendKey.slice(0, 6),
      roleKey: 'planner',
      gateKind: 'Agent',
      summary: backendKey,
    }
  );
}

/** Strip noisy internal prefixes like "demo:" or "story:" for clean ADLC display. */
export function formatTicketId(ticket: string | undefined | null, jobId?: number): string {
  const raw = (ticket || '').trim();
  if (!raw) return jobId ? `RUN-${jobId}` : 'RUN';
  const cleaned = raw.replace(/^(demo|story|local):/i, '').trim();
  if (!cleaned || /^DEMO-\d+$/i.test(cleaned)) {
    const num = cleaned.match(/\d+/)?.[0] || (jobId ? String(jobId) : '1');
    return `ADLC-${num}`;
  }
  return cleaned;
}

/** Classify a checklist row as Deterministic check, Policy Gate, or Agent Spec. */
export function classifyCheckRow(
  rowId: string,
  title: string,
  isChild: boolean,
): 'Deterministic' | 'Policy Gate' | 'Agent Spec' {
  const lower = `${rowId} ${title}`.toLowerCase();
  if (isChild || /check|test|verify|security|lint|build|exit|ci|assert|case|sandbox/.test(lower)) {
    return 'Deterministic';
  }
  if (/approv|gate|review|sign-off|clarif|human/.test(lower)) {
    return 'Policy Gate';
  }
  return 'Agent Spec';
}

export const ADLC_STATE_LABELS: Record<string, string> = {
  queued: 'Queued',
  planning: 'Architecting',
  design: 'Plan Gate',
  blocked: 'Needs Clarification',
  approved: 'Ready to Build',
  building: 'Implementing',
  review: 'Release Gate',
  draft: 'Draft Recorded',
  complete: 'Verified',
  passed: 'Verified',
  running: 'Running',
  waiting: 'Awaiting Gate',
  failed: 'Failed',
  paused: 'Paused',
  interrupted: 'Interrupted',
  held: 'Manual Override',
  publish_pending: 'Release Queued',
  publishing: 'Publishing PR',
  release_waiting: 'Waiting for GitHub checks',
  publication_pending: 'Check Remote CI',
  published: 'PR Published',
  rejected: 'Rejected',
  stale: 'Superseded',
};

export function formatAdlcState(state: string): string {
  return ADLC_STATE_LABELS[state] ?? state;
}
