import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AppShell } from '@astryxdesign/core/AppShell';
import { Badge } from '@astryxdesign/core/Badge';
import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { Dialog } from '@astryxdesign/core/Dialog';
import { Heading } from '@astryxdesign/core/Heading';
import { Kbd } from '@astryxdesign/core/Kbd';
import { SideNav, SideNavHeading, SideNavItem, SideNavSection } from '@astryxdesign/core/SideNav';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { Theme } from '@astryxdesign/core/theme';
import { TopNav } from '@astryxdesign/core/TopNav';
import { neutralTheme } from '@astryxdesign/theme-neutral/built';
import { ApiError, apiRequest, fetchSnapshot, getToken, isInboxJob, setToken } from './api';
import { StageDot } from './components/StatusBadge';
import { AgentsPage } from './pages/AgentsPage';
import { ConfigurablesPage } from './pages/ConfigurablesPage';
import { DashboardPage } from './pages/DashboardPage';
import { HomePage, type CreateRunOptions } from './pages/HomePage';
import { JobDetailPage } from './pages/JobDetailPage';
import { JobsAndInboxPage } from './pages/JobsAndInboxPage';
import { LinearPage } from './pages/LinearPage';
import { SystemPage } from './pages/SystemPage';
import type { DashboardRun, JobTabId, LiveLogEntry, PageId, SnapshotData, SystemTabId } from './types';

