import { useEffect, useState } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { Heading } from '@astryxdesign/core/Heading';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { ADLC_STAGES } from '../adlc';
import { apiRequest } from '../api';
import { StageDot, StatusBadge } from '../components/StatusBadge';
import type { AgentRoleConfig, SnapshotData } from '../types';

const ROLES: Array<{ key: string; title: string; stageName: string; gateKind: string; subtitle: string }> = [
  {
    key: 'planner',
    title: 'Architect',
    stageName: 'Architect · Plan Gate',
    gateKind: 'Agent + Human Gate',
    subtitle: 'Repository graph analysis, bounded specification, and deterministic acceptance cases',
  },
  {
    key: 'developer',
    title: 'Implementer',
    stageName: 'Implementer · Release',
    gateKind: 'Agent + Deterministic',
    subtitle: 'Anchored code generation, unit tests, sandbox builds, and PR release execution',
  },
  {
    key: 'reviewer',
    title: 'Code Reviewer',
    stageName: 'Code Reviewer',
    gateKind: 'Independent Agent',
    subtitle: 'Zero-bias diff audit, architectural guardrails, security findings, and test-plan review',
  },
  {
    key: 'tester',
    title: 'QA Verifier',
    stageName: 'QA Verifier',
    gateKind: 'Deterministic Gate',
    subtitle: 'Independent acceptance fixtures, sandboxed Docker test runner, and release-blocking gates',
  },
];

export function AgentsPage({
  data,
  onSaved,
}: {
  data: SnapshotData;
  onSaved: () => Promise<void>;
}) {
  const providers = data.available_providers || ['copilot', 'codex', 'claude'];
  const providerModels = data.provider_models || {
    copilot: ['gemini-4-neon', 'gpt-5.3-codex', 'claude-sonnet-5', 'gemini-4-hydrogen'],
    codex: ['gpt-5.3-codex', 'gpt-6.1-terra'],
    claude: ['claude-sonnet-5', 'claude-opus-5.5'],
  };

  const [config, setConfig] = useState<Record<string, AgentRoleConfig>>({});
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<{ status: 'success' | 'error'; text: string } | null>(null);

  useEffect(() => {
    if (data.agent_config) {
      setConfig(JSON.parse(JSON.stringify(data.agent_config)));
    }
  }, [JSON.stringify(data.agent_config || {})]);

  function updateRole(role: string, patch: Partial<AgentRoleConfig>) {
    setConfig((prev) => {
      const current = prev[role] || { provider: 'copilot', model: '' };
      const next = { ...current, ...patch };
      if (patch.provider && patch.provider !== current.provider) {
        const choices = providerModels[patch.provider] || [];
        if (choices.length && !choices.includes(next.model)) {
          next.model = choices[0];
        }
      }
      return { ...prev, [role]: next };
    });
  }

  async function save() {
    setSaving(true);
    setNotice(null);
    try {
      await apiRequest('/agents/config', { body: { agents: config } });
      await onSaved();
      setNotice({ status: 'success', text: 'Agent provider and model routing saved.' });
    } catch (err) {
      setNotice({
        status: 'error',
        text: err instanceof Error ? err.message : 'Failed to save agent configuration',
      });
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="saarang-page">
      <div className="saarang-header-row">
        <div>
          <Heading level={2}>ADLC Agents & Model Routing</Heading>
          <Text color="secondary" size="sm">
            Separate reasoning models across Architect, Implementer, Code Reviewer, and Deterministic QA Verifier — across Copilot CLI, Codex, and Claude.
          </Text>
        </div>
        <Button
          label="Save agent routing"
          variant="primary"
          isLoading={saving}
          onClick={save}
        />
      </div>

      <Card padding={4} elevation="none">
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <Text size="sm" color="secondary">
            <strong>6-Stage ADLC Execution Chain</strong> · Every stage records an independent status & evidence cell in the run sign-off matrix
          </Text>
          <div className="agent-strip">
            {ADLC_STAGES.map((st, idx) => (
              <span key={st.key} className="agent-strip-item">
                <strong>{st.label}</strong>
                <span
                  className={`gate-pill gate-pill--${
                    st.gateKind === 'Deterministic'
                      ? 'det'
                      : st.gateKind === 'Human Gate'
                        ? 'human'
                        : 'agent'
                  }`}
                >
                  {st.gateKind}
                </span>
                {idx < ADLC_STAGES.length - 1 && (
                  <span style={{ color: 'var(--color-text-secondary)', marginLeft: 2 }}>→</span>
                )}
              </span>
            ))}
          </div>
        </div>
      </Card>

      {notice && (
        <Banner
          status={notice.status}
          title={notice.text}
          isDismissable
          onDismiss={() => setNotice(null)}
        />
      )}

      <div className="agents-grid">
        {ROLES.map((role) => {
          const roleCfg = config[role.key] || { provider: 'copilot', model: '' };
          const pre = data.preflight?.[role.key];
          const presets = providerModels[roleCfg.provider] || [];
          return (
            <Card key={role.key} padding={4} elevation="low">
              <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                <div className="saarang-header-row">
                  <div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <Heading level={3}>{role.title}</Heading>
                      <Badge variant="neutral" label={role.gateKind} />
                    </div>
                    <Text color="secondary" size="sm">{role.subtitle}</Text>
                  </div>
                  {pre && (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      <StageDot
                        status={pre.ok ? 'passed' : 'failed'}
                        label={pre.ok ? 'ready' : 'unavailable'}
                      />
                      <StatusBadge
                        status={pre.ok ? 'passed' : 'failed'}
                        label={pre.ok ? 'ready' : 'check CLI'}
                      />
                    </div>
                  )}
                </div>

                <div>
                  <label
                    htmlFor={`provider-${role.key}`}
                    style={{ display: 'block', fontSize: 12, fontWeight: 600, marginBottom: 4 }}
                  >
                    Provider
                  </label>
                  <select
                    id={`provider-${role.key}`}
                    className="saarang-select"
                    style={{ width: '100%' }}
                    value={roleCfg.provider}
                    onChange={(e) => updateRole(role.key, { provider: e.target.value })}
                  >
                    {providers.map((p) => (
                      <option key={p} value={p}>
                        {p}
                      </option>
                    ))}
                  </select>
                </div>

                <TextInput
                  label="Model"
                  value={roleCfg.model}
                  onChange={(val) => updateRole(role.key, { model: val })}
                  placeholder={presets[0] || 'model name'}
                />

                {presets.length > 0 && (
                  <div className="saarang-quick-chips">
                    {presets.map((m) => (
                      <Button
                        key={m}
                        label={m}
                        size="sm"
                        variant={roleCfg.model === m ? 'primary' : 'ghost'}
                        onClick={() => updateRole(role.key, { model: m })}
                      />
                    ))}
                  </div>
                )}

                {pre?.detail && (
                  <Text color="secondary" size="sm">{pre.detail}</Text>
                )}
              </div>
            </Card>
          );
        })}
      </div>
    </div>
  );
}
