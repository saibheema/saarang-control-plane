import { useEffect, useMemo, useState } from 'react';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { Heading } from '@astryxdesign/core/Heading';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { Badge } from '@astryxdesign/core/Badge';
import { ADLC_STAGES } from '../adlc';
import { apiRequest } from '../api';
import type { SnapshotData } from '../types';

const QUICK_PROMPTS = [
  'Normalize label canonicalization by trimming Unicode whitespace and folding case',
  'Add Prometheus latency histograms and structured request-ID correlation',
  'Harden JWT auth verification with bounded JWKS cache TTL and expiry checks',
];

function previewTier(text: string): { tier: string; label: string; skills: string[] } {
  const lower = text.toLowerCase();
  const skills: string[] = [];
  if (/\b(ui|react|css|button|dashboard|browser|playwright)\b/.test(lower)) skills.push('ui_testing');
  if (/\b(auth|jwt|oauth|rbac|secret|cve|security|token|sql)\b/.test(lower)) skills.push('cve_security');
  if (/\b(api|endpoint|rest|webhook|sse|http)\b/.test(lower)) skills.push('api_contract');
  if (/\b(docker|env|metrics|health|ci|runtime)\b/.test(lower)) skills.push('runtime_inspection');
  if (/\b(auth|jwt|rbac|secret|cve|security|migration|schema|payment)\b/.test(lower)) {
    return { tier: 'T2', label: 'High-Risk · 4-Eyes Gate', skills: skills.length ? skills : ['cve_security'] };
  }
  if (/\b(across|multi-repo|end-to-end|parallel|epic|migrate all)\b/.test(lower)) {
    return { tier: 'T3', label: 'Parallel Fan-Out (up to 3)', skills };
  }
  if (/\b(typo|readme|docstring|comment|docs|formatting)\b/.test(lower)) {
    return { tier: 'T0', label: 'Fast-Track · Deterministic QA', skills };
  }
  return { tier: 'T1', label: 'Standard 6-Stage ADLC', skills };
}

export interface CreateRunOptions {
  task: string;
  executor: string;
  repository?: string;
  branch?: string;
  tier?: string;
  directions?: string;
}

