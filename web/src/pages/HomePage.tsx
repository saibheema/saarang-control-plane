import { useState } from 'react';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { Heading } from '@astryxdesign/core/Heading';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { Badge } from '@astryxdesign/core/Badge';
import { ADLC_STAGES } from '../adlc';
import type { SnapshotData } from '../types';

const QUICK_PROMPTS = [
  'Normalize label canonicalization by trimming Unicode whitespace and folding case',
  'Add Prometheus latency histograms and structured request-ID correlation',
  'Harden cursor pagination with strict bounds and negative-limit validation',
];

export function HomePage({
  data,
  onCreateJob,
  onCreateStory,
  onNavigate,
}: {
  data: SnapshotData;
  onCreateJob: (task: string, executor: string) => Promise<void>;
  onCreateStory: (title: string, description: string) => Promise<void>;
  onNavigate: (page: 'Pipelines' | 'Runs' | 'Linear') => void;
}) {
  const [task, setTask] = useState('');
  const [executor, setExecutor] = useState('local');
  const [storyTitle, setStoryTitle] = useState('');
  const [storyDesc, setStoryDesc] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const isStoryMode = Boolean(data.factory || data.planner_scope);
  const sampleTask = data.sample || QUICK_PROMPTS[0];

  async function submitJob() {
    const trimmed = task.trim();
    if (!trimmed || submitting) return;
    setSubmitting(true);
    try {
      await onCreateJob(trimmed, executor);
      setTask('');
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
          <Badge variant="info" label="4-Eyes + Sandbox" />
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
          <Badge variant="info" label={data.repository ? data.repository : 'Local Sandbox'} />
        </div>
        <Text color="secondary">
          Define a requirement and run it through Architect, Plan Gate, Implementer, Code Reviewer, Deterministic QA Verifier, and Release.
        </Text>
      </div>

      <Card padding={5} elevation="low">
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div>
            <label
              htmlFor="home-task-input"
              style={{ display: 'block', fontSize: 13, fontWeight: 600, marginBottom: 6 }}
            >
              Requirement / engineering task
            </label>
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
              placeholder="Describe the feature, defect fix, or hardening change to deliver"
              rows={4}
            />
          </div>

          <div className="saarang-toolbar">
            <div className="saarang-toolbar-group">
              <Text color="secondary" size="sm">
                {data.repository ? `Repository · ${data.repository}` : 'Workspace · Local Sandbox'}
              </Text>
              <select
                aria-label="Execution"
                className="saarang-select"
                value={executor}
                onChange={(e) => setExecutor(e.target.value)}
              >
                <option value="local">Local worker</option>
                {data.cloud_enabled && <option value="cloud">Cloud worker</option>}
              </select>
            </div>
            <div className="saarang-toolbar-group">
              <Text color="secondary" size="sm">⌘Enter to launch</Text>
              <Button
                label="Use sample task"
                variant="secondary"
                onClick={() => setTask(sampleTask)}
              />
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
