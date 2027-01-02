import { useEffect, useState, type DragEvent } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Button } from '@astryxdesign/core/Button';
import { Heading } from '@astryxdesign/core/Heading';
import { apiRequest } from '../api';
import type { PageId, SnapshotData, WorkspaceEntry } from '../types';

interface Scope {
  id: string;
  name: string;
  level: 'org' | 'division' | 'project' | 'repo';
  parent: string | null;
  workspace?: WorkspaceEntry & { policy_path?: string };
}

interface Capability {
  name: string;
  kind: 'skill' | 'tool' | 'script';
  instructions?: string;
  versions?: number[] | null;
  agent?: string;
  default?: boolean;
}

interface Binding {
  scope: string;
  name: string;
  agent: string;
  enabled: boolean;
  version?: number | null;
  stages?: string[];
  command?: string;
}

interface Configuration {
  mode: 'workspace' | 'planner';
  scopes: Scope[];
  catalog: Capability[];
  bindings: Binding[];
  roles: string[];
  stages: string[];
  revision: string;
  editable: boolean;
  command?: string;
}

const levels = { org: 'Organization', division: 'Division', project: 'Project', repo: 'Repository' };
const kinds = { skill: 'Skills', script: 'Scripts', tool: 'Tools' };
const exampleSkill = `name: acceptance-edge-cases
instructions: |-
  Identify one boundary case and one invalid input for the proposed change.
  Cite the source file that establishes the current behavior.
  Describe the expected outcome for each case in the acceptance criteria.`;

function SkillEditor({ saving, save, close }: {
  saving: boolean;
  save: (values: object) => void;
  close: () => void;
}) {
  const [yaml, setYaml] = useState(exampleSkill);
  return <form className="config-panel config-editor" onSubmit={event => {
    event.preventDefault();
    save({ action: 'create_skill', yaml });
  }}>
    <div className="saarang-header-row">
      <h3>New skill</h3>
      <button type="button" disabled={saving} onClick={() => setYaml(exampleSkill)}>Restore example</button>
    </div>
    <label>Skill definition (YAML)
      <textarea value={yaml} onChange={event => setYaml(event.target.value)} rows={8}
        required maxLength={16000} spellCheck={false} disabled={saving} />
    </label>
    <small>Use a unique name with letters, numbers, hyphens or underscores. Indent instructions by two spaces.
      Save the skill, then assign it to a scope to use it in new runs.</small>
    <div className="work-meta">
      <button type="submit" disabled={saving || !yaml.trim()} className="config-primary">Create skill</button>
      <button type="button" disabled={saving} onClick={close}>Cancel</button>
    </div>
  </form>;
}
const settings = {
  org: 'Organization', division: 'Division', project: 'Project', default_branch: 'Default branch',
  stack: 'Stack', policy_path: 'Policy path', test_command: 'Repository test command',
};

function lineage(scopes: Scope[], scope?: Scope) {
  const path: Scope[] = [];
  while (scope) {
    path.unshift(scope);
    scope = scopes.find(parent => parent.id === scope?.parent);
  }
  return path;
}

function effective(config: Configuration, path: Scope[], item: Capability, agent: string) {
  const matches = path.flatMap(scope => config.bindings.filter(b =>
    b.scope === scope.id && b.agent === agent && b.name === item.name));
  const local = matches.find(binding => binding.scope === path.at(-1)?.id);
  const denied = matches.find(binding => !binding.enabled);
  const source = denied || matches.at(-1);
  const version = matches.filter(binding => binding.version != null).at(-1)?.version ?? item.versions?.[0];
  const stages = [...new Set(matches.flatMap(binding => binding.stages || []))];
  return { source, denied, local, version, stages, enabled: !denied && Boolean(source || item.default) };
}

function WorkspaceSettings({ workspace, save, close, saving }: {
  workspace: NonNullable<Scope['workspace']>;
  save: (values: object) => void;
  close: () => void;
  saving: boolean;
}) {
  return <form className="config-editor" onSubmit={event => {
    event.preventDefault();
    save({ action: 'workspace', settings: Object.fromEntries(new FormData(event.currentTarget)) });
  }}>
    <h3>Repository settings</h3>
    <div className="config-fields">
      {Object.entries(settings).map(([key, label]) => <label key={key}>{label}
        <input name={key} defaultValue={workspace[key as keyof typeof settings] || ''}
          required={key === 'org' || key === 'default_branch' || key === 'policy_path'} />
      </label>)}
    </div>
    <small>Moving a repository changes which assignments it inherits. The test command is a workspace default.</small>
    <div className="work-meta">
      <button type="submit" className="config-primary" disabled={saving}>Save settings</button>
      <button type="button" onClick={close}>Cancel</button>
    </div>
  </form>;
}

