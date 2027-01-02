import { Badge } from '@astryxdesign/core/Badge';
import { Card } from '@astryxdesign/core/Card';
import { EmptyState } from '@astryxdesign/core/EmptyState';
import { Heading } from '@astryxdesign/core/Heading';
import { MetadataList, MetadataListItem } from '@astryxdesign/core/MetadataList';
import { Tab, TabList } from '@astryxdesign/core/TabList';
import { Text } from '@astryxdesign/core/Text';
import { formatTimestamp } from '../api';
import { StageDot, StatusBadge } from '../components/StatusBadge';
import type { SnapshotData, SystemTabId } from '../types';

export function SystemPage({
  data,
  activeTab,
  onTabChange,
}: {
  data: SnapshotData;
  activeTab: SystemTabId;
  onTabChange: (tab: SystemTabId) => void;
}) {
  const preflight = Object.values(data.preflight || {});
  const agentConfig = data.agent_config || {};

  const spendJobs = data.jobs
    .filter((j) => j.evidence?.usage)
    .map((j) => ({
      job: j.id,
      task: j.task,
      input: j.evidence?.usage?.input_tokens || 0,
      output: j.evidence?.usage?.output_tokens || 0,
      cost: j.evidence?.cost,
    }));

  return (
    <div className="saarang-page">
      <div className="saarang-header-row">
        <div>
          <Heading level={2}>System</Heading>
          <Text color="secondary" size="sm">
            Runtime readiness, model preflight checks, token spend, and audit activity log.
          </Text>
        </div>
      </div>

      <Card padding={4} elevation="none">
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          <TabList
            value={activeTab}
            onChange={(val) => onTabChange(val as SystemTabId)}
            hasDivider
          >
            <Tab value="Health" label="Health" />
            <Tab value="Spend" label="Spend" />
            <Tab value="Activity" label="Activity" />
          </TabList>

          {activeTab === 'Health' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
              <MetadataList columns="multi" title="Control Plane Runtime">
                <MetadataListItem label="Operator">
                  {data.principal
                    ? `${data.principal.subject} (${data.principal.role}${data.principal.auth_method ? ` via ${data.principal.auth_method}` : ''})`
                    : 'Local operator'}
                </MetadataListItem>
                <MetadataListItem label="Execution Engine">
                  {data.runner === false ? 'Unavailable' : `Ready · ${data.mode === 'on' ? 'Active' : data.mode === 'pause' ? 'Paused' : 'Idle'}`}
                </MetadataListItem>
                <MetadataListItem label="Workspace">
                  {data.repository || 'Local Sandbox · SQLite Store'}
                </MetadataListItem>
                <MetadataListItem label="Active providers">
                  {Object.entries(agentConfig)
                    .map(([role, cfg]) => `${role}: ${cfg.provider}/${cfg.model}`)
                    .join(' · ') || data.coding_provider || 'copilot'}
                </MetadataListItem>
              </MetadataList>

              <div className="saarang-meta-grid">
                {preflight.map((item) => (
                  <Card key={item.role} padding={3} elevation="none">
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                      <div className="saarang-header-row">
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                          <StageDot status={item.ok ? 'passed' : 'failed'} label={item.role} />
                          <strong style={{ textTransform: 'capitalize' }}>{item.role}</strong>
                        </div>
                        <StatusBadge
                          status={item.ok ? 'passed' : 'failed'}
                          label={item.ok ? 'ready' : 'error'}
                        />
                      </div>
                      <Text color="secondary" size="sm">
                        {item.provider} / {item.model}
                      </Text>
                      {item.detail && <Text color="secondary" size="sm">{item.detail}</Text>}
                    </div>
                  </Card>
                ))}
              </div>
            </div>
          )}

          {activeTab === 'Spend' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              {spendJobs.length === 0 ? (
                <EmptyState
                  title="No token usage recorded yet"
                  description="Run a repository job to track input/output tokens and estimated USD spend."
                />
              ) : (
                <div className="timeline">
                  {spendJobs.map((row) => (
                    <div key={row.job} className="timeline-row">
                      <span>
                        {`Job ${row.job} · ${row.input} input tokens · ${row.output} output tokens · ${
                          typeof row.cost === 'number' ? `$${row.cost.toFixed(4)}` : 'Unpriced'
                        }`}
                      </span>
                      <Badge variant="neutral" label={row.task.slice(0, 48)} />
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {activeTab === 'Activity' && (
            <div className="timeline">
              {data.events.length === 0 ? (
                <EmptyState title="No activity events recorded" />
              ) : (
                data.events.slice(0, 120).map((ev) => (
                  <div key={ev.id} className="timeline-row">
                    <span>
                      <strong>{ev.job ? `Run #${ev.job}` : 'Platform'}</strong> ·{' '}
                      {ev.kind === 'draft' ? 'Draft recorded' : `${ev.stage} · ${ev.kind}`} ({ev.status})
                    </span>
                    <Text color="secondary" size="sm">
                      {formatTimestamp(ev.created)}
                    </Text>
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      </Card>
    </div>
  );
}
