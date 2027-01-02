import { useEffect, useMemo, useState } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Banner } from '@astryxdesign/core/Banner';
import { BreadcrumbItem, Breadcrumbs } from '@astryxdesign/core/Breadcrumbs';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { CodeDiff, splitUnifiedDiff } from '@astryxdesign/core/CodeDiff';
import { EmptyState } from '@astryxdesign/core/EmptyState';
import { Heading } from '@astryxdesign/core/Heading';
import { MetadataList, MetadataListItem } from '@astryxdesign/core/MetadataList';
import { SegmentedControl, SegmentedControlItem } from '@astryxdesign/core/SegmentedControl';
import { Tab, TabList } from '@astryxdesign/core/TabList';
import { Text } from '@astryxdesign/core/Text';
import {
  ADLC_STAGES,
  classifyCheckRow,
  formatAdlcState,
  formatTicketId,
  getStageMeta,
  jobSignoffStatus,
  storySummary,
} from '../adlc';
import {
  apiRequest,
  buildJobExport,
  downloadTextFile,
  fetchDashboard,
  formatTimestamp,
} from '../api';
import { StageDot, StatusBadge } from '../components/StatusBadge';
import { AgentWork, IntegrationPreview } from '../components/AgentWork';
import type {
  ChecklistMatrix,
  DashboardRun,
  JobRecord,
  JobTabId,
  LiveLogEntry,
  SnapshotData,
} from '../types';