function AssignmentEditor({ config, path, item, agent, save, close, saving }: {
  config: Configuration;
  path: Scope[];
  item: Capability;
  agent: string;
  save: (values: object) => void;
  close: () => void;
  saving: boolean;
}) {
  const { local, source, denied } = effective(config, path, item, agent);
  const template = config.mode === 'workspace' && item.kind === 'script';
  const [command, setCommand] = useState(source?.command || path.at(-1)?.workspace?.test_command || config.command || '');
  const [version, setVersion] = useState(local?.version || '');
  const [stages, setStages] = useState(local?.stages || (item.kind === 'skill' && !source ? ['all'] : []));
  const inheritedDeny = denied && denied.scope !== path.at(-1)?.id;
  const change = (action: string) => save({
    action, name: item.name, agent, version: version || null, stages, ...(template ? { command } : {}),
  });
  return <div className="config-editor">
    <h3>{item.name} · {agent}</h3>
    {item.instructions && <p className="config-instructions">{item.instructions}</p>}
    <small>{path.map(s => s.name).join(' / ')} · Applies to this scope and its descendants</small>
    {template && <label>Workspace test command<input value={command} onChange={e => setCommand(e.target.value)} /></label>}
    {config.mode === 'planner' && <>
      <label>Version
        <select value={version} onChange={e => setVersion(Number(e.target.value) || '')}>
          <option value="">Follow inherited or latest active version</option>
          {item.versions?.map(v => <option key={v} value={v}>v{v}</option>)}
        </select>
      </label>
      {item.kind === 'skill' && <fieldset>
        <legend>Additional routing stages</legend>
        {config.stages.map(stage => <label key={stage}>
          <input type="checkbox" checked={stages.includes(stage)} onChange={e => setStages(e.target.checked
            ? [...stages, stage] : stages.filter(s => s !== stage))} /> {stage.replaceAll('_', ' ')}
        </label>)}
      </fieldset>}
    </>}
    {inheritedDeny && <small>Blocked by a parent scope. Edit the original assignment to change access.</small>}
    <div className="work-meta">
      <button className="config-primary" onClick={() => change('assign')}
        disabled={saving || Boolean(inheritedDeny) || (template && !command.trim()) || (config.mode === 'planner' && !item.versions?.length)}>
        {local?.enabled ? 'Save changes' : 'Assign'}
      </button>
      {!template && !denied && <button disabled={saving} onClick={() => change('deny')}>Disable here</button>}
      {local && <button disabled={saving} onClick={() => change('reset')}>Remove local setting</button>}
      <button onClick={close}>Cancel</button>
    </div>
  </div>;
}

