import { useState, type ReactNode } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Button } from '@astryxdesign/core/Button';
import { ADLC_STAGES, formatAdlcState } from '../adlc';
import { formatTimestamp } from '../api';
import type { DashboardRun, JobEvent, JobRecord, Verification } from '../types';
import { StatusBadge } from './StatusBadge';

function sourceUrl(path: string, repo?: string, commit?: string) {
  if (!repo || !/^[\w.-]+\/[\w.-]+$/.test(repo) || !commit || !/^[a-f0-9]{40}$/i.test(commit)) return;
  const parts = path.split('/');
  if (parts.some(part => !part || part === '.' || part === '..')) return;
  return `https://github.com/${repo}/blob/${commit}/${parts.map(encodeURIComponent).join('/')}`;
}

function verificationRows(job: JobRecord, run: DashboardRun | null, events: JobEvent[]) {
  const { plan, evidence } = job;
  const checks = run?.checklist.filter(item => run.source === 'planner' ||
    !['PLAN', 'APPROVE', 'DEV', 'REVIEW', 'DELIVERY'].includes(item.id)) || [];
  if (run?.source === 'planner') {
    return checks.map(item => ({ name: item.label, before: '', after: item.status, reason: item.reason }));
  }
  const latestBuild = events.find(event => event.kind === 'building')?.id || 0;
  const progress = events.filter(event => event.kind === 'verification check' && event.id > latestBuild);
  const count = Math.max(...[evidence?.before?.checks, evidence?.after?.checks].map(values =>
    Array.isArray(values) ? values.length : 0));
  const names = [...new Set([
    ...(plan?.expected_checks || plan?.checks || []),
    ...[evidence?.before?.checks, evidence?.after?.checks].flatMap(values =>
      Array.isArray(values) ? [] : Object.keys(values || {})),
    ...checks.map(check => check.label),
    ...progress.map(event => event.detail?.case).filter((value): value is string => typeof value === 'string'),
  ])];
  for (let index = names.length; index < count; index++) names.push(`Check ${index + 1}`);
  const readResult = (record: Verification | undefined, name: string, index: number, phase: string) => {
    const value = Array.isArray(record?.checks) ? record.checks[index] : record?.checks?.[name];
    const live = progress.find(event => event.detail?.phase === phase && event.detail?.case === name);
    const result = value ?? live?.detail?.passed;
    if (result === true) return 'passed';
    if (result === false) return 'failed';
    return live && result === null ? 'running' : 'pending';
  };
  return names.map((name, index) => ({
    name,
    before: readResult(evidence?.before, name, index, 'baseline'),
    after: readResult(evidence?.after, name, index, 'candidate'),
    reason: checks.find(item => item.label === name)?.reason,
  }));
}

function VerificationTable({ job, run, rows }: {
  job: JobRecord; run: DashboardRun | null; rows: ReturnType<typeof verificationRows>;
}) {
  const native = run?.source === 'planner';
  const { plan, evidence } = native ? {} : job;
  const passed = rows.filter(row => row.after === 'passed').length;
  const failed = rows.filter(row => row.after === 'failed').length;
  if (!rows.length) return <p>No verification cases recorded yet.</p>;
  return <>
    <div className="work-meta">
      <strong>{passed} passed · {failed} failed · {rows.length - passed - failed} pending</strong>
      {evidence?.after?.exit != null && <span>Exit code {evidence.after.exit}</span>}
      {plan?.test_command && <code>{plan.test_command}</code>}
    </div>
    <div className="work-table">
      <table>
        <thead><tr><th>Acceptance case</th>{!native && <th>Baseline</th>}<th>Candidate</th></tr></thead>
        <tbody>{rows.map(({ name, before, after, reason }, index) => (
          <tr key={index}>
            <td>{name}{reason && <small>{reason.replaceAll('_', ' ')}</small>}</td>
            {!native && <td><StatusBadge status={before} label={before === 'pending' ? 'No result' : undefined} /></td>}
            <td><StatusBadge status={after} label={!native && !evidence?.after && after === 'passed'
              ? 'Passed · provisional' : undefined} /></td>
          </tr>
        ))}</tbody>
      </table>
    </div>
    {evidence?.after?.output && <pre className="saarang-pre">{evidence.after.output}</pre>}
  </>;
}