function buildMarkdownSignoff(job: JobRecord, matrix: ChecklistMatrix, tier?: string): string {
  const agents = matrix.agents;
  const header = `| Check | Kind | ${agents.map((a) => getStageMeta(a).label).join(' | ')} |`;
  const sep = `| --- | --- | ${agents.map(() => '---').join(' | ')} |`;
  const lines: string[] = [
    `### ADLC Sign-Off Checklist — Run #${job.id} (${formatTicketId(job.ticket, job.id)})${tier ? ` · Tier ${tier}` : ''}`,
    `> ${job.task}`,
    '',
    header,
    sep,
  ];
  for (const row of matrix.rows) {
    const kind = classifyCheckRow(row.id, row.label, false);
    lines.push(
      `| **${row.id}** ${row.label} | ${kind} | ${agents
        .map((a) => {
          const c = row.cells[a] || { status: 'pending', comment: '' };
          return `\`${c.status}\` ${c.comment}`;
        })
        .join(' | ')} |`,
    );
    for (const child of row.children || []) {
      const cKind = classifyCheckRow(child.id, child.label, true);
      lines.push(
        `| ↳ ${child.id} ${child.label} | ${cKind} | ${agents
          .map((a) => {
            const c = child.cells[a] || { status: 'pending', comment: '' };
            return `\`${c.status}\` ${c.comment}`;
          })
          .join(' | ')} |`,
      );
    }
  }
  return lines.join('\n');
}

function countDiffLines(patch: string): { add: number; del: number } {
  let add = 0;
  let del = 0;
  for (const line of patch.split('\n')) {
    if (line.startsWith('+') && !line.startsWith('+++')) add += 1;
    else if (line.startsWith('-') && !line.startsWith('---')) del += 1;
  }
  return { add, del };
}

export function JobDetailPage({
  data,
  job,
  initialRun,
  liveLogs = [],
  activeTab,
  onTabChange,
  onBack,
  onAction,
}: {
  data: SnapshotData;
  job: JobRecord;
  initialRun?: DashboardRun | null;
  liveLogs?: LiveLogEntry[];
  activeTab: JobTabId;
  onTabChange: (tab: JobTabId) => void;
  onBack: () => void;
  onAction: (jobId: number, action: string, approval: string, task?: string, directions?: string) => Promise<void>;
}) {
  const matchesJob = (run: DashboardRun) => run.job_id === job.id && run.revision === job.revision;
  const snapshotRun = data.runs_dashboard?.runs.find(matchesJob);
  const [fetchedRun, setRunData] = useState<DashboardRun | null>(initialRun ?? null);
  const runData = snapshotRun ?? (fetchedRun && matchesJob(fetchedRun) ? fetchedRun : null);
  const [loadingRun, setLoadingRun] = useState(!runData);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [focusedStage, setFocusedStage] = useState<string | null>(null);
  const [matrixFilter, setMatrixFilter] = useState<'all' | 'attention' | 'deterministic'>('all');
  const [copiedNotice, setCopiedNotice] = useState<string | null>(null);
  const [diffMode, setDiffMode] = useState<'unified' | 'split'>('unified');
  const [selectedDiffPath, setSelectedDiffPath] = useState<string | null>(null);
  const [replanOpen, setReplanOpen] = useState(false);
  const [replanText, setReplanText] = useState(job.task);
  const [activeTool, setActiveTool] = useState<'none' | 'steer' | 'plan' | 'compare' | 'heal'>('none');
  const [steerText, setSteerText] = useState('');
  const [saveToPlaybook, setSaveToPlaybook] = useState(false);
  const [approvalDirections, setApprovalDirections] = useState('');
  const [existingPull, setExistingPull] = useState('');
  const [refineryResult, setRefineryResult] = useState<Record<string, unknown> | null>(null);
  const [planChangeText, setPlanChangeText] = useState(job.plan?.change || '');
  const [planFilesText, setPlanFilesText] = useState((job.plan?.files || []).join(', '));
  const [planChecksText, setPlanChecksText] = useState((job.plan?.checks || []).join('\n'));
  const [healLogText, setHealLogText] = useState('');
  const [compareResult, setCompareResult] = useState<Record<string, unknown> | null>(null);
  const [diffCommentFile, setDiffCommentFile] = useState('');
  const [diffCommentLine, setDiffCommentLine] = useState('1');
  const [diffCommentBody, setDiffCommentBody] = useState('');
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [graphData, setGraphData] = useState<Record<string, unknown> | null>(null);

  useEffect(() => {
    setReplanText(job.task);
    setExistingPull('');
    setPlanChangeText(job.plan?.change || '');
    setPlanFilesText((job.plan?.files || []).join(', '));
    setPlanChecksText((job.plan?.checks || []).join('\n'));
    setFocusedStage(null);
    setSelectedDiffPath(null);
    setActiveTool('none');
    setCompareResult(null);
  }, [job.id, job.task]);

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === 'Escape' && !replanOpen) {
        const tag = (e.target as HTMLElement | null)?.tagName;
        if (tag !== 'INPUT' && tag !== 'TEXTAREA' && tag !== 'SELECT') {
          onBack();
        }
      }
    }
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onBack, replanOpen]);

  useEffect(() => {
    if (snapshotRun) {
      setLoadingRun(false);
      return;
    }
    let alive = true;
    setLoadingRun(true);
    fetchDashboard({ limit: 100 })
      .then((res) => {
        if (!alive) return;
        const match = (res.runs || []).find((r) => r.job_id === job.id && r.revision === job.revision);
        setRunData(match || null);
      })
      .catch(() => {})
      .finally(() => {
        if (alive) setLoadingRun(false);
      });
    return () => {
      alive = false;
    };
  }, [job.id, job.state, job.revision, data.generation, data.events.length, snapshotRun]);

  useEffect(() => {
    if (activeTab !== 'Dependency graph' || !data.planner_scope) return;
    let alive = true;
    const latestRunId = data.events.find((e) => e.job === job.id && e.revision === job.revision)?.run_id || '';
    if (!latestRunId) return;
    apiRequest<Record<string, unknown>>(
      `/planner/graph?job=${job.id}&revision=${job.revision}&run_id=${encodeURIComponent(latestRunId)}`,
    )
      .then((res) => {
        if (alive) setGraphData(res);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [activeTab, job.id, job.revision, data.planner_scope, data.events]);

  const jobEvents = useMemo(
    () => data.events.filter((e) => e.job === job.id),
    [data.events, job.id],
  );
  const plannerTrace = useMemo(
    () => (data.planner_timelines?.[String(job.id)] || []).slice().reverse(),
    [data.planner_timelines, job.id],
  );

  const diffFiles = useMemo(() => {
    const raw = job.evidence?.diff;
    if (!raw || !raw.trim()) return [];
    try {
      const split = splitUnifiedDiff(raw);
      return split.length > 0 ? split : [{ path: job.plan?.file || 'changes.diff', patch: raw }];
    } catch {
      return [{ path: job.plan?.file || 'changes.diff', patch: raw }];
    }
  }, [job.evidence?.diff, job.plan?.file]);

  async function runAction(action: string, taskOverride?: string, directions?: string) {
    if (!job.approval || busyAction) return;
    setBusyAction(action);
    try {
      await onAction(job.id, action, job.approval, taskOverride, directions);
      if (action === 'replan' || action === 'revise') setReplanOpen(false);
      if (directions) setApprovalDirections('');
    } finally {
      setBusyAction(null);
    }
  }

  function flashCopy(label: string) {
    setCopiedNotice(label);
    window.setTimeout(() => setCopiedNotice(null), 2200);
  }

  function handleExportJson() {
    const doc = buildJobExport(data, job);
    downloadTextFile(`saarang-run-${job.id}-r${job.revision}.json`, JSON.stringify(doc, null, 2));
  }

  async function handleCopyMarkdown() {
    if (!matrix) return;
    const md = buildMarkdownSignoff(job, matrix, runData?.tier);
    try {
      await navigator.clipboard.writeText(md);
      flashCopy('Sign-off Markdown copied');
    } catch {
      downloadTextFile(`saarang-run-${job.id}-signoff.md`, md, 'text/markdown');
      flashCopy('Sign-off Markdown downloaded');
    }
  }

  async function handleCopyPatch() {
    const raw = job.evidence?.diff;
    if (!raw) return;
    try {
      await navigator.clipboard.writeText(raw);
      flashCopy('Patch copied');
    } catch {
      downloadTextFile(`saarang-run-${job.id}.patch`, raw, 'text/plain');
      flashCopy('Patch downloaded');
    }
  }

  async function handleDownloadPatch() {
    if (job.evidence?.diff && !job.story) {
      downloadTextFile(`saarang-run-${job.id}.patch`, job.evidence.diff, 'text/plain');
      return;
    }
    if (!job.approval) return;
    const res = await apiRequest<{ patch: string }>('/story/patch', {
      body: { id: job.id, approval: job.approval },
    });
    if (res?.patch) {
      downloadTextFile(`saarang-run-${job.id}.patch`, res.patch, 'text/plain');
    }
  }

  async function handleSteerSubmit() {
    if (!steerText.trim()) return;
    setBusyAction('steer');
    try {
      await apiRequest('/steer', { body: { id: job.id, guidance: steerText.trim() } });
      if (saveToPlaybook) {
        await apiRequest('/playbooks', {
          body: {
            action: 'add',
            source_kind: 'operator_direction',
            rule: steerText.trim(),
            repository: job.repository || '',
            scope: 'repo',
          },
        });
      }
      setSteerText('');
      setSaveToPlaybook(false);
      setActiveTool('none');
      flashCopy(saveToPlaybook ? 'Directions sent & saved to Playbook' : 'Directions sent to agents');
    } finally {
      setBusyAction(null);
    }
  }

  async function handleRunRefinery() {
    setBusyAction('refinery');
    try {
      const res = await apiRequest<Record<string, unknown>>('/refinery/run', { body: { id: job.id } });
      setRefineryResult(res);
      flashCopy(res.clean_merge ? 'Refinery: clean merge verified' : 'Refinery: human rebase guide ready');
    } finally {
      setBusyAction(null);
    }
  }

  async function handlePlanEditSubmit() {
    setBusyAction('plan_edit');
    try {
      await apiRequest('/plan/edit', {
        body: {
          id: job.id,
          approval: job.approval,
          updates: {
            change: planChangeText.trim(),
            files: planFilesText.split(',').map((s) => s.trim()).filter(Boolean),
            checks: planChecksText.split('\n').map((s) => s.trim()).filter(Boolean),
          },
        },
      });
      setActiveTool('none');
      flashCopy('Plan updated');
    } finally {
      setBusyAction(null);
    }
  }

  async function handleCompareModels() {
    setBusyAction('compare');
    try {
      const res = await apiRequest<Record<string, unknown>>('/runs/compare', {
        body: {
          id: job.id,
          baseline: { provider: 'copilot', model: 'gemini-4-neon' },
          challenger: { provider: 'codex', model: 'gpt-6.1-terra' },
        },
      });
      setCompareResult(res);
      setActiveTool('compare');
    } finally {
      setBusyAction(null);
    }
  }

  async function handleSelfHealCi() {
    if (!healLogText.trim()) return;
    setBusyAction('ci_heal');
    try {
      await apiRequest('/ci/heal', {
        body: { id: job.id, approval: job.approval, failure_log: healLogText.trim() },
      });
      setHealLogText('');
      setActiveTool('none');
      flashCopy('CI self-heal queued');
    } finally {
      setBusyAction(null);
    }
  }

  async function handleDiffCommentSubmit() {
    if (!diffCommentBody.trim()) return;
    setBusyAction('diff_comment');
    try {
      await apiRequest('/diff/comment', {
        body: {
          id: job.id,
          file: diffCommentFile || diffFiles[0]?.path || 'diff',
          line: Number(diffCommentLine) || 1,
          body: diffCommentBody.trim(),
        },
      });
      setDiffCommentBody('');
      flashCopy('Diff comment saved');
    } finally {
      setBusyAction(null);
    }
  }

  const matrix: ChecklistMatrix | undefined = runData?.checklist_matrix;
  const allAgents = matrix?.agents || ADLC_STAGES.map((s) => s.key);
  const visibleAgents = focusedStage ? allAgents.filter((a) => a === focusedStage) : allAgents;

  const filteredMatrixRows = useMemo(() => {
    if (!matrix) return [];
    return matrix.rows
      .map((row) => {
        const children = (row.children || []).filter((child) => {
          if (matrixFilter === 'deterministic') {
            return classifyCheckRow(child.id, child.label, true) === 'Deterministic';
          }
          if (matrixFilter === 'attention') {
            return allAgents.some((a) =>
              ['failed', 'waiting', 'pending'].includes(child.cells[a]?.status || 'pending'),
            );
          }
          return true;
        });
        const parentMatches =
          matrixFilter === 'all' ||
          (matrixFilter === 'deterministic' &&
            (classifyCheckRow(row.id, row.label, false) === 'Deterministic' || children.length > 0)) ||
          (matrixFilter === 'attention' &&
            (children.length > 0 ||
              allAgents.some((a) =>
                ['failed', 'waiting', 'pending'].includes(row.cells[a]?.status || 'pending'),
              )));
        return parentMatches ? { ...row, children } : null;
      })
      .filter((r): r is ChecklistMatrix['rows'][number] => r !== null);
  }, [matrix, matrixFilter, allAgents]);

  const checkSummary = runData?.check_summary || { total: 0, passed: 0, failed: 0, pending: 0 };
  const testerStatus = runData?.stages.find((stage) => stage.name === 'Tester')?.status;
  const signoffStatus = jobSignoffStatus(job, runData);
  const canApprove =
    job.state === 'design' &&
    Boolean(job.approval) &&
    !job.plan?.judge?.toLowerCase().includes('blocked');
  const canCreateDraft = job.state === 'review' && Boolean(job.approval) && !job.story;
  const canAcceptStory = job.state === 'review' && Boolean(job.approval) && Boolean(job.story);
  const canLinkStory = job.state === 'complete' && Boolean(job.approval) && Boolean(job.story) && !job.pr;
  const githubPR = job.pr?.match(/^https:\/\/github\.com\/([a-z0-9_.-]+\/[a-z0-9_.-]+)\/pull\/([1-9][0-9]*)$/i);
  const canPublish =
    !job.story && ['publish_pending', 'publication_pending'].includes(job.state) && Boolean(job.approval);
  const canHandBack = job.state === 'held' && Boolean(job.approval);
  const canTakeOver = !['complete', 'draft', 'held'].includes(job.state) && Boolean(job.approval);
  const canRetry = (['failed', 'rejected', 'interrupted'].includes(job.state) || (job.story && job.state === 'blocked'))
    && Boolean(job.approval);
  const retryAction = job.state === 'interrupted' ? 'resume' : 'retry';
  const replanAction = job.state === 'blocked' || replanText.trim() !== job.task.trim() ? 'revise' : 'replan';

  const visibleDiffFiles = selectedDiffPath
    ? diffFiles.filter((f) => f.path === selectedDiffPath)
    : diffFiles;

  return (
    <div className="saarang-page">
      {/* Compact full-width ADLC Run Header */}
      <Card padding={4} elevation="low">
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div className="saarang-header-row">
            <Breadcrumbs>
              <BreadcrumbItem onClick={onBack}>Pipelines</BreadcrumbItem>
              <BreadcrumbItem isCurrent>{`Run #${job.id}`}</BreadcrumbItem>
            </Breadcrumbs>
            <div className="saarang-toolbar-group">
              <Badge variant="neutral" label={formatTicketId(job.ticket, job.id)} />
              {runData?.tier && (
                <Badge
                  variant={runData.tier === 'T2' ? 'warning' : 'info'}
                  label={`${runData.tier} · ${runData.tier_name || ''}`.trim()}
                />
              )}
              <StatusBadge status={signoffStatus} />
              <Text color="secondary" size="sm">
                Rev {job.revision} · Attempt {job.attempt}
              </Text>
              {job.pr && githubPR && githubPR[1].toLowerCase() === job.repository?.toLowerCase() ? (
                <a href={job.pr} target="_blank" rel="noopener noreferrer">
                  GitHub PR #{githubPR[2]}{job.pr_status === 'merged' ? ' · Merged' : ' · Open'}
                </a>
              ) : job.pr && <Badge variant="success" label={job.pr} />}
              {copiedNotice && <Badge variant="info" label={copiedNotice} />}
            </div>
          </div>

          <div className="saarang-header-row" style={{ alignItems: 'flex-start' }}>
            <div style={{ flex: '1 1 480px', display: 'flex', flexDirection: 'column', gap: 6 }}>
              <Heading level={1}>{storySummary(job.task)}</Heading>
              {storySummary(job.task) !== job.task && (
                <details className="job-requirement" key={`${job.id}-${job.revision}`}>
                  <summary>Full requirement</summary>
                  <p>{job.task}</p>
                </details>
              )}
              {job.plan?.change && activeTab !== 'Agent Work' && (
                <div className="job-change"><Text color="secondary">{job.plan.change}</Text></div>
              )}
              {job.repository && job.plan?.commit && (
                <Text size="sm" color="secondary">
                  <a href={`https://github.com/${job.repository}/commit/${job.plan.commit}`} target="_blank" rel="noreferrer">
                    {job.repository} · {job.plan.commit.slice(0, 12)}
                  </a>
                  {job.plan.graphify && ` · Graphify · ${job.plan.graphify.nodes} nodes · ${job.plan.graphify.edges} edges`}
                </Text>
              )}
            </div>

            <div className="saarang-toolbar-group">
              {canApprove && (
                <Button
                  label="Approve plan"
                  variant="primary"
                  size="sm"
                  isLoading={busyAction === 'approve'}
                  onClick={() => runAction('approve')}
                />
              )}
              {canCreateDraft && (
                <Button
                  label="Record draft"
                  variant="primary"
                  size="sm"
                  isLoading={busyAction === 'approve'}
                  onClick={() => runAction('approve')}
                />
              )}
              {canAcceptStory && (
                <Button
                  label="Approve & publish PR"
                  variant="primary"
                  size="sm"
                  isLoading={busyAction === 'release_story'}
                  onClick={() => runAction('release_story')}
                />
              )}
              {canPublish && (
                <Button
                  label="Publish PR"
                  variant="primary"
                  size="sm"
                  isLoading={busyAction === 'publish'}
                  onClick={() => runAction('publish')}
                />
              )}
              {job.story && job.state === 'publication_pending' && (
                <Button
                  label="Recheck GitHub release"
                  variant="primary"
                  size="sm"
                  isLoading={busyAction === 'release_story'}
                  onClick={() => runAction('release_story')}
                />
              )}
              {canRetry && (
                <Button
                  label={retryAction === 'resume' ? 'Resume' : job.state === 'blocked' ? 'Retry planning' : 'Retry'}
                  variant="primary"
                  size="sm"
                  isLoading={busyAction === retryAction}
                  onClick={() => runAction(retryAction)}
                />
              )}
              {canHandBack && (
                <Button
                  label="Hand back"
                  variant="secondary"
                  size="sm"
                  isLoading={busyAction === 'handback'}
                  onClick={() => runAction('handback')}
                />
              )}
              {canTakeOver && (
                <Button
                  label="Take over"
                  variant="secondary"
                  size="sm"
                  isLoading={busyAction === 'takeover'}
                  onClick={() => runAction('takeover')}
                />
              )}
              {((job.evidence?.diff && !job.story) || (job.story && job.state === 'complete')) && (
                <Button label="Download patch" variant="secondary" size="sm" onClick={handleDownloadPatch} />
              )}
              <Button
                label="Steer"
                variant="secondary"
                size="sm"
                onClick={() => setActiveTool((t) => (t === 'steer' ? 'none' : 'steer'))}
              />
              {['design', 'blocked', 'held'].includes(job.state) && (
                <Button
                  label="Edit plan"
                  variant="secondary"
                  size="sm"
                  onClick={() => setActiveTool((t) => (t === 'plan' ? 'none' : 'plan'))}
                />
              )}
              {['failed', 'draft'].includes(job.state) && (
                <Button
                  label="Self-heal CI"
                  variant="secondary"
                  size="sm"
                  onClick={() => setActiveTool((t) => (t === 'heal' ? 'none' : 'heal'))}
                />
              )}
              <Button
                label="Compare models"
                variant="ghost"
                size="sm"
                isLoading={busyAction === 'compare'}
                onClick={handleCompareModels}
              />
              <Button label="Export JSON" variant="secondary" size="sm" onClick={handleExportJson} />
            </div>
          </div>

          {runData?.branch_conflicts?.has_conflicts && (
            <Banner
              status="warning"
              title={`Same-repo branch conflict detected with ${runData.branch_conflicts.conflict_count} parallel run(s)`}
              description={runData.branch_conflicts.conflicts
                .map(
                  (c) =>
                    `Overlaps Run #${c.other_job_id} (${c.other_branch}) on: ${c.overlapping_files.join(', ')}. Recommended merge order: Run #${c.merge_order.join(' → #')}.`,
                )
                .join(' ')}
              endContent={
                <div className="saarang-toolbar-group">
                  <Button
                    label="Run Refinery Auto-Merge"
                    size="sm"
                    variant="primary"
                    isLoading={busyAction === 'refinery'}
                    onClick={handleRunRefinery}
                  />
                  <Button
                    label="Copy merge guide"
                    size="sm"
                    variant="secondary"
                    onClick={async () => {
                      const md = runData.branch_conflicts?.pr_comment_markdown || '';
                      try {
                        await navigator.clipboard.writeText(md);
                        flashCopy('Merge guide copied');
                      } catch {
                        downloadTextFile(`saarang-run-${job.id}-merge-guide.md`, md, 'text/markdown');
                        flashCopy('Merge guide downloaded');
                      }
                    }}
                  />
                </div>
              }
            />
          )}

          {refineryResult && (
            <Banner
              status={refineryResult.clean_merge ? 'success' : 'warning'}
              title={`Refinery Merge Queue: ${String(refineryResult.status || '')}`}
              description={String(refineryResult.summary || '')}
            />
          )}

          {/* Prominent Human-in-the-Loop Decision & Directions Card */}
          {job.story && job.publication_error && (
            <Banner status="warning" title="GitHub release needs attention" description={job.publication_error} />
          )}
          {job.story && job.state === 'release_waiting' && (
            <Text>Waiting for GitHub checks before merging the approved PR.</Text>
          )}
          {canLinkStory && (
            <Card padding={4}>
              <div className="saarang-toolbar-group">
                <input
                  className="saarang-search-input"
                  aria-label="Existing GitHub PR URL and head SHA"
                  placeholder="https://github.com/owner/repo/pull/123@<full head SHA>"
                  value={existingPull}
                  onChange={(event) => setExistingPull(event.target.value)}
                  style={{ flex: 1 }}
                />
                <Button
                  label="Approve existing PR for merge"
                  isDisabled={!existingPull.trim()}
                  isLoading={busyAction === 'release_story'}
                  onClick={() => runAction('release_story', existingPull.trim())}
                />
              </div>
              <Text size="sm">Review the entire PR before approving its exact head, including any additional files.</Text>
            </Card>
          )}
          {(canApprove || canCreateDraft || canAcceptStory || Boolean(job.plan?.question)) && (
            <Card padding={4} elevation="none">
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <div className="saarang-header-row">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <Badge variant="warning" label="Action Required" />
                    <Text size="sm">
                      <strong>
                        {job.plan?.question
                          ? 'Architect needs clarification before continuing'
                          : canApprove
                            ? 'Plan Gate — Review scope & approve to start Implementer'
                            : canAcceptStory
                              ? 'Release Gate — Create a GitHub PR and merge when checks and permissions allow'
                              : 'Release Gate — Deterministic checks ready for final sign-off'}
                      </strong>
                    </Text>
                  </div>
                  {(job.repository || runData?.repository) && (
                    <Badge variant="neutral" label={job.repository || runData?.repository || ''} />
                  )}
                </div>

                {job.plan?.question ? (
                  <>
                    <Text color="secondary" size="sm">{job.plan.question}</Text>
                    <textarea
                      aria-label="Clarification answer and updated story"
                      className="saarang-textarea"
                      rows={2}
                      value={replanText}
                      onChange={(e) => setReplanText(e.target.value)}
                      placeholder="Answer the Architect's question or clarify acceptance criteria…"
                    />
                    <div className="saarang-toolbar-group" style={{ justifyContent: 'flex-end' }}>
                      <Button
                        label="Answer & Replan"
                        size="sm"
                        variant="primary"
                        isLoading={busyAction === replanAction}
                        onClick={() => runAction(replanAction, replanText)}
                      />
                    </div>
                  </>
                ) : (
                  <>
                    <input
                      aria-label="Optional directions with approval"
                      className="saarang-search-input"
                      style={{ width: '100%' }}
                      value={approvalDirections}
                      onChange={(e) => setApprovalDirections(e.target.value)}
                      placeholder="Optional directions for agents before continuing (e.g., keep diff minimal, add edge-case test for empty input)…"
                    />
                    <div className="saarang-toolbar-group" style={{ justifyContent: 'space-between' }}>
                      <div className="saarang-toolbar-group">
                        {canApprove && (
                          <Button
                            label="Edit plan & checks"
                            size="sm"
                            variant="secondary"
                            onClick={() => setActiveTool((t) => (t === 'plan' ? 'none' : 'plan'))}
                          />
                        )}
                        <Button
                          label="Reject"
                          size="sm"
                          variant="ghost"
                          onClick={() => runAction('reject', undefined, approvalDirections.trim() || undefined)}
                        />
                      </div>
                      <div className="saarang-toolbar-group">
                        {canApprove && (
                          <Button
                            label={approvalDirections.trim() ? 'Approve with directions' : 'Approve & start build'}
                            size="sm"
                            variant="primary"
                            isLoading={busyAction === 'approve'}
                            onClick={() => runAction('approve', undefined, approvalDirections.trim() || undefined)}
                          />
                        )}
                        {canCreateDraft && (
                          <Button
                            label="Record draft & finish"
                            size="sm"
                            variant="primary"
                            isLoading={busyAction === 'approve'}
                            onClick={() => runAction('approve', undefined, approvalDirections.trim() || undefined)}
                          />
                        )}
                        {canAcceptStory && (
                          <Button
                            label="Approve & publish PR"
                            size="sm"
                            variant="primary"
                            isLoading={busyAction === 'release_story'}
                            onClick={() => runAction('release_story', undefined, approvalDirections.trim() || undefined)}
                          />
                        )}
                      </div>
                    </div>
                  </>
                )}
              </div>
            </Card>
          )}

          {/* Always-handy 1-line Directions Bar for guiding agents anytime */}
          <div className="saarang-toolbar-group" style={{ flexWrap: 'wrap' }}>
            <input
              aria-label="Send directions to agents"
              className="saarang-search-input"
              style={{ flex: 1, minWidth: 260 }}
              placeholder="Give live directions to agents for this run (steers next step without restarting)…"
              value={steerText}
              onChange={(e) => setSteerText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && steerText.trim()) {
                  e.preventDefault();
                  handleSteerSubmit();
                }
              }}
            />
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 12 }}>
              <input
                type="checkbox"
                checked={saveToPlaybook}
                onChange={(e) => setSaveToPlaybook(e.target.checked)}
              />
              Save to Playbook
            </label>
            <Button
              label="Send directions"
              size="sm"
              variant="secondary"
              isDisabled={!steerText.trim()}
              isLoading={busyAction === 'steer'}
              onClick={handleSteerSubmit}
            />
          </div>

          {activeTool === 'steer' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <textarea
                aria-label="Live operator steering guidance"
                className="saarang-textarea"
                rows={2}
                placeholder="Inject live guidance for the next agent step without restarting the run…"
                value={steerText}
                onChange={(e) => setSteerText(e.target.value)}
              />
              <div className="saarang-toolbar-group" style={{ justifyContent: 'flex-end' }}>
                <Button label="Cancel" size="sm" variant="ghost" onClick={() => setActiveTool('none')} />
                <Button
                  label="Send steering"
                  size="sm"
                  variant="primary"
                  isLoading={busyAction === 'steer'}
                  onClick={handleSteerSubmit}
                />
              </div>
            </div>
          )}

          {activeTool === 'plan' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <Text size="sm" color="secondary">Edit Plan Gate scope & deterministic acceptance checks:</Text>
              <input
                aria-label="Plan summary"
                className="saarang-search-input"
                style={{ width: '100%' }}
                value={planChangeText}
                onChange={(e) => setPlanChangeText(e.target.value)}
                placeholder="Plan change summary"
              />
              <input
                aria-label="Scoped files"
                className="saarang-search-input"
                style={{ width: '100%' }}
                value={planFilesText}
                onChange={(e) => setPlanFilesText(e.target.value)}
                placeholder="Comma-separated file paths"
              />
              <textarea
                aria-label="Deterministic checks"
                className="saarang-textarea"
                rows={3}
                value={planChecksText}
                onChange={(e) => setPlanChecksText(e.target.value)}
                placeholder="One deterministic verification check per line"
              />
              <div className="saarang-toolbar-group" style={{ justifyContent: 'flex-end' }}>
                <Button label="Cancel" size="sm" variant="ghost" onClick={() => setActiveTool('none')} />
                <Button
                  label="Save plan edits"
                  size="sm"
                  variant="primary"
                  isLoading={busyAction === 'plan_edit'}
                  onClick={handlePlanEditSubmit}
                />
              </div>
            </div>
          )}

          {activeTool === 'heal' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <textarea
                aria-label="CI failure log"
                className="saarang-textarea"
                rows={3}
                placeholder="Paste failing CI log excerpt (bounded to max 2 self-heal attempts)…"
                value={healLogText}
                onChange={(e) => setHealLogText(e.target.value)}
              />
              <div className="saarang-toolbar-group" style={{ justifyContent: 'flex-end' }}>
                <Button label="Cancel" size="sm" variant="ghost" onClick={() => setActiveTool('none')} />
                <Button
                  label="Run bounded CI heal"
                  size="sm"
                  variant="primary"
                  isLoading={busyAction === 'ci_heal'}
                  onClick={handleSelfHealCi}
                />
              </div>
            </div>
          )}

          {activeTool === 'compare' && compareResult && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              <div className="saarang-header-row">
                <Text size="sm"><strong>Multi-Model Compare Arena</strong></Text>
                <Button label="Close" size="sm" variant="ghost" onClick={() => setActiveTool('none')} />
              </div>
              <pre className="saarang-pre">{JSON.stringify(compareResult, null, 2)}</pre>
            </div>
          )}

          {job.plan?.question && (
            <Banner
              status="warning"
              title="Clarification required at Architect gate"
              description={job.plan.question}
              endContent={
                <Button
                  label={replanOpen ? 'Hide editor' : 'Revise & replan'}
                  size="sm"
                  variant="secondary"
                  onClick={() => setReplanOpen((v) => !v)}
                />
              }
            />
          )}

          {job.plan?.assessment?.judge && (
            <Banner
              status={job.plan.assessment.passed ? 'info' : 'warning'}
              title="Plan review"
              description={job.plan.assessment.judge}
            />
          )}
          {(job.plan?.critic || job.plan?.judge) && (
            <Banner
              status={job.plan?.judge?.toLowerCase().includes('blocked') ? 'error' : 'info'}
              title="Plan Gate assessment"
              description={[
                job.plan?.critic ? `Critic · ${job.plan.critic}` : '',
                job.plan?.judge ? `Judge · ${job.plan.judge}` : '',
              ]
                .filter(Boolean)
                .join(' — ')}
            />
          )}

          {replanOpen && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, paddingTop: 4 }}>
              <textarea
                aria-label="Revised task"
                className="saarang-textarea"
                value={replanText}
                onChange={(e) => setReplanText(e.target.value)}
                rows={3}
              />
              <div className="saarang-toolbar-group" style={{ justifyContent: 'flex-end' }}>
                <Button label="Cancel" size="sm" variant="ghost" onClick={() => setReplanOpen(false)} />
                <Button
                  label="Replan"
                  size="sm"
                  variant="primary"
                  isLoading={busyAction === replanAction}
                  onClick={() => runAction(replanAction, replanText)}
                />
              </div>
            </div>
          )}
        </div>
      </Card>

      {/* Main full-width tabbed workbench */}
      <Card padding={4} elevation="none">
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          <div className="job-tabs">
            <TabList
              value={activeTab}
              onChange={(val) => onTabChange(val as JobTabId)}
              hasDivider
            >
              <Tab
                value="Checklist"
                label="Sign-Off Checklist"
                endContent={
                  checkSummary.total > 0 ? (
                    <Badge
                      variant={
                        testerStatus === 'failed'
                          ? 'error'
                          : testerStatus === 'passed'
                            ? 'success'
                            : 'neutral'
                      }
                      label={`${checkSummary.passed}/${checkSummary.total}`}
                    />
                  ) : undefined
                }
              />
              <Tab value="Agent Work" label="Agent Work" />
              <Tab value="Timeline" label="Timeline" />
              <Tab
                value="Diff"
                label="Code Diff"
                endContent={
                  diffFiles.length > 0 ? (
                    <Badge variant="neutral" label={`${diffFiles.length}`} />
                  ) : undefined
                }
              />
              <Tab value="Evidence" label="Evidence" />
              <Tab value="History" label="Audit History" />
              <Tab value="Dependency graph" label="Dependency Graph" />
              <Tab value="Hawkeye" label="Hawkeye" />
              <Tab value="Drawit" label="Drawit" />
            </TabList>
          </div>

          {activeTab === 'Agent Work' && (
            <AgentWork key={`${job.id}-${job.revision}`} job={job} run={runData} events={jobEvents}
              onDiff={() => onTabChange('Diff')} />
          )}
          {activeTab === 'Hawkeye' && <IntegrationPreview name={activeTab} />}
          {activeTab === 'Drawit' && (() => {
            if (runData?.source !== 'planner') {
              type DirectArtifact = NonNullable<JobRecord['drawit']>[number] & {
                job_id: number;
                evidence: string;
                digest: string;
                diff_digest?: string;
                refs?: { path: string; line: number; side: 'before' | 'after'; node?: string; edge?: number }[];
              };
              type UnfinishedReview = {
                job_id: number;
                run_id: string;
                revision: number;
                attempt: number;
                candidate: string;
                reviewer: string;
                evidence: string;
                digest: string;
                created: number;
                status: 'pending' | 'qa_recorded';
                artifact?: DirectArtifact;
              };
              const { drawit_unfinished: item } = job as JobRecord & { drawit_unfinished?: UnfinishedReview };
              const interrupted = job.state === 'interrupted' || job.state === 'held';
              const hash = (value: unknown): value is string =>
                typeof value === 'string' && value.length === 64 && /^[0-9a-f]{64}$/.test(value);
              if (!item || job.evidence != null || item.job_id !== job.id ||
                  !Number.isSafeInteger(item.revision) || item.revision !== job.revision || item.revision < 1 ||
                  !Number.isSafeInteger(item.attempt) || item.attempt !== job.attempt || item.attempt < 0 ||
                  typeof item.run_id !== 'string' || !item.run_id.trim() ||
                  (runData && (runData.run_id !== item.run_id ||
                    (runData.attempt != null && runData.attempt !== item.attempt))) ||
                  item.reviewer !== 'saarang-reviewer' || !hash(item.candidate) || !hash(item.digest) ||
                  typeof item.evidence !== 'string' || !item.evidence.startsWith('diff:') ||
                  !hash(item.evidence.slice(5)) || !Number.isFinite(item.created) || item.created <= 0 ||
                  !((item.status === 'pending' && (job.state === 'building' || interrupted)) ||
                    (item.status === 'qa_recorded' && interrupted))) {
                return <IntegrationPreview name="Drawit" job={job} />;
              }
              const artifact = item.status === 'qa_recorded' ? item.artifact : undefined;
              if (item.status === 'qa_recorded' && (!artifact || artifact.job_id !== job.id ||
                  artifact.run_id !== item.run_id || artifact.revision !== item.revision ||
                  artifact.attempt !== item.attempt || artifact.candidate !== item.candidate ||
                  artifact.reviewer !== item.reviewer || artifact.evidence !== item.evidence ||
                  artifact.digest !== item.digest || artifact.created !== item.created ||
                  !Array.isArray(artifact.sources) || !artifact.sources.every(path => typeof path === 'string') ||
                  (artifact.status !== 'ready' && artifact.status !== 'failed') ||
                  (artifact.status === 'ready' && (typeof artifact.svg !== 'string' || !artifact.svg.trim() ||
                    !Array.isArray(artifact.refs) || !artifact.refs.length)) ||
                  (artifact.status === 'failed' && artifact.svg !== undefined) ||
                  (artifact.refs !== undefined && (artifact.diff_digest !== item.evidence.slice(5) ||
                    !Array.isArray(artifact.refs) || artifact.refs.length > 24 ||
                    !artifact.refs.every(ref => ref && typeof ref.path === 'string' &&
                      Number.isSafeInteger(ref.line) && ref.line > 0 && ref.line <= 6001 &&
                      (ref.side === 'before' || ref.side === 'after')))))) {
                return <IntegrationPreview name="Drawit" job={job} />;
              }
              const drawitImageSource = (artifact: DirectArtifact): string | undefined => {
                if (artifact.status !== 'ready' || typeof artifact.svg !== 'string' || !artifact.svg.trim()) return;
                try {
                  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(artifact.svg)}`;
                } catch {
                  // A malformed Unicode sequence cannot be encoded as an image URI.
                  return;
                }
              };
              const image = artifact ? drawitImageSource(artifact) : undefined;
              const history = Array.isArray(job.drawit) ? job.drawit.filter(previous =>
                previous && Number.isSafeInteger(previous.revision) && Number.isSafeInteger(previous.attempt) &&
                (previous.revision < job.revision ||
                  (previous.revision === job.revision && previous.attempt < job.attempt)) &&
                hash(previous.candidate) && previous.reviewer === 'saarang-reviewer' &&
                (previous.status === 'ready' || previous.status === 'failed')) : [];
              return <section className="work-preview">
                <h3>Drawit review diagrams</h3>
                <section aria-label="Current review diagrams">
                  <h4>Current · Revision {item.revision} · Attempt {item.attempt}</h4>
                  <article className="work-body" style={{ overflowWrap: 'anywhere' }}>
                    <p>Reviewer · {item.reviewer}</p>
                    <p>Candidate digest · <code>{item.candidate}</code></p>
                    <p role="status">
                      {item.status === 'pending' ? 'Awaiting QA.' : 'QA recorded, build interrupted.'}{' '}
                      {item.status === 'pending' && interrupted && 'Build interrupted. '}
                      No final evidence. No downstream approval.
                    </p>
                    {artifact && <div className="direct-drawit-interrupted">
                      <p>Evidence · <code>{artifact.evidence}</code></p>
                      <p>Artifact digest · <code>{artifact.digest}</code></p>
                      <p>Recorded · {formatTimestamp(artifact.created)}</p>
                      {artifact.status === 'failed' ? <p role="status">
                        <strong>Diagram generation failed.</strong>{' '}
                        {typeof artifact.reason === 'string' && artifact.reason.trim()
                          ? artifact.reason.slice(0, 1000) : 'Diagram unavailable.'}
                      </p> : image ? <img
                        src={image}
                        alt={`Drawit review diagram for revision ${item.revision}, attempt ${item.attempt}`}
                        style={{ maxWidth: '100%', height: 'auto' }}
                      /> : <p role="status">Diagram unavailable. No usable SVG was recorded.</p>}
                      <h5>Sources</h5>
                      {artifact.sources.length > 0
                        ? <ul>{artifact.sources.map((path, index) => <li key={index}><code>{path}</code></li>)}</ul>
                        : <p>No source files recorded.</p>}
                      {artifact.refs && artifact.refs.length > 0 && <>
                        <h5>Source references</h5>
                        <ul>{artifact.refs.map((ref, index) => (
                          <li key={index}><code>{ref.path}:{ref.line}</code> · {ref.side}</li>
                        ))}</ul>
                      </>}
                    </div>}
                  </article>
                </section>
                {history.length > 0 && <div className="direct-drawit-history" ref={container => {
                  // IntegrationPreview always includes an empty current section for historical records.
                  const placeholder = container?.querySelector<HTMLElement>(
                    ':scope > .work-preview > [aria-label="Current review diagrams"]',
                  );
                  if (placeholder) placeholder.hidden = true;
                }}>
                  <IntegrationPreview name="Drawit" job={{ ...job, drawit: history }} />
                </div>}
              </section>;
            }
            type PreviewArtifact = NonNullable<JobRecord['drawit']>[number];
            type Artifact = Omit<PreviewArtifact, 'status'> & {
              task: string;
              review_id: number;
              evidence: string;
              status: PreviewArtifact['status'] | 'pending';
            };
            type Task = { task: string; current: Artifact | null; history: Artifact[] | null };
            const isPreview = (item: Artifact): item is Artifact & PreviewArtifact =>
              item.status === 'ready' || item.status === 'failed';
            const nonempty = (value: unknown): value is string =>
              typeof value === 'string' && !!value.trim();
            const run: DashboardRun & { drawit?: { tasks?: (Task | null)[] | null } | null } = runData;
            const tasks = nonempty(run.run_id) && run.job_id === job.id &&
              nonempty(run.ticket) && run.ticket === job.ticket &&
              nonempty(run.repository) && run.repository === job.repository &&
              Number.isSafeInteger(run.revision) && run.revision === job.revision && Array.isArray(run.drawit?.tasks)
              ? run.drawit.tasks.filter((item): item is Task => typeof item?.task === 'string' && !!item.task.trim())
              : [];
            if (!tasks.length) {
              return <IntegrationPreview name="Drawit" job={{ ...job, evidence: null, drawit: [] }} />;
            }
            return tasks.map(({ task, current, history }) => {
              const matches = (item: Artifact | null): item is Artifact =>
                !!item && item.run_id === run.run_id && item.revision === run.revision && item.task === task &&
                Number.isSafeInteger(item.attempt) && item.attempt >= 0 && Number.isFinite(item.created) &&
                nonempty(item.candidate) && nonempty(item.reviewer) &&
                Number.isSafeInteger(item.review_id) && item.review_id > 0 &&
                item.evidence === `review:${item.review_id}` &&
                (item.status === 'pending' || isPreview(item));
              const artifact = matches(current) ? current : null;
              const previous = Array.isArray(history) ? history.filter(matches) : [];
              const completed = previous.filter(isPreview);
              const pending = previous.filter(item => item.status === 'pending');
              const pendingReview = (item: Artifact, label: string) => (
                <article className="work-body" key={item.review_id} style={{ overflowWrap: 'anywhere' }}>
                  <h4>{label} · Revision {item.revision} · Attempt {item.attempt}</h4>
                  <p>Reviewer · {item.reviewer}</p>
                  <p>Candidate digest · <code>{item.candidate}</code></p>
                  <p role="status">Diagram validation pending.</p>
                </article>
              );
              const previewJob: JobRecord = {
                ...job,
                attempt: artifact?.attempt ?? job.attempt,
                evidence: artifact ? { candidate: artifact.candidate } : null,
                drawit: artifact && isPreview(artifact) ? [artifact] : [],
              };
              return <section key={`${run.run_id}-${task}`} data-drawit-task={task}>
                <h3>{task}</h3>
                {artifact?.status === 'pending' ? (
                  <section className="work-preview">
                    <h3>Drawit review diagrams</h3>
                    <section aria-label="Current review diagrams">
                      <h4>Current · Revision {artifact.revision} · Attempt {artifact.attempt}</h4>
                      {pendingReview(artifact, 'Latest review')}
                    </section>
                  </section>
                ) : <IntegrationPreview name="Drawit" job={previewJob} />}
                {completed.length > 0 && (
                  <div className="planner-drawit-history">
                    {/* Keep historical reviews historical even when their candidate and attempt recur. */}
                    <style>{`.planner-drawit-history > .work-preview > h3,
                      .planner-drawit-history > .work-preview > [aria-label="Current review diagrams"] {
                        display: none;
                      }`}</style>
                    <IntegrationPreview name="Drawit" job={{ ...job, evidence: null, drawit: completed }} />
                  </div>
                )}
                {pending.length > 0 && (
                  <section className="work-preview" aria-label="Previous pending reviews">
                    <h3>{completed.length ? 'Pending history' : 'History'}</h3>
                    {pending.map(item => pendingReview(item, 'Previous review'))}
                  </section>
                )}
              </section>;
            });
          })()}

          {activeTab === 'Checklist' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              <div className="saarang-header-row">
                <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <Heading level={3}>6-Agent ADLC Sign-Off & Deterministic Verification</Heading>
                  <StatusBadge
                    status={testerStatus || 'pending'}
                    label={`${checkSummary.passed}/${checkSummary.total} deterministic checks passed`}
                  />
                </div>
                <div className="saarang-toolbar-group">
                  {matrix && (
                    <Button
                      label="Copy Markdown"
                      size="sm"
                      variant="secondary"
                      onClick={handleCopyMarkdown}
                    />
                  )}
                  <Button
                    label={
                      matrix?.rows.every((r) => expanded[r.id] === false)
                        ? 'Expand all'
                        : 'Collapse all'
                    }
                    size="sm"
                    variant="ghost"
                    onClick={() => {
                      if (!matrix) return;
                      const allCollapsed = matrix.rows.every((r) => expanded[r.id] === false);
                      const next: Record<string, boolean> = {};
                      for (const r of matrix.rows) next[r.id] = allCollapsed;
                      setExpanded(next);
                    }}
                  />
                </div>
              </div>

              {/* Interactive clickable 6-Stage ADLC Pipeline Stepper */}
              <div className="adlc-stepper" role="group" aria-label="Filter matrix by ADLC agent stage">
                {allAgents.map((agentKey) => {
                  const meta = getStageMeta(agentKey);
                  const cfg = data.agent_config?.[meta.roleKey];
                  const stageObj = runData?.stages?.find((s) => s.name === agentKey);
                  const st = stageObj?.status || 'pending';
                  const isFocused = focusedStage === agentKey;
                  return (
                    <button
                      key={agentKey}
                      type="button"
                      className={`adlc-step-card st-${st}${isFocused ? ' is-focused' : ''}`}
                      onClick={() => setFocusedStage((prev) => (prev === agentKey ? null : agentKey))}
                      title={`Click to ${isFocused ? 'show all 6 stages' : `focus ${meta.label}`}: ${meta.summary}`}
                    >
                      <div className="adlc-step-top">
                        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                          <StageDot status={st} label={`${meta.label} ${st}`} />
                          <strong>{meta.label}</strong>
                        </span>
                        <span
                          className={`gate-pill gate-pill--${
                            meta.gateKind === 'Deterministic'
                              ? 'det'
                              : meta.gateKind === 'Human Gate'
                                ? 'human'
                                : 'agent'
                          }`}
                        >
                          {meta.gateKind}
                        </span>
                      </div>
                      <div className="adlc-step-meta">
                        <span>{formatAdlcState(st)}</span>
                        {cfg && (
                          <span className="agent-strip-model">
                            {cfg.provider}/{cfg.model}
                          </span>
                        )}
                      </div>
                    </button>
                  );
                })}
              </div>

              {/* Matrix Filter Bar */}
              <div className="saarang-toolbar">
                <SegmentedControl
                  label="Filter checklist rows"
                  size="sm"
                  value={matrixFilter}
                  onChange={(v) => setMatrixFilter(v as 'all' | 'attention' | 'deterministic')}
                >
                  <SegmentedControlItem value="all" label="All checks" />
                  <SegmentedControlItem value="deterministic" label="Deterministic only" />
                  <SegmentedControlItem value="attention" label="Failed / Pending" />
                </SegmentedControl>
                <div className="saarang-toolbar-group">
                  {focusedStage && (
                    <Button
                      label={`Showing ${getStageMeta(focusedStage).label} · Show all 6 agents`}
                      size="sm"
                      variant="secondary"
                      onClick={() => setFocusedStage(null)}
                    />
                  )}
                  <Text color="secondary" size="sm">
                    Click any stage card above to isolate its column · Esc returns to Pipelines
                  </Text>
                </div>
              </div>

              {/* Full-width Excel-style 6-Agent Sign-off Matrix */}
              {matrix && filteredMatrixRows.length > 0 ? (
                <div className="checklist-matrix-wrap">
                  <table className="checklist-matrix-table">
                    <thead>
                      <tr>
                        <th rowSpan={2} className="matrix-sticky-col">
                          Requirement / Deterministic Check
                        </th>
                        {visibleAgents.map((agent) => {
                          const meta = getStageMeta(agent);
                          return (
                            <th key={agent} colSpan={2}>
                              <div className="matrix-agent-th">
                                <span>{meta.label}</span>
                                <span
                                  className={`gate-pill gate-pill--${
                                    meta.gateKind === 'Deterministic'
                                      ? 'det'
                                      : meta.gateKind === 'Human Gate'
                                        ? 'human'
                                        : 'agent'
                                  }`}
                                >
                                  {meta.gateKind}
                                </span>
                              </div>
                            </th>
                          );
                        })}
                      </tr>
                      <tr>
                        {visibleAgents.map((agent) => (
                          <FragmentCells key={agent} />
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {filteredMatrixRows.map((row) => {
                        const isOpen = expanded[row.id] ?? true;
                        const hasChildren = (row.children || []).length > 0;
                        return (
                          <MatrixRowGroup
                            key={row.id}
                            row={row}
                            agents={visibleAgents}
                            isOpen={isOpen}
                            hasChildren={hasChildren}
                            onToggle={() =>
                              setExpanded((prev) => ({ ...prev, [row.id]: !isOpen }))
                            }
                          />
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              ) : (
                <EmptyState
                  title={
                    loadingRun
                      ? 'Loading 6-agent sign-off checklist…'
                      : matrix && matrix.rows.length > 0
                        ? 'No checks match the active filter'
                        : 'Checklist not generated yet'
                  }
                  description={
                    loadingRun
                      ? 'Fetching deterministic checks and agent evidence.'
                      : matrix && matrix.rows.length > 0
                        ? 'Switch back to All checks to inspect every requirement and deterministic verification case.'
                        : 'Start the Execution Engine or wait for Architect to generate deterministic acceptance checks.'
                  }
                />
              )}

              {runData?.agent_work && runData.agent_work.length > 0 && (
                <details>
                  <summary style={{ cursor: 'pointer', fontWeight: 600, fontSize: 13 }}>
                    Agent execution trace ({runData.agent_work.length} steps)
                  </summary>
                  <div className="timeline" style={{ marginTop: 10 }}>
                    {runData.agent_work.map((step, i) => (
                      <div key={i} className="timeline-row">
                        <span>
                          <strong>{getStageMeta(step.stage || step.agent || 'Planner').label}</strong> · {step.kind} ({step.status})
                        </span>
                        <Text color="secondary" size="sm">
                          {formatTimestamp(step.timestamp)}
                        </Text>
                      </div>
                    ))}
                  </div>
                </details>
              )}

              {liveLogs.length > 0 && (
                <details open>
                  <summary style={{ cursor: 'pointer', fontWeight: 600, fontSize: 13 }}>
                    Live SSE Stage Console ({liveLogs.length})
                  </summary>
                  <pre className="saarang-pre" style={{ marginTop: 8, maxHeight: 180 }}>
                    {liveLogs
                      .slice(0, 25)
                      .map((l) => `[${l.ts}] [${l.stage}] ${l.message}`)
                      .join('\n')}
                  </pre>
                </details>
              )}
            </div>
          )}

          {activeTab === 'Timeline' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              {plannerTrace.length > 0 && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <Heading level={3}>Architect & pipeline trace</Heading>
                  <div className="timeline">
                    {plannerTrace.map((item) => (
                      <div
                        key={String(item.id)}
                        className="timeline-row"
                        data-trace-id={String(item.id)}
                        data-run-id={item.run_id || ''}
                      >
                        {[
                          formatTimestamp(item.timestamp),
                          item.stage,
                          item.task_id,
                          item.attempt ? `Attempt ${item.attempt}` : null,
                          item.status,
                        ]
                          .filter(Boolean)
                          .join('  ·  ')}
                      </div>
                    ))}
                  </div>
                </div>
              )}
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <Heading level={3}>Lifecycle event journal ({jobEvents.length})</Heading>
                {jobEvents.length === 0 ? (
                  <EmptyState title="No lifecycle events yet" />
                ) : (
                  <div className="timeline">
                    {jobEvents.map((ev) => (
                      <div
                        key={ev.id}
                        className="timeline-row"
                        data-event-id={ev.id}
                        data-kind={ev.kind}
                        data-run-id={ev.run_id}
                      >
                        <span>
                          <strong>{ev.stage}</strong> · {formatAdlcState(ev.kind)} ({ev.status}) · r{ev.revision}
                        </span>
                        <Text color="secondary" size="sm">
                          {formatTimestamp(ev.created)}
                        </Text>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}

          {activeTab === 'Diff' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              <div className="saarang-header-row">
                <Heading level={3}>Candidate code diff</Heading>
                <div className="saarang-toolbar-group">
                  {diffFiles.length > 0 && (
                    <Button label="Copy patch" size="sm" variant="secondary" onClick={handleCopyPatch} />
                  )}
                  <SegmentedControl
                    label="Diff view mode"
                    size="sm"
                    value={diffMode}
                    onChange={(v) => setDiffMode(v as 'unified' | 'split')}
                  >
                    <SegmentedControlItem value="unified" label="Unified" />
                    <SegmentedControlItem value="split" label="Split" />
                  </SegmentedControl>
                </div>
              </div>
              {diffFiles.length > 1 && (
                <div className="saarang-quick-chips">
                  <Button
                    label={`All files (${diffFiles.length})`}
                    size="sm"
                    variant={selectedDiffPath === null ? 'primary' : 'secondary'}
                    onClick={() => setSelectedDiffPath(null)}
                  />
                  {diffFiles.map((f, idx) => {
                    const filePath = f.path || `file-${idx + 1}.diff`;
                    const stats = countDiffLines(f.patch);
                    return (
                      <Button
                        key={filePath}
                        label={`${filePath} (+${stats.add}/-${stats.del})`}
                        size="sm"
                        variant={selectedDiffPath === filePath ? 'primary' : 'secondary'}
                        onClick={() => setSelectedDiffPath(filePath)}
                      />
                    );
                  })}
                </div>
              )}
              {visibleDiffFiles.length === 0 ? (
                <EmptyState
                  title="No candidate diff recorded yet"
                  description="Once Implementer produces a candidate patch in the sandbox, a syntax-highlighted Unified/Split diff appears here."
                />
              ) : (
                <>
                  {visibleDiffFiles.map((file, idx) => (
                    <CodeDiff
                      key={file.path || idx}
                      source={{ patch: file.patch, path: file.path }}
                      viewMode={diffMode}
                      hasLineNumbers
                      inlineHighlight="word"
                    />
                  ))}
                  <Card padding={3} elevation="none">
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                      <Text size="sm"><strong>Add inline code-review comment</strong></Text>
                      <div className="saarang-toolbar-group">
                        <input
                          aria-label="Comment file"
                          className="saarang-search-input"
                          placeholder={diffFiles[0]?.path || 'path/to/file.py'}
                          value={diffCommentFile}
                          onChange={(e) => setDiffCommentFile(e.target.value)}
                        />
                        <input
                          aria-label="Comment line"
                          className="saarang-search-input"
                          style={{ width: 90 }}
                          type="number"
                          min={1}
                          value={diffCommentLine}
                          onChange={(e) => setDiffCommentLine(e.target.value)}
                        />
                        <input
                          aria-label="Review comment"
                          className="saarang-search-input"
                          style={{ flex: 1, minWidth: 240 }}
                          placeholder="Request a line-specific fix for Implementer…"
                          value={diffCommentBody}
                          onChange={(e) => setDiffCommentBody(e.target.value)}
                        />
                        <Button
                          label="Add comment"
                          size="sm"
                          variant="primary"
                          isLoading={busyAction === 'diff_comment'}
                          onClick={handleDiffCommentSubmit}
                        />
                      </div>
                    </div>
                  </Card>
                </>
              )}
            </div>
          )}

          {activeTab === 'Evidence' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              <MetadataList columns="multi" title="Deterministic verification evidence">
                <MetadataListItem label="Outcome">
                  {testerStatus === 'passed' ? 'All deterministic checks passed' : formatAdlcState(testerStatus || 'pending')}
                </MetadataListItem>
                <MetadataListItem label="Candidate digest">{job.evidence?.candidate || '—'}</MetadataListItem>
                <MetadataListItem label="Code Reviewer note">{job.evidence?.review || '—'}</MetadataListItem>
                <MetadataListItem label="Test command">{job.plan?.test_command || 'Sandboxed suite'}</MetadataListItem>
              </MetadataList>
              {job.evidence ? (
                <pre className="saarang-pre">{JSON.stringify(job.evidence, null, 2)}</pre>
              ) : (
                <EmptyState
                  title="No deterministic verification evidence yet"
                  description="Cryptographic digest, before/after check outcomes, and sandbox exit codes appear once QA Verifier executes."
                />
              )}
            </div>
          )}

          {activeTab === 'History' && (
            <div className="timeline">
              {jobEvents.length === 0 ? (
                <EmptyState title="No audit history recorded" />
              ) : (
                jobEvents.map((ev) => (
                  <div key={ev.id} className="timeline-row">
                    <span>
                      <strong>#{ev.id}</strong> · {formatAdlcState(ev.kind)} · {ev.stage}/{ev.status}
                    </span>
                    <Text color="secondary" size="sm">{formatTimestamp(ev.created)}</Text>
                  </div>
                ))
              )}
            </div>
          )}

          {activeTab === 'Dependency graph' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              <Heading level={3}>Repository dependency graph</Heading>
              {graphData && graphData.availability === 'available' ? (
                <pre className="saarang-pre">{JSON.stringify(graphData, null, 2)}</pre>
              ) : (
                <EmptyState
                  title="Dependency graph unavailable in Local Sandbox mode"
                  description="Connect a Git repository with Graphify enabled to inspect live module dependency topology."
                />
              )}
            </div>
          )}
        </div>
      </Card>
    </div>
  );
}

function FragmentCells() {
  return (
    <>
      <th>Status</th>
      <th>Evidence / Note</th>
    </>
  );
}

function MatrixRowGroup({
  row,
  agents,
  isOpen,
  hasChildren,
  onToggle,
}: {
  row: ChecklistMatrix['rows'][number];
  agents: string[];
  isOpen: boolean;
  hasChildren: boolean;
  onToggle: () => void;
}) {
  const parentKind = classifyCheckRow(row.id, row.label, false);
  return (
    <>
      <tr className="matrix-parent-row">
        <td className="matrix-sticky-col">
          <div className="matrix-item-wrap">
            {hasChildren ? (
              <button
                type="button"
                className="matrix-toggle-btn"
                aria-expanded={isOpen}
                aria-label={`${isOpen ? 'Collapse' : 'Expand'} ${row.id}`}
                onClick={onToggle}
              >
                {isOpen ? '▾' : '▸'}
              </button>
            ) : (
              <span className="matrix-toggle-btn" aria-hidden="true">•</span>
            )}
            <div className="matrix-item-label" title={`${row.id} ${row.label}`}>
              <span className="matrix-item-id">{row.id}</span>
              {row.label}
              <span
                className={`check-kind-pill check-kind-pill--${
                  parentKind === 'Deterministic' ? 'det' : parentKind === 'Policy Gate' ? 'policy' : 'spec'
                }`}
              >
                {parentKind}
              </span>
            </div>
          </div>
        </td>
        {agents.map((agent) => {
          const cell = row.cells[agent] || { status: 'pending', comment: 'Not started yet' };
          return <CellPair key={agent} status={cell.status} comment={cell.comment} />;
        })}
      </tr>
      {isOpen &&
        (row.children || []).map((child) => {
          const childKind = classifyCheckRow(child.id, child.label, true);
          return (
            <tr key={child.id} className="matrix-child-row">
              <td className="matrix-sticky-col">
                <div className="matrix-item-wrap matrix-child-indent">
                  <div className="matrix-item-label" title={`${child.id} ${child.label}`}>
                    <span className="matrix-item-id">{child.id}</span>
                    {child.label}
                    <span
                      className={`check-kind-pill check-kind-pill--${
                        childKind === 'Deterministic' ? 'det' : 'policy'
                      }`}
                    >
                      {childKind}
                    </span>
                  </div>
                </div>
              </td>
              {agents.map((agent) => {
                const cell = child.cells[agent] || { status: 'pending', comment: 'Not started yet' };
                return <CellPair key={agent} status={cell.status} comment={cell.comment} />;
              })}
            </tr>
          );
        })}
    </>
  );
}

function CellPair({ status, comment }: { status: string; comment: string }) {
  return (
    <>
      <td className="matrix-status-cell">
        <StatusBadge status={status} />
      </td>
      <td className="matrix-comment-cell">{comment}</td>
    </>
  );
}