function makeUuid4(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

export function App() {
  const [data, setData] = useState<SnapshotData | null>(null);
  const [page, setPageState] = useState<PageId>('New Run');
  const initializedRef = useRef(false);
  const userNavigatedRef = useRef(false);
  const setPage = useCallback((next: PageId) => {
    userNavigatedRef.current = true;
    setPageState(next);
  }, []);
  const [selectedJobId, setSelectedJobId] = useState<number | null>(null);
  const [selectedRun, setSelectedRun] = useState<DashboardRun | null>(null);
  const [jobTab, setJobTab] = useState<JobTabId>('Checklist');
  const [systemTab, setSystemTab] = useState<SystemTabId>('Health');
  const [search, setSearch] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [authNeeded, setAuthNeeded] = useState(false);
  const [tokenInput, setTokenInput] = useState('');
  const [connected, setConnected] = useState(true);
  const [themeMode, setThemeMode] = useState<'light' | 'dark' | 'system'>(() => {
    const saved = localStorage.getItem('saarang_theme');
    return saved === 'light' || saved === 'dark' || saved === 'system' ? saved : 'light';
  });
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [paletteQuery, setPaletteQuery] = useState('');
  const [activeWorkspace, setActiveWorkspace] = useState<string>('');
  const [liveLogs, setLiveLogs] = useState<LiveLogEntry[]>([]);
  const [sseConnected, setSseConnected] = useState(false);
  const cursorRef = useRef<string | undefined>(undefined);

  const loadSnapshot = useCallback(async (useCursor = false) => {
    try {
      const snap = await fetchSnapshot(useCursor ? cursorRef.current : undefined);
      setData((prev) => {
        if (useCursor && prev && snap.event_cursor && snap.events.length === 0 && prev.events.length > 0) {
          return { ...snap, events: prev.events };
        }
        return snap;
      });
      if (!initializedRef.current) {
        initializedRef.current = true;
        if (!userNavigatedRef.current && snap.jobs.length > 0) {
          setPageState('Pipelines');
        }
      }
      if (snap.event_cursor) cursorRef.current = snap.event_cursor;
      setAuthNeeded(false);
      setConnected(true);
      setError(null);
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        setAuthNeeded(true);
        setData(null);
        return;
      }
      setConnected(false);
      setError(err instanceof Error ? err.message : 'Connection failed');
    }
  }, []);

  useEffect(() => {
    getToken();
    loadSnapshot(false);
    const timer = window.setInterval(() => {
      loadSnapshot(true);
    }, 2000);
    return () => window.clearInterval(timer);
  }, [loadSnapshot]);

  useEffect(() => {
    if (authNeeded) return;
    const tok = getToken();
    if (!tok) return;
    const controller = new AbortController();
    (async () => {
      try {
        const res = await fetch('/events/stream', {
          headers: { Authorization: `Bearer ${tok}` },
          signal: controller.signal,
        });
        if (!res.ok || !res.body) return;
        setSseConnected(true);
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let currentEvent = 'message';
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split('\n');
          buffer = lines.pop() || '';
          for (const rawLine of lines) {
            const line = rawLine.trim();
            if (line.startsWith('event:')) {
              currentEvent = line.slice(6).trim();
            } else if (line.startsWith('data:')) {
              try {
                const payload = JSON.parse(line.slice(5).trim()) as Record<string, unknown>;
                if (currentEvent !== 'ready') {
                  setLiveLogs((prev) => [
                    {
                      ts: new Date().toLocaleTimeString(),
                      event: currentEvent,
                      stage: String(payload.stage || currentEvent),
                      job_id: typeof payload.job_id === 'number' ? payload.job_id : undefined,
                      message: String(payload.message || payload.summary || JSON.stringify(payload)),
                    },
                    ...prev.slice(0, 39),
                  ]);
                  loadSnapshot(true);
                }
              } catch {
                // Ignore non-JSON heartbeat payloads
              }
            }
          }
        }
      } catch {
        setSseConnected(false);
      }
    })();
    return () => {
      controller.abort();
      setSseConnected(false);
    };
  }, [authNeeded, loadSnapshot]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPaletteOpen((open) => !open);
        setPaletteQuery('');
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  function cycleTheme() {
    const next: 'light' | 'dark' | 'system' =
      themeMode === 'light' ? 'dark' : themeMode === 'dark' ? 'system' : 'light';
    setThemeMode(next);
    localStorage.setItem('saarang_theme', next);
  }

  function openJob(jobId: number, tab: JobTabId = 'Checklist', initialRun?: DashboardRun) {
    setSelectedJobId(jobId);
    setSelectedRun(initialRun ?? null);
    setJobTab(tab);
    setPage('Job');
  }

  async function handlePower(mode: 'on' | 'pause' | 'off') {
    if (!data) return;
    try {
      const snap = await apiRequest<SnapshotData>('/power', {
        body: { mode, generation: data.generation },
      });
      setData(snap);
      if (snap.event_cursor) cursorRef.current = snap.event_cursor;
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to change runner state');
    }
  }

  async function handleCreateJob(opts: CreateRunOptions) {
    const snap = await apiRequest<SnapshotData>('/file', {
      body: {
        task: opts.task,
        executor: opts.executor,
        ...(opts.repository ? { repository: opts.repository } : {}),
        ...(opts.branch ? { branch: opts.branch } : {}),
        ...(opts.tier ? { tier: opts.tier } : {}),
        ...(opts.directions ? { directions: opts.directions } : {}),
      },
    });
    setData(snap);
    if (snap.event_cursor) cursorRef.current = snap.event_cursor;
    const latest = snap.jobs[0];
    if (latest) {
      openJob(latest.id, 'Checklist');
    }
  }

  async function handleCreateStory(title: string, description: string) {
    const snap = await apiRequest<SnapshotData>('/story', {
      body: {
        delivery: makeUuid4(),
        repository: data?.repository || 'owner/project',
        title,
        description,
      },
    });
    setData(snap);
    if (snap.event_cursor) cursorRef.current = snap.event_cursor;
    const latest = snap.jobs[0];
    if (latest) {
      openJob(latest.id, 'Checklist');
    }
  }

  async function handleJobAction(
    jobId: number,
    action: string,
    approval: string,
    task?: string,
    directions?: string,
  ) {
    try {
      const snap = await apiRequest<SnapshotData>('/act', {
        body: {
          id: jobId,
          action,
          approval,
          ...(task !== undefined ? { task } : {}),
          ...(directions ? { directions } : {}),
        },
      });
      setData(snap);
      if (snap.event_cursor) cursorRef.current = snap.event_cursor;
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Action failed');
    }
  }

  const inboxCount = useMemo(() => (data?.jobs || []).filter(isInboxJob).length, [data?.jobs]);
  const selectedJob = useMemo(
    () => (selectedJobId != null ? data?.jobs.find((j) => j.id === selectedJobId) || null : null),
    [data?.jobs, selectedJobId],
  );
  const showLinear = Boolean(data?.linear_configured || data?.linear_writer);

  const engineStateLabel =
    data?.mode === 'on' ? 'Active' : data?.mode === 'pause' ? 'Paused' : 'Idle';
  const runnerLabel = !data
    ? 'Connecting…'
    : !connected
      ? 'Disconnected'
      : `Engine · ${engineStateLabel}`;

  const paletteItems = useMemo(() => {
    const navItems = [
      { id: 'nav-new', group: 'Navigate', label: 'New Run — Launch an ADLC pipeline run', run: () => setPage('New Run') },
      { id: 'nav-pipe', group: 'Navigate', label: 'Pipelines — All ADLC runs & 6-agent statuses', run: () => setPage('Pipelines') },
      { id: 'nav-appr', group: 'Navigate', label: `Approvals (${inboxCount} pending gates)`, run: () => setPage('Approvals') },
      { id: 'nav-runs', group: 'Navigate', label: 'Runs — Work queue (List / Board)', run: () => setPage('Runs') },
      { id: 'nav-agents', group: 'Navigate', label: 'Agents — 6-stage ADLC roster & model routing', run: () => setPage('Agents') },
      { id: 'nav-configurables', group: 'Navigate', label: 'Configurables — Workspace skills, scripts & tools', run: () => setPage('Configurables') },
      { id: 'nav-sys', group: 'Navigate', label: 'System — Health, Token Spend & Audit Stream', run: () => setPage('System') },
      { id: 'act-theme', group: 'Actions', label: `Switch theme (current: ${themeMode})`, run: cycleTheme },
    ];
    const jobItems = (data?.jobs || []).slice(0, 12).map((j) => ({
      id: `job-${j.id}`,
      group: 'Pipeline Runs',
      label: `Run #${j.id} · ${j.task} (${j.state})`,
      run: () => openJob(j.id, 'Checklist'),
    }));
    const all = [...navItems, ...jobItems];
    const q = paletteQuery.trim().toLowerCase();
    return q ? all.filter((i) => i.label.toLowerCase().includes(q) || i.group.toLowerCase().includes(q)) : all;
  }, [data?.jobs, inboxCount, themeMode, paletteQuery]);

  const titleText = page === 'Job' && selectedJob ? `Run #${selectedJob.id}` : page;

  if (authNeeded) {
    return (
      <Theme theme={neutralTheme} mode={themeMode}>
        <div className="saarang-home">
          <Card padding={5} elevation="low">
            <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              <Heading level={2}>Sign in to Saarang</Heading>
              <Text color="secondary">
                Paste the bearer session token printed by `python -m saarang serve`.
              </Text>
              <TextInput
                label="Session token"
                type="password"
                value={tokenInput}
                onChange={setTokenInput}
                onEnter={() => {
                  setToken(tokenInput.trim());
                  loadSnapshot(false);
                }}
              />
              <div>
                <Button
                  label="Sign in"
                  variant="primary"
                  onClick={() => {
                    setToken(tokenInput.trim());
                    loadSnapshot(false);
                  }}
                />
              </div>
            </div>
          </Card>
        </div>
      </Theme>
    );
  }

  const sideNav = (
    <SideNav
      collapsible
      header={
        <SideNavHeading
          heading="Saarang"
          subheading={`ADLC Control Plane · v${data?.version || '0.2'}`}
          icon={
            <span
              style={{
                width: 26,
                height: 26,
                borderRadius: 7,
                background: '#1d4ed8',
                color: '#fff',
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                fontWeight: 800,
                fontSize: 14,
              }}
            >
              S
            </span>
          }
        />
      }
      footer={
        <div className="runner-footer">
          <div className="runner-status-line" id="status">
            <StageDot
              status={
                !connected
                  ? 'failed'
                  : data?.mode === 'on'
                    ? 'running'
                    : data?.mode === 'pause'
                      ? 'waiting'
                      : 'pending'
              }
              label={runnerLabel}
            />
            <span>{runnerLabel}</span>
            {data?.parallel_pool && (
              <span style={{ marginLeft: 'auto', fontSize: 11, opacity: 0.75 }}>
                {data.parallel_pool.active_count}/{data.parallel_pool.max_workers}
              </span>
            )}
          </div>
          <div className="runner-power-group" role="group" aria-label="Execution Engine">
            {(['on', 'pause', 'off'] as const).map((m) => (
              <button
                key={m}
                type="button"
                className="power-btn"
                data-power={m}
                aria-pressed={data?.mode === m}
                disabled={
                  !data ||
                  ((!connected || Boolean(data.restart_required)) && m !== 'off') ||
                  (m === 'pause' && data.mode === 'off')
                }
                onClick={() => handlePower(m)}
              >
                {m === 'on' ? 'Start' : m === 'pause' ? 'Pause' : 'Stop'}
              </button>
            ))}
          </div>
        </div>
      }
    >
      <SideNavSection title="Delivery">
        <SideNavItem
          label="Pipelines"
          isSelected={page === 'Pipelines'}
          onClick={() => setPage('Pipelines')}
        />
        <SideNavItem
          label="Approvals"
          isSelected={page === 'Approvals'}
          endContent={inboxCount > 0 ? <Badge variant="warning" label={String(inboxCount)} /> : undefined}
          onClick={() => setPage('Approvals')}
        />
        <SideNavItem
          label="Runs"
          isSelected={page === 'Runs' || page === 'Job'}
          onClick={() => setPage('Runs')}
        />
        <SideNavItem
          label="New Run"
          isSelected={page === 'New Run'}
          onClick={() => setPage('New Run')}
        />
        {showLinear && (
          <SideNavItem
            label="Linear Sync"
            isSelected={page === 'Linear'}
            onClick={() => setPage('Linear')}
          />
        )}
      </SideNavSection>

      <SideNavSection title="Platform">
        <SideNavItem label="Agents" isSelected={page === 'Agents'} onClick={() => setPage('Agents')} />
        <SideNavItem label="Configurables" isSelected={page === 'Configurables'} onClick={() => setPage('Configurables')} />
        <SideNavItem label="System" isSelected={page === 'System'} onClick={() => setPage('System')} />
      </SideNavSection>
    </SideNav>
  );

  const topNav = (
    <TopNav
      startContent={
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <strong id="title" style={{ fontSize: 15 }}>
            {titleText}
          </strong>
          {data?.workspaces && data.workspaces.length > 0 ? (
            <select
              aria-label="Workspace"
              className="saarang-select"
              value={activeWorkspace}
              onChange={(e) => setActiveWorkspace(e.target.value)}
            >
              <option value="">{data.repository || 'All workspaces'}</option>
              {data.workspaces.map((ws) => (
                <option key={ws.id} value={ws.repository}>
                  {ws.lineage.join(' / ')}
                </option>
              ))}
            </select>
          ) : (
            <Badge
              variant="neutral"
              label={data?.repository ? data.repository : 'Local Sandbox'}
            />
          )}
          {sseConnected && <Badge variant="success" label="Live SSE" />}
        </div>
      }
      endContent={
        <div className="saarang-top-search">
          <input
            type="search"
            role="searchbox"
            aria-label="Find runs"
            className="saarang-search-input"
            placeholder="Find runs, tickets, or models…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          <Button
            label="Commands"
            size="sm"
            variant="ghost"
            endContent={<Kbd keys="Cmd+K" />}
            onClick={() => {
              setPaletteOpen(true);
              setPaletteQuery('');
            }}
          />
          <Button
            label={themeMode === 'dark' ? 'Dark' : themeMode === 'light' ? 'Light' : 'Auto'}
            size="sm"
            variant="secondary"
            tooltip="Toggle Light / Dark / System theme"
            onClick={cycleTheme}
          />
          <Button
            label="New run"
            size="sm"
            variant="primary"
            onClick={() => setPage('New Run')}
          />
        </div>
      }
    />
  );

  return (
    <Theme theme={neutralTheme} mode={themeMode}>
      <AppShell
        height="fill"
        variant="elevated"
        sideNav={sideNav}
        topNav={topNav}
        banner={
          error ? (
            <div id="error" role="alert">
              <Banner
                status="error"
                title={error}
                container="section"
                isDismissable
                onDismiss={() => setError(null)}
              />
            </div>
          ) : (
            <div id="error" hidden />
          )
        }
      >
        <div id="view">
          {!data ? (
            <div className="saarang-page">
              <Text color="secondary">Loading Saarang ADLC Control Plane…</Text>
            </div>
          ) : page === 'New Run' ? (
            <HomePage
              data={data}
              defaultRepository={activeWorkspace || data.repository || ''}
              onCreateJob={handleCreateJob}
              onCreateStory={handleCreateStory}
              onRefresh={() => loadSnapshot(false)}
              onNavigate={(target) => setPage(target)}
            />
          ) : page === 'Pipelines' ? (
            <DashboardPage
              data={data}
              searchQuery={search}
              onOpenJob={(id, tab, run) => openJob(id, tab || 'Checklist', run)}
              onRefresh={() => loadSnapshot(false)}
              onAction={handleJobAction}
            />
          ) : page === 'Approvals' ? (
            <JobsAndInboxPage
              mode="Approvals"
              data={data}
              searchQuery={search}
              onOpenJob={(id) => openJob(id, 'Checklist')}
            />
          ) : page === 'Runs' ? (
            <JobsAndInboxPage
              mode="Runs"
              data={data}
              searchQuery={search}
              onOpenJob={(id) => openJob(id, 'Checklist')}
            />
          ) : page === 'Job' && selectedJob ? (
            <JobDetailPage
              data={data}
              job={selectedJob}
              initialRun={selectedRun}
              liveLogs={liveLogs.filter((l) => !l.job_id || l.job_id === selectedJob.id)}
              activeTab={jobTab}
              onTabChange={setJobTab}
              onBack={() => setPage('Pipelines')}
              onAction={handleJobAction}
            />
          ) : page === 'Agents' ? (
            <AgentsPage data={data} onSaved={() => loadSnapshot(false)} />
          ) : page === 'Configurables' ? (
            <ConfigurablesPage data={data} repository={activeWorkspace || data.repository}
              onSaved={() => loadSnapshot(false)} onNavigate={setPage} />
          ) : page === 'System' ? (
            <SystemPage
              data={data}
              activeTab={systemTab}
              onTabChange={setSystemTab}
              onRefresh={() => loadSnapshot(false)}
            />
          ) : page === 'Linear' ? (
            <LinearPage data={data} onRefresh={() => loadSnapshot(false)} />
          ) : (
            <DashboardPage
              data={data}
              searchQuery={search}
              onOpenJob={(id, tab) => openJob(id, tab || 'Checklist')}
              onRefresh={() => loadSnapshot(false)}
              onAction={handleJobAction}
            />
          )}
        </div>
      </AppShell>

      <Dialog
        isOpen={paletteOpen}
        onOpenChange={setPaletteOpen}
        width={560}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12, padding: 16 }}>
          <TextInput
            label="Jump to page, job, or action"
            value={paletteQuery}
            onChange={setPaletteQuery}
            placeholder="Type a page, job ID, or action…"
            hasAutoFocus
          />
          {paletteOpen && (
            <div className="timeline" style={{ maxHeight: 340, overflowY: 'auto' }}>
              {paletteItems.map((item) => (
              <button
                key={item.id}
                type="button"
                className="timeline-row"
                style={{ cursor: 'pointer', textAlign: 'left' }}
                onClick={() => {
                  item.run();
                  setPaletteOpen(false);
                }}
              >
                <span>{item.label}</span>
                <Badge variant="neutral" label={item.group} />
              </button>
              ))}
            </div>
          )}
        </div>
      </Dialog>
    </Theme>
  );
}
