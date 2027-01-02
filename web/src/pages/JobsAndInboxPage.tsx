import { useState } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Card } from '@astryxdesign/core/Card';
import { EmptyState } from '@astryxdesign/core/EmptyState';
import { Heading } from '@astryxdesign/core/Heading';
import { SegmentedControl, SegmentedControlItem } from '@astryxdesign/core/SegmentedControl';
import { Text } from '@astryxdesign/core/Text';
import { formatTicketId, jobSignoffStatus } from '../adlc';
import { isInboxJob } from '../api';
import { StatusBadge } from '../components/StatusBadge';
import type { JobRecord, SnapshotData } from '../types';

export function JobsAndInboxPage({
  mode,
  data,
  searchQuery,
  onOpenJob,
}: {
  mode: 'Approvals' | 'Runs';
  data: SnapshotData;
  searchQuery: string;
  onOpenJob: (jobId: number) => void;
}) {
  const [viewMode, setViewMode] = useState<'Board' | 'List'>('List');
  const q = searchQuery.trim().toLowerCase();
  const baseJobs = mode === 'Approvals' ? data.jobs.filter(isInboxJob) : data.jobs;
  const filtered = q
    ? baseJobs.filter(
        (j) =>
          j.task.toLowerCase().includes(q) ||
          formatTicketId(j.ticket, j.id).toLowerCase().includes(q) ||
          String(j.id).includes(q),
      )
    : baseJobs;

  const inboxCount = data.jobs.filter(isInboxJob).length;

  return (
    <div className="saarang-page">
      <div className="saarang-header-row">
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <Heading level={2}>
            {mode === 'Approvals' ? 'Approval gates' : 'Pipeline runs'}
          </Heading>
          {inboxCount > 0 && <Badge variant="warning" label={`Pending gates ${inboxCount}`} />}
        </div>
        {mode === 'Runs' && (
          <SegmentedControl
            label="Runs layout"
            size="sm"
            value={viewMode}
            onChange={(v) => setViewMode(v as 'Board' | 'List')}
          >
            <SegmentedControlItem value="List" label="List" />
            <SegmentedControlItem value="Board" label="Board" />
          </SegmentedControl>
        )}
      </div>

      {filtered.length === 0 ? (
        <Card padding={6}>
          <EmptyState
            title={mode === 'Approvals' ? 'All gates cleared' : 'No pipeline runs found'}
            description={
              mode === 'Approvals'
                ? 'No runs are currently paused on human plan approval, clarification, or release sign-off.'
                : 'Start a new run from New Run or clear your search filter.'
            }
          />
        </Card>
      ) : (
        <div className={viewMode === 'Board' && mode === 'Runs' ? 'card-grid' : 'timeline'}>
          {filtered.map((job: JobRecord) => (
            <div
              key={job.id}
              className="card job-card"
              role="button"
              tabIndex={0}
              onClick={() => onOpenJob(job.id)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  onOpenJob(job.id);
                }
              }}
            >
              <Card padding={4} elevation="none">
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <div className="saarang-header-row">
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <strong>Run #{job.id}</strong>
                      <Text color="secondary" size="sm">
                        {formatTicketId(job.ticket, job.id)}
                      </Text>
                      <Text color="secondary" size="sm">· r{job.revision}</Text>
                    </div>
                    <StatusBadge status={jobSignoffStatus(job, data.runs_dashboard?.runs.find(
                      (run) => run.job_id === job.id && run.revision === job.revision,
                    ))} />
                  </div>
                  <Text>{job.task}</Text>
                  {job.pr && <Badge variant="success" label={job.pr} />}
                </div>
              </Card>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