export function ConfigurablesPage({ data, repository, onSaved, onNavigate }: {
  data: SnapshotData;
  repository?: string | null;
  onSaved: () => void;
  onNavigate: (page: PageId) => void;
}) {
  const [config, setConfig] = useState<Configuration>();
  const [scopeId, setScopeId] = useState('');
  const [agent, setAgent] = useState('planner');
  const [filter, setFilter] = useState('');
  const [kind, setKind] = useState('all');
  const [editing, setEditing] = useState<Capability | 'workspace' | 'skill'>();
  const [dragging, setDragging] = useState<Capability>();
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    apiRequest<Configuration>('/configurables').then(result => {
      if (!active) return;
      setConfig(result);
      const repos = result.scopes.filter(s => s.level === 'repo');
      setScopeId((repos.find(s => s.name.toLowerCase() === repository?.toLowerCase()) || repos[0])?.id || '');
      setEditing(undefined);
      setError('');
    }).catch(err => { if (active) setError(err.message); });
    return () => { active = false; };
  }, [repository]);

  if (!config) return <div className="saarang-page" role="status">{error || 'Loading configuration…'}</div>;
  const scope = config.scopes.find(s => s.id === scopeId);
  const path = lineage(config.scopes, scope);
  const workspace = scope?.workspace;
  const native = config.mode === 'planner';
  const canEdit = (item: Capability) => config.editable && !(native && agent === 'planner' && item.name === 'trace')
    && !(agent === 'delivery' && item.kind === 'skill');
  const assigned = config.catalog.flatMap(item => {
    const role = item.agent || agent;
    const setting = effective(config, path, item, role);
    return setting.source || item.default ? [{ item, role, ...setting }] : [];
  });
  const items = config.catalog.filter(item => (kind === 'all' || kind === item.kind)
    && item.name.toLowerCase().includes(filter.toLowerCase().replaceAll(' ', '_')));
  const select = (id: string, item?: Capability) => {
    setScopeId(id);
    setEditing(item);
    setMessage('');
    setError('');
  };
  const save = async (change: { action?: string } & object) => {
    setSaving(true);
    setError('');
    try {
      const result = await apiRequest<Configuration>('/configurables', {
        body: { ...change, scope: scopeId, revision: config.revision },
      });
      setConfig(result);
      const updated = result.scopes.find(s => s.level === 'repo' && s.name === scope?.name);
      if (updated) setScopeId(updated.id);
      setEditing(undefined);
      if (change.action === 'create_skill') {
        const created = result.catalog.find(item => !config.catalog.some(old => old.name === item.name));
        setKind('skill');
        setFilter(created?.name || '');
        setMessage(`${created?.name || 'Skill'} saved to the catalog. Select it to assign it to a scope.`);
      } else {
        setMessage('Configuration saved');
      }
      onSaved();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save the configuration');
    } finally {
      setSaving(false);
    }
  };
  const drop = (event: DragEvent, target: Scope) => {
    if (!dragging || saving) return;
    event.preventDefault();
    event.stopPropagation();
    select(target.id, dragging);
    setDragging(undefined);
  };
  const tree = (parent: string | null, depth = 0) => config.scopes.filter(s => s.parent === parent)
    .sort((a, b) => a.name.localeCompare(b.name)).map(s => (
      <div key={s.id}>
        <button className="config-scope" aria-pressed={s.id === scopeId} disabled={saving}
          style={{ paddingLeft: 12 + depth * 14 }} onClick={() => select(s.id)}
          onDragOver={e => { if (dragging) e.preventDefault(); }} onDrop={e => drop(e, s)}>
          <small>{levels[s.level]}</small><strong>{s.name}</strong>
        </button>
        {tree(s.id, depth + 1)}
      </div>
    ));
  return <div className="saarang-page configurables">
    <div className="saarang-header-row">
      <Heading level={2}>Configurables</Heading>
      <div className="work-meta">
        <Badge variant="neutral" label={native ? 'Native planner' : 'Workspace defaults'} />
        {!config.editable && <Badge variant="warning" label="Read only" />}
        <Button label="Model routing" variant="secondary" size="sm" onClick={() => onNavigate('Agents')} />
      </div>
    </div>
    <p className="config-note">Role-based access matrix pending. Administrators can edit all available scopes today.
      The matrix will define edit rights for each organization, division, project and repository.</p>
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {editing === 'skill' && <SkillEditor saving={saving} save={save} close={() => {
      setEditing(undefined);
      setError('');
    }} />}
    {!scope ? <div className="config-panel">
      <div className="saarang-header-row">
        <h3>Catalog</h3>
        {config.editable && <button onClick={() => setEditing('skill')} disabled={saving}>New skill</button>}
      </div>
      <p>{config.catalog.filter(item => item.kind === 'skill').map(item => item.name).join(' · ')}</p>
      <h3>Connect a repository to configure its workspace</h3>
      <Button label="Open New Run" onClick={() => onNavigate('New Run')} />
    </div> : <div className={`config-grid${dragging ? ' is-dragging' : ''}`}>
      <nav className="config-panel" aria-label="Workspace hierarchy">
        <h3>Workspaces</h3>
        {tree(null)}
      </nav>
      <section className="config-panel config-active" onDragOver={e => { if (dragging) e.preventDefault(); }}
        onDrop={e => drop(e, scope)}>
        <small>{path.map(s => s.name).join(' / ')}</small>
        <div className="saarang-header-row">
          <h3>{scope.name}</h3>
          {workspace && config.editable && <button onClick={() => setEditing('workspace')} disabled={saving}>Edit repository</button>}
        </div>
        {workspace && <div className="work-meta">
          <span>{workspace.default_branch} · {workspace.stack}</span>
          <code>{workspace.policy_path}</code>
          {workspace.graphify && <Badge label="Graphify indexed" variant="success" />}
        </div>}
        {native ? <label className="config-role">Agent
          <select value={agent} onChange={e => { setAgent(e.target.value); setEditing(undefined); }}>
            {config.roles.map(role => <option key={role}>{role}</option>)}
          </select>
        </label> : <small>Extra skills apply to new runs alongside automatic skill selection. Graphify controls planning context.
          Workspace scripts are defaults. Verification uses the pinned launch command.</small>}
        {editing === 'workspace' && workspace && <WorkspaceSettings workspace={workspace} save={save} saving={saving}
          close={() => setEditing(undefined)} />}
        {editing && editing !== 'workspace' && editing !== 'skill' && <AssignmentEditor key={scope.id + agent + editing.name}
          config={config} path={path} item={editing} agent={editing.agent || agent} saving={saving}
          save={save} close={() => setEditing(undefined)} />}
        <h4>Effective assignments</h4>
        {assigned.length === 0 && <p>No assignments at this level. Choose an item from the catalog or drop it here.</p>}
        {assigned.map(({ item, role, enabled, source, version, stages }) => (
          <div key={item.name} className="config-entry">
            <div>
              <strong>{item.name}</strong>
              <small>{item.kind} · {role} · {source ? (source.scope === scopeId ? 'Local' :
                'Inherited from ' + path.find(s => s.id === source.scope)?.name) : 'Platform default'}</small>
              {version && <small>v{version}{stages.length > 0 && ' · ' + stages.join(', ')}</small>}
              {source?.command && <code>{source.command}</code>}
            </div>
            <Badge variant={enabled ? 'success' : 'neutral'} label={enabled ? 'Enabled' : 'Disabled'} />
            {canEdit(item) && <button aria-label={`Edit ${item.name}`} onClick={() => setEditing(item)} disabled={saving}>Edit</button>}
          </div>
        ))}
        {workspace && <details className="config-runtime">
          <summary>Runtime settings</summary>
          {config.command && <p>Verification script <code>{config.command}</code></p>}
          {workspace.test_command && <p>Repository default <code>{workspace.test_command}</code></p>}
          {Object.entries(data.agent_config || {}).map(([role, model]) => (
            <p key={role}>{role} · {model.provider} / {model.model}</p>
          ))}
        </details>}
      </section>
      <section className="config-panel config-library">
        <div className="saarang-header-row">
          <h3>Catalog</h3>
          {config.editable && <button className="config-primary" disabled={saving} onClick={() => {
            setEditing('skill');
            setError('');
            setMessage('');
          }}>New skill</button>}
        </div>
        <small>{config.editable ? 'Drag to a scope or select an item to edit its assignment.' : 'Available capabilities'}</small>
        <input type="search" aria-label="Search catalog" placeholder="Search catalog" value={filter}
          onChange={e => setFilter(e.target.value)} />
        <select aria-label="Capability type" value={kind} onChange={e => setKind(e.target.value)}>
          <option value="all">All types</option>
          {Object.entries(kinds).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
        {items.length === 0 && <p>No matching items.</p>}
        {Object.entries(kinds).map(([key, label]) => {
          const group = items.filter(item => item.kind === key);
          return group.length > 0 && <div key={key}>
            <h4>{label}</h4>
            {group.map(item => <button key={item.name} className="config-item"
              disabled={saving || !canEdit(item)} draggable={!saving && canEdit(item)}
              onClick={() => select(scopeId, item)} onDragStart={event => {
                event.dataTransfer.effectAllowed = 'copy';
                event.dataTransfer.setData('text/plain', item.name);
                setDragging(item);
              }} onDragEnd={() => setDragging(undefined)}>
              <span>{item.name}</span><span aria-hidden="true">{canEdit(item) ? '+' : ''}</span>
            </button>)}
          </div>;
        })}
      </section>
    </div>}
  </div>;
}
