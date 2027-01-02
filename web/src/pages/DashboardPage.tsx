import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { EmptyState } from '@astryxdesign/core/EmptyState';
import { Heading } from '@astryxdesign/core/Heading';
import { SegmentedControl, SegmentedControlItem } from '@astryxdesign/core/SegmentedControl';
import { Text } from '@astryxdesign/core/Text';
import { Tooltip } from '@astryxdesign/core/Tooltip';
import { ADLC_STAGES, formatAdlcState, formatTicketId, getStageMeta } from '../adlc';
import { apiRequest, downloadTextFile, fetchDashboard, formatTimestamp } from '../api';
import { StageDot, StatusBadge } from '../components/StatusBadge';
import type { DashboardPayload, DashboardRun, JobRecord, SnapshotData } from '../types';

function storySummary(task: string): string {
  const title = task.trimStart().split(/[\r\n\u2028\u2029]/, 1)[0]?.trim() || 'Untitled story';
  const characters = Array.from(title);
  return characters.length > 120 ? `${characters.slice(0, 119).join('')}…` : title;
}

function runLabel(run: DashboardRun): string {
  return run.job_id != null ? `Run #${run.job_id}` : run.run_id.slice(0, 8);
}

const publishedPrStates = new Set([
  'release_waiting',
  'publishing',
  'publication_pending',
  'draft',
  'complete',
  'published',
]);

function isDemoTicket(ticket: unknown): boolean {
  if (typeof ticket !== 'string') return false;
  const identifier = ticket.trim().replace(/^(?:(?:local|story):\s*)+/i, '');
  return /^demo(?::|-\d+$)/i.test(identifier);
}

