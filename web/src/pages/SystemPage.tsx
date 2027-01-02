import { useEffect, useState } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { EmptyState } from '@astryxdesign/core/EmptyState';
import { Heading } from '@astryxdesign/core/Heading';
import { MetadataList, MetadataListItem } from '@astryxdesign/core/MetadataList';
import { Tab, TabList } from '@astryxdesign/core/TabList';
import { Text } from '@astryxdesign/core/Text';
import { apiRequest, formatTimestamp } from '../api';
import { StageDot, StatusBadge } from '../components/StatusBadge';
import type { AnalyticsPayload, PlaybookRule, SnapshotData, SystemTabId } from '../types';

export function SystemPage({
  data,
  activeTab,
  onTabChange,
  onRefresh,
}: {
  data: SnapshotData;
  activeTab: SystemTabId;
  onTabChange: (tab: SystemTabId) => void;
  onRefresh?: () => void;
}) {
  const [analytics, setAnalytics] = useState<AnalyticsPayload | null>(null);
  const [adlcPolicy, setAdlcPolicy] = useState<Record<string, unknown> | null>(null);
  const [twins, setTwins] = useState<Record<string, unknown> | null>(null);
  const [newRuleText, setNewRuleText] = useState('');
  const [newRuleScope, setNewRuleScope] = useState<'org' | 'division' | 'project' | 'repo'>('repo');
  const [newRuleRepo, setNewRuleRepo] = useState(data.repository || '');

  useEffect(() => {
    if (activeTab !== 'Analytics' && activeTab !== 'Playbooks') return;
    let alive = true;
    if (activeTab === 'Analytics') {
      Promise.all([
        apiRequest<AnalyticsPayload>('/analytics').catch(() => null),
        apiRequest<Record<string, unknown>>('/policy/adlc').catch(() => null),
      ]).then(([a, p]) => {
        if (!alive) return;
        if (a) setAnalytics(a);
        if (p) setAdlcPolicy(p);
      });
    } else {
      apiRequest<Record<string, unknown>>('/twins')
        .then((res) => {
          if (alive) setTwins(res);
        })
        .catch(() => {});
    }
    return () => {
      alive = false;
    };
  }, [activeTab, data.generation, data.events.length]);

  const playbookRules: PlaybookRule[] = data.playbooks || [];

  async function addPlaybookRule() {
    if (!newRuleText.trim()) return;
    await apiRequest('/playbooks', {
      body: { action: 'add', rule: newRuleText.trim(), scope: newRuleScope, repository: newRuleRepo.trim() },
    });
    setNewRuleText('');
    onRefresh?.();
  }

  async function togglePlaybook(rule: PlaybookRule) {
    await apiRequest('/playbooks', { body: { action: 'toggle', id: rule.id, enabled: !rule.enabled } });
    onRefresh?.();
  }

  async function deletePlaybook(ruleId: string) {
    await apiRequest('/playbooks', { body: { action: 'delete', id: ruleId } });
    onRefresh?.();
  }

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
          <Heading level={2}>System & Observability</Heading>
          <Text color="secondary" size="sm">
            Runtime readiness, model preflight checks, OpenTelemetry spans, latency waterfall, token spend, and audit stream.
          </Text>
        </div>
        <Badge variant="info" label={`Saarang v${data.version || '0.2.0'}`} />
      </div>

      <Card padding={4} elevation="none">
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          <TabList
            value={activeTab}
            onChange={(val) => onTabChange(val as SystemTabId)}
            hasDivider
          >
            <Tab value="Health" label="Health" />
            <Tab value="Analytics" label="Analytics & OTel" />
            <Tab
              value="Playbooks"
              label="Playbooks & Twins"
              endContent={playbookRules.length > 0 ? <Badge variant="neutral" label={`${playbookRules.length}`} /> : undefined}
            />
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

          {activeTab === 'Analytics' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
              {analytics ? (
                <>
                  <div className="saarang-kpi-grid">
                    <Card padding={3} elevation="none">
                      <Text color="secondary" size="sm">First-Pass Rate</Text>
                      <div className="saarang-kpi-value">{analytics.first_pass_rate}%</div>
                    </Card>
                    <Card padding={3} elevation="none">
                      <Text color="secondary" size="sm">Verified Runs</Text>
                      <div className="saarang-kpi-value">
                        {analytics.verified_runs}/{analytics.total_runs}
                      </div>
                    </Card>
                    <Card padding={3} elevation="none">
                      <Text color="secondary" size="sm">Parallel Pool</Text>
                      <div className="saarang-kpi-value">
                        {analytics.parallel_pool?.active_count ?? 0}/{analytics.parallel_pool?.max_workers ?? 3}
                      </div>
                    </Card>
                    <Card padding={3} elevation="none">
                      <Text color="secondary" size="sm">Cost / Verified PR</Text>
                      <div className="saarang-kpi-value">${analytics.cost_per_verified_run_usd.toFixed(4)}</div>
                    </Card>
                  </div>

                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                    <Heading level={3}>Stage Latency Waterfall</Heading>
                    {analytics.stage_waterfall.length === 0 ? (
                      <Text color="secondary" size="sm">Run pipelines to populate stage duration metrics.</Text>
                    ) : (
                      <div className="timeline">
                        {analytics.stage_waterfall.map((s) => (
                          <div key={s.stage} className="timeline-row">
                            <span>
                              <strong>{s.stage}</strong> · {s.samples} transitions
                            </span>
                            <Text color="secondary" size="sm">
                              avg {s.avg_ms} ms · max {s.max_ms} ms
                            </Text>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>

                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                    <Heading level={3}>Recent OpenTelemetry Spans ({analytics.recent_spans.length})</Heading>
                    {analytics.recent_spans.length === 0 ? (
                      <Text color="secondary" size="sm">Spans emit automatically on ADLC actions and worker runs.</Text>
                    ) : (
                      <div className="timeline">
                        {analytics.recent_spans.slice(0, 12).map((sp) => (
                          <div key={sp.span_id} className="timeline-row">
                            <span>
                              <strong>{sp.name}</strong> · <code>{sp.trace_id.slice(0, 12)}</code>
                            </span>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                              <StatusBadge status={sp.status === 'OK' ? 'passed' : 'failed'} label={sp.status} />
                              <Text color="secondary" size="sm">{sp.duration_ms} ms</Text>
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </>
              ) : (
                <Text color="secondary">Loading analytics…</Text>
              )}

              {adlcPolicy && (
                <details>
                  <summary style={{ cursor: 'pointer', fontWeight: 600, fontSize: 13 }}>
                    Active saarang.yaml ADLC Policy & Deterministic Gates
                  </summary>
                  <pre className="saarang-pre" style={{ marginTop: 8 }}>
                    {JSON.stringify(adlcPolicy, null, 2)}
                  </pre>
                </details>
              )}
            </div>
          )}

          {activeTab === 'Playbooks' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <Heading level={3}>Institutional Playbooks (Closed-Loop Learning)</Heading>
                <Text color="secondary" size="sm">
                  Rules distilled automatically from inline diff reviews, PR comments, and operator steering — injected into future Architect & Implementer runs.
                </Text>
                <div className="saarang-toolbar-group" style={{ flexWrap: 'wrap' }}>
                  <select
                    aria-label="Playbook scope"
                    className="saarang-select"
                    value={newRuleScope}
                    onChange={(e) => setNewRuleScope(e.target.value as 'org' | 'division' | 'project' | 'repo')}
                  >
                    <option value="repo">Repo</option>
                    <option value="project">Project</option>
                    <option value="division">Division</option>
                    <option value="org">Org</option>
                  </select>
                  <input
                    aria-label="Playbook repository"
                    className="saarang-search-input"
                    style={{ width: 170 }}
                    placeholder="owner/repo (optional)"
                    value={newRuleRepo}
                    onChange={(e) => setNewRuleRepo(e.target.value)}
                  />
                  <input
                    aria-label="New playbook rule"
                    className="saarang-search-input"
                    style={{ flex: 1, minWidth: 240 }}
                    placeholder="e.g., Always clamp pagination limit <= 200 and validate negative offsets"
                    value={newRuleText}
                    onChange={(e) => setNewRuleText(e.target.value)}
                  />
                  <Button label="Add rule" size="sm" variant="primary" onClick={addPlaybookRule} />
                </div>

                {playbookRules.length === 0 ? (
                  <EmptyState
                    title="No playbook rules learned yet"
                    description="Leave an inline CodeDiff comment, steer a run with 'Save to Playbook', or add a rule above."
                  />
                ) : (
                  <div className="timeline">
                    {playbookRules.map((rule) => (
                      <div key={rule.id} className="timeline-row">
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                            <Badge variant="info" label={rule.scope} />
                            {rule.repository && <Badge variant="neutral" label={rule.repository} />}
                            <Badge variant="neutral" label={`${rule.hits}×`} />
                            <Text size="sm" color="secondary">{rule.source_kind}</Text>
                          </div>
                          <span style={{ opacity: rule.enabled ? 1 : 0.5 }}>{rule.rule}</span>
                        </div>
                        <div className="saarang-toolbar-group">
                          <Button
                            label={rule.enabled ? 'Disable' : 'Enable'}
                            size="sm"
                            variant="ghost"
                            onClick={() => togglePlaybook(rule)}
                          />
                          <Button
                            label="Delete"
                            size="sm"
                            variant="ghost"
                            onClick={() => deletePlaybook(rule.id)}
                          />
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <Heading level={3}>Digital Twin Services (`saarang.yaml`)</Heading>
                <Text color="secondary" size="sm">
                  Internet-isolated sidecar twins (`internal: true`) spun up for integration & E2E verification.
                </Text>
                {twins ? (
                  <pre className="saarang-pre">{String(twins.compose_yaml || JSON.stringify(twins, null, 2))}</pre>
                ) : (
                  <Text color="secondary" size="sm">Loading digital twin manifest…</Text>
                )}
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
