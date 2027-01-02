import { useState } from 'react';
import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { EmptyState } from '@astryxdesign/core/EmptyState';
import { Heading } from '@astryxdesign/core/Heading';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { apiRequest } from '../api';
import type { SnapshotData } from '../types';

interface LinearIssue {
  id: string;
  identifier: string;
  title: string;
  description?: string;
}

export function LinearPage({
  data,
  onRefresh,
}: {
  data: SnapshotData;
  onRefresh: () => Promise<void>;
}) {
  const [issues, setIssues] = useState<LinearIssue[]>([]);
  const [statusMsg, setStatusMsg] = useState<string>('');
  const [loading, setLoading] = useState(false);
  const [showCreate, setShowCreate] = useState(false);
  const [title, setTitle] = useState('');
  const [criteria, setCriteria] = useState('');

  async function previewIssues() {
    setLoading(true);
    setStatusMsg('');
    try {
      const res = await apiRequest<{ issues?: LinearIssue[] }>('/linear/issues');
      setIssues(res.issues || []);
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : 'Failed to load Linear issues');
    } finally {
      setLoading(false);
    }
  }

  async function importIssue(issue: LinearIssue) {
    setLoading(true);
    try {
      await apiRequest('/linear/import', { body: { id: issue.id, identifier: issue.identifier } });
      await onRefresh();
      setStatusMsg(`Imported ${issue.identifier}`);
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : 'Import failed');
    } finally {
      setLoading(false);
    }
  }

  async function createIssue() {
    if (!title.trim()) return;
    setLoading(true);
    try {
      await apiRequest('/linear/create', { body: { title: title.trim(), description: criteria.trim() } });
      setTitle('');
      setCriteria('');
      setShowCreate(false);
      await onRefresh();
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : 'Create Linear issue failed');
    } finally {
      setLoading(false);
    }
  }

  async function retryIssue(key: string) {
    setLoading(true);
    try {
      await apiRequest('/linear/retry', { body: { key } });
      await onRefresh();
    } catch {
      setStatusMsg('Open Jobs to check the Linear update.');
    } finally {
      setLoading(false);
    }
  }

  const retries = Object.keys(data.linear_retries || {});

  return (
    <div className="saarang-page">
      <div className="saarang-header-row">
        <div>
          <Heading level={2}>Linear issues</Heading>
          <Text color="secondary" size="sm">
            Preview, import, or create Linear issues synced with Saarang jobs.
          </Text>
        </div>
        <div className="saarang-toolbar-group">
          {data.linear_configured && (
            <Button label="Preview issues" variant="secondary" isLoading={loading} onClick={previewIssues} />
          )}
          {data.linear_writer && (
            <Button
              label="New Linear issue"
              variant="primary"
              onClick={() => setShowCreate((v) => !v)}
            />
          )}
        </div>
      </div>

      {statusMsg && (
        <div role="status">
          <Banner status="info" title={statusMsg} />
        </div>
      )}

      {retries.length > 0 && (
        <Card padding={4}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <Heading level={3}>Pending Linear updates</Heading>
            <div className="saarang-toolbar-group">
              {retries.map((key) => (
                <Button
                  key={key}
                  label={`Check issue ${key}`}
                  variant="secondary"
                  size="sm"
                  onClick={() => retryIssue(key)}
                />
              ))}
            </div>
          </div>
        </Card>
      )}

      {showCreate && (
        <Card padding={4} elevation="low">
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <TextInput label="Issue title" value={title} onChange={setTitle} />
            <div>
              <label htmlFor="linear-criteria" style={{ display: 'block', fontSize: 13, fontWeight: 600, marginBottom: 6 }}>
                Acceptance criteria
              </label>
              <textarea
                id="linear-criteria"
                aria-label="Acceptance criteria"
                className="saarang-textarea"
                value={criteria}
                onChange={(e) => setCriteria(e.target.value)}
                rows={4}
              />
            </div>
            <div className="saarang-toolbar-group" style={{ justifyContent: 'flex-end' }}>
              <Button label="Create Linear issue" variant="primary" isLoading={loading} onClick={createIssue} />
            </div>
          </div>
        </Card>
      )}

      {issues.length === 0 ? (
        <Card padding={5}>
          <EmptyState
            title="No previewed Linear issues"
            description={
              data.linear_configured
                ? 'Click Preview issues to inspect eligible issues from your Linear team.'
                : 'Configure LINEAR_TEAM_ID and Linear credentials to enable Linear intake.'
            }
          />
        </Card>
      ) : (
        <div className="timeline">
          {issues.map((issue) => (
            <div key={issue.id} className="timeline-row">
              <button
                type="button"
                style={{ all: 'unset', cursor: 'pointer', fontWeight: 600 }}
                onClick={() => importIssue(issue)}
              >
                {issue.identifier} · {issue.title}
              </button>
              <Button label="Import" size="sm" variant="secondary" onClick={() => importIssue(issue)} />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