function publishedPullRequest(job: JobRecord | undefined, ticket: DashboardRun['ticket']) {
  if (!job || !publishedPrStates.has(job.state)) return null;
  if (job.state === 'draft' && (isDemoTicket(ticket) || ('ticket' in job && isDemoTicket(job.ticket)))) {
    return null;
  }
  if (typeof job.pr !== 'string' || typeof job.repository !== 'string' || !job.repository.trim()) {
    return null;
  }

  // Match the original URL before any URL parser can normalize unsafe path segments or ports.
  const match = /^https:\/\/github\.com\/([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)\/([A-Za-z0-9_.-]+)\/pull\/([1-9][0-9]*)$/.exec(job.pr);
  if (!match || match[0] !== job.pr) return null;
  const [, owner, repository, number] = match;
  if (repository === '.' || repository === '..' || owner.includes('--')) return null;
  if (`${owner}/${repository}`.toLowerCase() !== job.repository.toLowerCase()) return null;

  return { href: job.pr, number };
}

export function DashboardPage({
  data,
  searchQuery,
  onOpenJob,
  onRefresh,
  onAction,
}: {
  data: SnapshotData;
  searchQuery: string;
  onOpenJob: (jobId: number, tab?: 'Checklist' | 'Timeline', initialRun?: DashboardRun) => void;
  onRefresh: () => void;
  onAction: (jobId: number, action: string, approval: string) => Promise<void>;
}) {
  const [statusFilter, setStatusFilter] = useState('all');
  const [providerFilter, setProviderFilter] = useState('all');
  const [payload, setPayload] = useState<DashboardPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [requirementRun, setRequirementRun] = useState<DashboardRun | null>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const requirementRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const providerRef = useRef<HTMLSelectElement>(null);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    const requirement = requirementRef.current;
    if (!requirementRun || !dialog || !requirement) return;

    const trigger = triggerRef.current;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    dialog.showModal();
    requirement.scrollTop = 0;
    requirement.focus({ preventScroll: true });

    return () => {
      dialog.close();
      document.body.style.overflow = previousOverflow;
      const target = trigger?.isConnected ? trigger : providerRef.current;
      target?.focus({ preventScroll: true });
    };
  }, [requirementRun]);

  useEffect(() => {
    let active = true;
    setLoading(true);
    fetchDashboard({
      status: statusFilter,
      provider: providerFilter,
      q: searchQuery,
      limit: 100,
    })
      .then((res) => {
        if (active) setPayload(res);
      })
      .catch(() => {})
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [statusFilter, providerFilter, searchQuery, data.generation, data.jobs.length, data.events.length]);

  const summary = payload?.summary || {
    total: 0,
    running: 0,
    waiting: 0,
    passed: 0,
    failed: 0,
    paused: 0,
  };
  const runs = payload?.runs || [];

  async function exportAudit(format: 'json' | 'csv') {
    const res = await apiRequest<unknown>(`/audit/export?format=${format}`);
    const content = typeof res === 'string' ? res : JSON.stringify(res, null, 2);
    downloadTextFile(
      `saarang-audit.${format}`,
      content,
      format === 'csv' ? 'text/csv' : 'application/json',
    );
  }

  function handleRowClick(run: DashboardRun) {
    if (run.job_id != null) {
      onOpenJob(run.job_id, 'Checklist', run);
    }
  }

  const kpis: Array<{ key: string; label: string; value: number; dotStatus: string }> = [
    { key: 'total', label: 'Total runs', value: summary.total, dotStatus: 'pending' },
    { key: 'running', label: 'Running', value: summary.running, dotStatus: 'running' },
    { key: 'waiting', label: 'Needs you', value: summary.waiting, dotStatus: 'waiting' },
    { key: 'passed', label: 'Verified', value: summary.passed, dotStatus: 'passed' },
    { key: 'failed', label: 'Failed', value: summary.failed, dotStatus: 'failed' },
    ...(summary.paused > 0
      ? [{ key: 'paused', label: 'Paused', value: summary.paused, dotStatus: 'pending' }]
      : []),
  ];

  return (
    <div className="saarang-page">
      <div className="saarang-header-row">
        <div>
          <Heading level={2}>ADLC Pipelines</Heading>
          <Text color="secondary" size="sm">
            Click any run to inspect its 6-agent sign-off checklist & deterministic checks · {runs.length} of{' '}
            {payload?.total_filtered ?? summary.total} shown
          </Text>
        </div>
        <div className="saarang-toolbar-group">
          <Badge
            variant={data.parallel_pool && data.parallel_pool.active_count > 0 ? 'info' : 'neutral'}
            label={`Workers ${data.parallel_pool?.active_count ?? 0}/${data.parallel_pool?.max_workers ?? 3}`}
          />
          <Button label="Refresh" size="sm" variant="ghost" onClick={onRefresh} />
          <Button label="Audit JSON" size="sm" variant="secondary" onClick={() => exportAudit('json')} />
          <Button label="Audit CSV" size="sm" variant="secondary" onClick={() => exportAudit('csv')} />
        </div>
      </div>

      <div className="saarang-kpi-grid">
        {kpis.map((item) => (
          <Card key={item.key} padding={3} elevation="none">
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <StageDot status={item.dotStatus} label={item.label} />
                <Text color="secondary" size="sm">{item.label}</Text>
              </div>
              <div className="saarang-kpi-value">{item.value}</div>
            </div>
          </Card>
        ))}
      </div>

      <div className="saarang-toolbar">
        <SegmentedControl
          label="Filter runs by status"
          size="sm"
          value={statusFilter}
          onChange={setStatusFilter}
        >
          <SegmentedControlItem value="all" label="All" />
          <SegmentedControlItem value="running" label="Running" />
          <SegmentedControlItem value="waiting" label="Needs you" />
          <SegmentedControlItem value="passed" label="Verified" />
          <SegmentedControlItem value="failed" label="Failed" />
          {summary.paused > 0 && <SegmentedControlItem value="paused" label="Paused" />}
        </SegmentedControl>

        <div className="saarang-toolbar-group">
          <select
            ref={providerRef}
            aria-label="Filter by provider"
            className="saarang-select"
            value={providerFilter}
            onChange={(e) => setProviderFilter(e.target.value)}
          >
            <option value="all">All providers</option>
            <option value="copilot">Copilot</option>
            <option value="codex">Codex</option>
            <option value="claude">Claude</option>
          </select>
        </div>
      </div>

      {runs.length === 0 ? (
        <Card padding={6}>
          <EmptyState
            title={loading ? 'Loading pipeline runs…' : 'No matching pipeline runs'}
            description="Launch a run from New Run or adjust your status and provider filters."
          />
        </Card>
      ) : (
        <div className="runs-table-wrap">
          <table className="runs-table">
            <thead>
              <tr>
                <th>Run</th>
                <th>Story / Requirement</th>
                <th>Lifecycle</th>
                <th>6-Agent ADLC Pipeline</th>
                <th>Deterministic Checks</th>
                <th>Agent Routing</th>
                <th>Updated</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {runs.map((run) => {
                const summaryCheck = run.check_summary || { total: 0, passed: 0, failed: 0 };
                const checkStatus = run.stages?.find((stage) => stage.name === 'Tester')?.status || 'pending';
                const jobObj = run.job_id != null ? data.jobs.find((j) => j.id === run.job_id) : undefined;
                const pullRequest = publishedPullRequest(jobObj, run.ticket);
                const canQuickApprove =
                  jobObj && jobObj.state === 'design' && Boolean(jobObj.approval);
                const stages =
                  run.stages && run.stages.length > 0
                    ? run.stages
                    : ADLC_STAGES.map((s) => ({ name: s.key, status: 'pending', elapsed_ms: null }));

                return (
                  <tr
                    key={run.run_id}
                    className="dashboard-run-row"
                    tabIndex={0}
                    onClick={() => handleRowClick(run)}
                    onKeyDown={(e) => {
                      if (e.target !== e.currentTarget) return;
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        handleRowClick(run);
                      }
                    }}
                  >
                    <td className="run-id-cell">
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                        <strong>{runLabel(run)}</strong>
                        <Button
                          label="ⓘ"
                          aria-label={`View full requirement for ${runLabel(run)}`}
                          aria-haspopup="dialog"
                          size="sm"
                          variant="ghost"
                          onClick={(e) => {
                            e.stopPropagation();
                            triggerRef.current = e.currentTarget;
                            setRequirementRun(run);
                          }}
                        />
                        {run.tier && <Badge variant={run.tier === 'T2' ? 'warning' : 'neutral'} label={run.tier} />}
                      </div>
                      <span className="run-id-sub">
                        {formatTicketId(run.ticket, run.job_id ?? undefined)} · r{run.revision ?? 1}
                        {run.branch_conflicts?.has_conflicts ? ' · ⚠ Conflict' : ''}
                      </span>
                      {pullRequest && (
                        <a
                          href={pullRequest.href}
                          target="_blank"
                          rel="noopener noreferrer"
                          onClick={(e) => e.stopPropagation()}
                          style={{
                            display: 'inline-flex',
                            alignItems: 'center',
                            minHeight: 24,
                            whiteSpace: 'nowrap',
                            textDecoration: 'underline',
                            outlineOffset: 2,
                          }}
                        >
                          GitHub PR #{pullRequest.number}
                        </a>
                      )}
                    </td>
                    <td className="run-task-cell">
                      <div style={{ overflowWrap: 'anywhere' }}>{storySummary(run.task)}</div>
                      {(run.repository || jobObj?.repository) && (
                        <Text color="secondary" size="sm">
                          {run.repository || jobObj?.repository}
                        </Text>
                      )}
                    </td>
                    <td className="nowrap">
                      <StatusBadge status={run.status} />
                    </td>
                    <td className="nowrap">
                      <div className="pipeline-segments">
                        {stages.map((st) => {
                          const meta = getStageMeta(st.name);
                          return (
                            <Tooltip
                              key={st.name}
                              content={`${meta.label} (${meta.gateKind}): ${formatAdlcState(st.status)}`}
                            >
                              <span className={`pipeline-seg st-${st.status || 'pending'}`}>
                                <StageDot status={st.status} label={`${meta.label} ${st.status}`} />
                                {meta.shortLabel}
                              </span>
                            </Tooltip>
                          );
                        })}
                      </div>
                    </td>
                    <td className="nowrap">
                      <StatusBadge
                        status={checkStatus}
                        label={`${summaryCheck.passed}/${summaryCheck.total} passed`}
                      />
                    </td>
                    <td>
                      <div style={{ fontSize: 12 }}>
                        <strong>{(run.providers || []).join(', ') || 'local'}</strong>
                        <span className="run-id-sub">
                          {(run.models || []).join(', ') || 'default'}
                        </span>
                      </div>
                    </td>
                    <td className="nowrap" style={{ fontSize: 12, color: 'var(--color-text-secondary)' }}>
                      {formatTimestamp(run.updated ?? run.updated_at)}
                    </td>
                    <td className="nowrap" onClick={(e) => e.stopPropagation()}>
                      <div className="saarang-toolbar-group" style={{ justifyContent: 'flex-end' }}>
                        {canQuickApprove && jobObj && jobObj.approval && (
                          <Button
                            label="Approve"
                            size="sm"
                            variant="primary"
                            onClick={() => onAction(jobObj.id, 'approve', jobObj.approval!)}
                          />
                        )}
                        {run.job_id != null && (
                          <Button
                            label="Checklist →"
                            size="sm"
                            variant="secondary"
                            onClick={() => onOpenJob(run.job_id!, 'Checklist')}
                          />
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {requirementRun && (
        <dialog
          ref={dialogRef}
          aria-modal="true"
          aria-labelledby="dashboard-requirement-title"
          onCancel={(e) => {
            e.preventDefault();
            setRequirementRun(null);
          }}
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              e.preventDefault();
              e.stopPropagation();
              setRequirementRun(null);
              return;
            }
            if (e.key !== 'Tab') return;
            const closeButton = e.currentTarget.querySelector('button');
            const requirement = requirementRef.current;
            if (!closeButton || !requirement) return;
            if (e.shiftKey && document.activeElement === closeButton) {
              e.preventDefault();
              requirement.focus({ preventScroll: true });
            } else if (!e.shiftKey && document.activeElement === requirement) {
              e.preventDefault();
              closeButton.focus({ preventScroll: true });
            }
          }}
          style={{
            boxSizing: 'border-box',
            width: 'min(42rem, calc(100vw - 2rem))',
            maxWidth: 'calc(100vw - 2rem)',
            maxHeight: 'min(85dvh, calc(100dvh - 2rem))',
            margin: 'auto',
            padding: 20,
            border: 'none',
            borderRadius: 12,
            background: 'var(--color-bg-surface, Canvas)',
            color: 'var(--color-text-primary, CanvasText)',
            boxShadow: '0 16px 48px rgba(0, 0, 0, 0.24)',
            overflow: 'hidden',
          }}
        >
          <div
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: 16,
              minWidth: 0,
              maxHeight: 'calc(min(85dvh, 100dvh - 2rem) - 40px)',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
              <div id="dashboard-requirement-title" style={{ minWidth: 0, overflowWrap: 'anywhere' }}>
                <Heading level={3}>Full requirement · {runLabel(requirementRun)}</Heading>
              </div>
              <Button
                label="Close"
                size="sm"
                variant="secondary"
                onClick={() => setRequirementRun(null)}
              />
            </div>
            <div
              ref={requirementRef}
              role="region"
              aria-label="Full requirement text"
              tabIndex={0}
              style={{
                minHeight: 0,
                minWidth: 0,
                overflowY: 'auto',
                overscrollBehavior: 'contain',
                whiteSpace: 'pre-wrap',
                overflowWrap: 'anywhere',
                lineHeight: 1.6,
                padding: 4,
                outlineOffset: 2,
              }}
            >{requirementRun.task}</div>
          </div>
        </dialog>
      )}
    </div>
  );
}