export function AgentWork({ job, run, events, onDiff }: {
  job: JobRecord;
  run: DashboardRun | null;
  events: JobEvent[];
  onDiff: () => void;
}) {
  const { plan, evidence } = run?.source === 'planner' ? {} : job;
  const work = run?.work;
  const commit = work?.commit || plan?.commit;
  const current = events.filter(event => event.revision === job.revision && event.attempt === job.attempt);
  const rows = verificationRows(job, run, current);
  const regressions = rows.filter(row => row.before === 'failed' && row.after === 'passed');
  const approval = current.find(event => event.kind === 'approved');
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const assessment = plan?.assessment || plan;
  const sources = [...new Set([
    ...(plan?.scope || []), ...(plan?.files || []), ...(plan?.file ? [plan.file] : []),
    ...(plan?.graphify?.indexed_paths || []), ...(work?.sources || []),
  ])];
  const changed = Object.keys(evidence?.changes || {});
  const stages: Record<string, ReactNode> = {
    Planner: <>
      {work?.problem && <><h4>Analysis</h4><p>{work.problem}</p></>}
      {work?.requirements?.map(item => <p key={item.id}>{item.statement} <small>Source · {item.source}</small></p>)}
      {(plan?.change || work?.goal || work?.solution) && <>
        <h4>Proposed change</h4><p>{plan?.change || work?.solution || work?.goal}</p>
      </>}
      {work?.decisions?.map((item, index) => <div key={index}>
        <strong>{item.choice}</strong><p>{item.rationale}</p><small>Source · {item.source}</small>
      </div>)}
      {plan?.question && <p role="status">{plan.question}</p>}
      {plan?.assigned_skills?.length ? <p>Assigned skills · {plan.assigned_skills.join(' · ')}</p> : null}
      {sources.length > 0 && <>
        <h4>Source files</h4>
        <div className="work-meta">
          {commit && <code>{job.repository} · {commit.slice(0, 12)}</code>}
          {plan?.graphify && <span>Graphify · {plan.graphify.nodes} nodes · {plan.graphify.edges} edges</span>}
        </div>
        <ul>{sources.map(path => {
          const url = sourceUrl(path, job.repository, commit);
          return <li key={path}>{url ? <a href={url} rel="noreferrer" target="_blank">{path}</a> : path}
            {plan?.files?.includes(path) && <small> · Planned edit</small>}</li>;
        })}</ul>
      </>}
      {plan?.checks?.length ? <><h4>Planned acceptance criteria · {plan.checks.length}</h4>
        <ol className="work-criteria">{plan.checks.map((check, index) => <li key={index}>{check}</li>)}</ol></> : null}
      {!plan?.change && !work?.goal && !plan?.question && <p>No plan recorded yet.</p>}
    </>,
    'Plan Review': <>
      {assessment?.critic && <><h4>Critic</h4><p>{assessment.critic}</p></>}
      {assessment?.judge && <><h4>Decision</h4><p>{assessment.judge}</p></>}
      <p>{run?.approved_by ? `Approved by ${run.approved_by}` :
        approval && run?.stages.find(stage => stage.name === 'Plan Review')?.status === 'passed'
          ? `Plan approved · ${formatTimestamp(approval.created)}` : 'No plan approval recorded for this attempt.'}</p>
    </>,
    Developer: <>
      {work?.tasks?.map(task => <div key={task.id}>
        <strong>{task.action}</strong>
        <p>{task.files?.join(' · ')}</p>
        <ol>{task.steps?.map((step, index) => <li key={index}>{step}</li>)}</ol>
        <p>{task.deliverable}</p>
      </div>)}
      <h4>{work?.acceptance?.length ? 'Test design · TDD' : 'Independent acceptance cases'}</h4>
      {work?.acceptance?.length ? work.acceptance.map(item => <div key={item.id} className="work-case">
        <strong>{item.test_case}</strong> <small>{item.test_file}</small>
        <p>Given {item.given}</p><p>When {item.when}</p><p>Expect {item.expect}</p>
      </div>) : rows.length ? <>
        <p>{rows.length} acceptance cases{regressions.length > 0 &&
          ` · ${regressions.length} failed on the baseline and passed on the candidate`}</p>
        {regressions.length > 0 && <ul>{regressions.map(row => <li key={row.name}>{row.name}</li>)}</ul>}
      </> : <p>No test cases recorded yet.</p>}
      {evidence?.diff && <>
        <h4>Candidate changes</h4>
        {changed.length > 0 && <ul>{changed.map(path => <li key={path}>{path}</li>)}</ul>}
        <div className="work-meta">
          {evidence.candidate && <code>{evidence.candidate.slice(0, 12)}</code>}
          <Button size="sm" label="View code diff" variant="secondary" onClick={onDiff} />
        </div>
      </>}
    </>,
    'Code Review': <>
      {evidence?.critic && <><h4>Critic</h4><p>{evidence.critic}</p></>}
      {evidence?.review && <><h4>Review decision</h4><p>{evidence.review}</p></>}
      {!evidence?.review && !evidence?.critic && !work?.findings?.some(f => f.stage === 'Code Review') &&
        <p>No written review recorded.</p>}
    </>,
    Tester: <VerificationTable job={job} run={run} rows={rows} />,
    Delivery: <>
      <p>{formatAdlcState(run?.source === 'planner' ? run.state || run.status : job.state)}</p>
      {job.pr && (/^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/pull\/\d+$/.test(job.pr)
        ? <a href={job.pr} target="_blank" rel="noreferrer">GitHub PR #{job.pr.split('/').pop()} · {job.pr_status}</a>
        : <code>{job.pr}</code>)}
      {job.publication_error && <p role="alert">{job.publication_error}</p>}
    </>,
  };
  return <section className="agent-work">
    <div className="saarang-header-row">
      <strong>Agent work · Revision {job.revision} · Attempt {run?.attempt ?? job.attempt}</strong>
      <Button size="sm" variant="ghost" label={ADLC_STAGES.every(stage => expanded[stage.key]) ? 'Collapse all' : 'Expand all'}
        onClick={() => {
          const open = !ADLC_STAGES.every(stage => expanded[stage.key]);
          setExpanded(Object.fromEntries(ADLC_STAGES.map(stage => [stage.key, open])));
        }} />
    </div>
    {ADLC_STAGES.map(({ key, label }) => {
      const status = run?.stages.find(stage => stage.name === key)?.status || 'pending';
      const title = key === 'Planner' ? 'Planner · Architect' : key === 'Developer' ? 'Writer · Implementer' : label;
      return <details key={key} open={expanded[key] ?? (key === 'Planner' || key === 'Tester' || status === 'failed')}
        onToggle={event => {
          const open = event.currentTarget.open;
          setExpanded(prev => prev[key] === open ? prev : { ...prev, [key]: open });
        }}>
        <summary><strong>{title}</strong><StatusBadge status={status} /></summary>
        <div className="work-body">
          {stages[key]}
          {work?.findings?.filter(f => f.stage === key).map((finding, index) => <p key={index}>{finding.message}</p>)}
          {key === 'Developer' && evidence?.error && <p role="alert">{evidence.error}</p>}
        </div>
      </details>;
    })}
  </section>;
}

export function IntegrationPreview({ name }: { name: 'Drawit' | 'Hawkeye' }) {
  const hawkeye = name === 'Hawkeye';
  return <section className="work-preview">
    <Badge label="Planned integration" variant="neutral" />
    <h3>{name}</h3>
    <p>{hawkeye
      ? 'When QA detects a visible change, Hawkeye will create a UI test. This tab will show the recorded JSON steps, Playwright replay results and screen recording.'
      : 'This tab will show the diagram changes for the run. Select a component to explore its connections and the files behind the change.'}</p>
    <a href={`https://github.com/saibheema/${name.toLowerCase()}`} target="_blank" rel="noreferrer">
      Open {name} repository ↗
    </a>
  </section>;
}