export function HomePage({
  data,
  defaultRepository,
  onCreateJob,
  onCreateStory,
  onRefresh,
  onNavigate,
}: {
  data: SnapshotData;
  defaultRepository?: string;
  onCreateJob: (opts: CreateRunOptions) => Promise<void>;
  onCreateStory: (title: string, description: string) => Promise<void>;
  onRefresh: () => void;
  onNavigate: (page: 'Pipelines' | 'Runs' | 'Linear') => void;
}) {
  const [task, setTask] = useState('');
  const [directions, setDirections] = useState('');
  const [executor, setExecutor] = useState('local');
  const [targetRepo, setTargetRepo] = useState(defaultRepository || data.repository || '');
  const [branchOverride, setBranchOverride] = useState('');
  const [explicitTier, setExplicitTier] = useState('');
  const [connectOpen, setConnectOpen] = useState(false);
  const [newOrg, setNewOrg] = useState('');
  const [newDiv, setNewDiv] = useState('');
  const [newProj, setNewProj] = useState('');
  const [newRepo, setNewRepo] = useState('');
  const [connectError, setConnectError] = useState<string | null>(null);
  const [storyTitle, setStoryTitle] = useState('');
  const [storyDesc, setStoryDesc] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const isStoryMode = Boolean(data.factory || data.planner_scope);
  const sampleTask = data.sample || QUICK_PROMPTS[0];
  const workspaces = data.workspaces || [];
  const selected = workspaces.find((ws) => ws.repository.toLowerCase() === targetRepo.toLowerCase());
  const targetBranch = branchOverride || selected?.default_branch || 'main';
  const indexedCount = workspaces.filter((ws) => ws.graphify).length;
  const tierPreview = useMemo(() => previewTier(task), [task]);

  useEffect(() => {
    setTargetRepo(defaultRepository || data.repository || '');
    setBranchOverride('');
  }, [defaultRepository, data.repository]);

  async function handleConnectRepo() {
    if (!newRepo.trim()) return;
    setConnectError(null);
    try {
      await apiRequest('/workspaces', {
        body: {
          org: newOrg.trim() || undefined,
          division: newDiv.trim() || undefined,
          project: newProj.trim() || undefined,
          repository: newRepo.trim(),
          default_branch: targetBranch || 'main',
        },
      });
      setTargetRepo(newRepo.trim());
      setNewOrg('');
      setNewDiv('');
      setNewProj('');
      setNewRepo('');
      setConnectOpen(false);
      onRefresh();
    } catch (err) {
      setConnectError(err instanceof Error ? err.message : 'Failed to connect repository');
    }
  }

  async function submitJob() {
    const trimmed = task.trim();
    if (!trimmed || submitting) return;
    setSubmitting(true);
    try {
      await onCreateJob({
        task: trimmed,
        executor,
        repository: targetRepo || undefined,
        branch: targetBranch.trim() || 'main',
        tier: explicitTier || undefined,
        directions: directions.trim() || undefined,
      });
      setTask('');
      setDirections('');
    } finally {
      setSubmitting(false);
    }
  }

  async function submitStory() {
    if (!storyTitle.trim() || !storyDesc.trim() || submitting) return;
    setSubmitting(true);
    try {
      await onCreateStory(storyTitle.trim(), storyDesc.trim());
      setStoryTitle('');
      setStoryDesc('');
    } finally {
      setSubmitting(false);
    }
  }

  const pipelineOverview = (
    <Card padding={4} elevation="none">
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div className="saarang-header-row">
          <Text size="sm" color="secondary">
            <strong>6-Stage ADLC Pipeline</strong> · Deterministic checks gate every release
          </Text>
          <Badge variant="info" label="4-Eyes + Blind Docker QA" />
        </div>
        <div className="agent-strip">
          {ADLC_STAGES.map((stage, idx) => (
            <span key={stage.key} className="agent-strip-item">
              <strong>{stage.label}</strong>
              <span
                className={`gate-pill gate-pill--${
                  stage.gateKind === 'Deterministic'
                    ? 'det'
                    : stage.gateKind === 'Human Gate'
                      ? 'human'
                      : 'agent'
                }`}
              >
                {stage.gateKind}
              </span>
              {idx < ADLC_STAGES.length - 1 && (
                <span style={{ color: 'var(--color-text-secondary)', marginLeft: 2 }}>→</span>
              )}
            </span>
          ))}
        </div>
      </div>
    </Card>
  );

  if (isStoryMode) {
    return (
      <div className="saarang-home">
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <Heading level={1}>Start an ADLC pipeline run</Heading>
            <Badge variant="info" label={data.repository ? data.repository : 'ADLC'} />
          </div>
          <Text color="secondary">
            Submit a bounded engineering story for Architect planning, 4-eyes Plan Gate sign-off, sandboxed implementation, independent review, and deterministic QA verification.
          </Text>
        </div>

        <Card padding={5} elevation="low">
          <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <TextInput
              label="Story title"
              value={storyTitle}
              onChange={setStoryTitle}
              placeholder="e.g., Add tamper-evident audit export for pipeline runs"
            />
            <div>
              <label
                htmlFor="story-criteria"
                style={{ display: 'block', fontSize: 13, fontWeight: 600, marginBottom: 6 }}
              >
                Acceptance criteria
              </label>
              <textarea
                id="story-criteria"
                aria-label="Acceptance criteria"
                className="saarang-textarea"
                value={storyDesc}
                onChange={(e) => setStoryDesc(e.target.value)}
                placeholder="Describe observable behavior, deterministic verification cases, and scope boundaries"
                rows={5}
              />
            </div>
            <div className="saarang-toolbar">
              <Text color="secondary" size="sm">
                {data.repository ? `Repository · ${data.repository}` : 'Workspace · Isolated Sandbox'}
              </Text>
              <div className="saarang-toolbar-group">
                <Button label="View pipelines" variant="secondary" onClick={() => onNavigate('Pipelines')} />
                {data.linear_configured && (
                  <Button label="Linear Sync" variant="secondary" onClick={() => onNavigate('Linear')} />
                )}
                <Button
                  label="Create story"
                  variant="primary"
                  isLoading={submitting}
                  isDisabled={!storyTitle.trim() || !storyDesc.trim()}
                  onClick={submitStory}
                />
              </div>
            </div>
          </div>
        </Card>

        {pipelineOverview}
      </div>
    );
  }

  return (
    <div className="saarang-home">
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <Heading level={1}>Start an ADLC pipeline run</Heading>
          <Badge variant="info" label={targetRepo || 'Local Sandbox'} />
        </div>
        <Text color="secondary">
          Pick your target repository, describe the story, and add any upfront directions — Saarang classifies risk tier, runs up to 3 stories in parallel, and gates delivery on deterministic checks.
        </Text>
      </div>

      <Card padding={5} elevation="low">
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          {/* Step 1: Target Repository, Branch & Risk Tier */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <div className="saarang-header-row">
              <Text size="sm"><strong>1. Target Repository & Policy Tier</strong></Text>
              <Button
                label={connectOpen ? 'Close' : '+ Connect repo'}
                size="sm"
                variant="ghost"
                onClick={() => setConnectOpen((v) => !v)}
              />
            </div>

            <div className="saarang-toolbar-group" style={{ flexWrap: 'wrap' }}>
              <select
                aria-label="Target repository"
                className="saarang-select"
                style={{ flex: '1 1 240px' }}
                value={selected?.repository || targetRepo}
                onChange={(e) => {
                  setTargetRepo(e.target.value);
                  setBranchOverride('');
                }}
              >
                <option value="">Local Sandbox (sample task)</option>
                {data.repository && !workspaces.some((ws) => ws.repository.toLowerCase() === data.repository?.toLowerCase()) && (
                  <option value={data.repository}>{data.repository} (default)</option>
                )}
                {workspaces.map((ws) => (
                  <option key={ws.id} value={ws.repository}>
                    {ws.repository}{ws.graphify ? ' · Graphify' : ''}
                  </option>
                ))}
              </select>

              <input
                aria-label="Base branch"
                className="saarang-search-input"
                style={{ width: 120 }}
                value={targetBranch}
                onChange={(e) => setBranchOverride(e.target.value)}
                placeholder="main"
              />

              <select
                aria-label="Risk tier"
                className="saarang-select"
                value={explicitTier}
                onChange={(e) => setExplicitTier(e.target.value)}
              >
                <option value="">Auto tier ({tierPreview.tier})</option>
                <option value="T0">T0 · Fast-Track</option>
                <option value="T1">T1 · Standard (6 stages)</option>
                <option value="T2">T2 · High-Risk (4-Eyes + CVE)</option>
                <option value="T3">T3 · Parallel Fan-Out</option>
              </select>

              {data.cloud_enabled && (
                <select
                  aria-label="Execution"
                  className="saarang-select"
                  value={executor}
                  onChange={(e) => setExecutor(e.target.value)}
                >
                  <option value="local">Local worker</option>
                  <option value="cloud">Cloud worker</option>
                </select>
              )}
            </div>

            {selected?.graphify ? (
              <Text size="sm" color="secondary">
                Graphify · {selected.graphify.commit.slice(0, 12)} · {selected.graphify.nodes.toLocaleString()} nodes ·
                {' '}Indexed {new Date(selected.graphify.indexed_at * 1000).toLocaleString()}
              </Text>
            ) : indexedCount > 0 && (
              <Text size="sm" color="secondary">
                Graphify indexed {indexedCount} {indexedCount === 1 ? 'repository' : 'repositories'}.
              </Text>
            )}
            {selected?.test_command && <Text size="sm" color="secondary">
              Workspace test command · <code>{selected.test_command}</code>
            </Text>}
            {connectOpen && (
              <Card padding={3} elevation="none">
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <Text size="sm" color="secondary">
                    Register a repository under <code>Org → [Division] → [Project] → Repo</code> (Division & Project optional):
                  </Text>
                  <div className="saarang-toolbar-group" style={{ flexWrap: 'wrap' }}>
                    <input
                      aria-label="Organization"
                      className="saarang-search-input"
                      style={{ width: 120 }}
                      placeholder="Org (optional)"
                      value={newOrg}
                      onChange={(e) => setNewOrg(e.target.value)}
                    />
                    <input
                      aria-label="Division"
                      className="saarang-search-input"
                      style={{ width: 130 }}
                      placeholder="Division (optional)"
                      value={newDiv}
                      onChange={(e) => setNewDiv(e.target.value)}
                    />
                    <input
                      aria-label="Project"
                      className="saarang-search-input"
                      style={{ width: 130 }}
                      placeholder="Project (optional)"
                      value={newProj}
                      onChange={(e) => setNewProj(e.target.value)}
                    />
                    <input
                      aria-label="Repository owner/name"
                      className="saarang-search-input"
                      style={{ flex: '1 1 180px' }}
                      placeholder="owner/repo (required)"
                      value={newRepo}
                      onChange={(e) => setNewRepo(e.target.value)}
                    />
                    <Button label="Save repo" size="sm" variant="primary" onClick={handleConnectRepo} />
                  </div>
                  {connectError && <Text size="sm" color="secondary">{connectError}</Text>}
                </div>
              </Card>
            )}
          </div>

          {/* Step 2: Story & Optional Agent Directions */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <div className="saarang-header-row">
              <label
                htmlFor="home-task-input"
                style={{ fontSize: 13, fontWeight: 600 }}
              >
                2. Story / Requirement
              </label>
              {task.trim() && (
                <div className="saarang-toolbar-group">
                  <Badge variant={tierPreview.tier === 'T2' ? 'warning' : 'info'} label={`${explicitTier || tierPreview.tier} · ${tierPreview.label}`} />
                  {Array.from(new Set([...tierPreview.skills, ...(selected?.skills || [])])).map((s) => (
                    <Badge key={s} variant="neutral" label={s} />
                  ))}
                </div>
              )}
            </div>
            <textarea
              id="home-task-input"
              aria-label="Task"
              className="saarang-textarea"
              value={task}
              onChange={(e) => setTask(e.target.value)}
              onKeyDown={(e) => {
                if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
                  e.preventDefault();
                  submitJob();
                }
              }}
              placeholder="Describe the feature, defect fix, or hardening change to deliver…"
              rows={4}
            />

            <div>
              <label
                htmlFor="home-directions-input"
                style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}
              >
                Directions / constraints for agents (optional)
              </label>
              <input
                id="home-directions-input"
                aria-label="Directions for agents"
                className="saarang-search-input"
                style={{ width: '100%' }}
                value={directions}
                onChange={(e) => setDirections(e.target.value)}
                placeholder="e.g., Keep zero new dependencies, reuse existing helpers in saarang/auth.py, add edge-case tests"
              />
            </div>
          </div>

          <div className="saarang-toolbar">
            <div className="saarang-toolbar-group">
              <Button
                label="Use sample task"
                variant="secondary"
                onClick={() => {
                  setTargetRepo('');
                  setBranchOverride('');
                  setTask(sampleTask);
                }}
              />
              <Button label="View pipelines" variant="ghost" onClick={() => onNavigate('Pipelines')} />
            </div>
            <div className="saarang-toolbar-group">
              <Text color="secondary" size="sm">⌘Enter to launch</Text>
              <Button
                label="Create run"
                variant="primary"
                isLoading={submitting}
                isDisabled={!task.trim()}
                onClick={submitJob}
              />
            </div>
          </div>
        </div>
      </Card>

      {pipelineOverview}

      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <Text color="secondary" size="sm">Starter ADLC engineering prompts</Text>
        <div className="saarang-quick-chips">
          {QUICK_PROMPTS.map((prompt) => (
            <Button
              key={prompt}
              label={prompt}
              size="sm"
              variant="ghost"
              onClick={() => setTask(prompt)}
            />
          ))}
        </div>
      </div>
    </div>
  );
}
