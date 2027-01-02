import { Badge } from '@astryxdesign/core/Badge';
import { StatusDot } from '@astryxdesign/core/StatusDot';
import { formatAdlcState } from '../adlc';

export function statusBadgeVariant(
  status: string,
): 'success' | 'error' | 'warning' | 'info' | 'neutral' {
  const s = (status || '').toLowerCase();
  if (['passed', 'complete', 'completed', 'draft', 'approved', 'merged', 'ready'].includes(s)) {
    return 'success';
  }
  if (['failed', 'rejected', 'error', 'stopped', 'interrupted'].includes(s)) {
    return 'error';
  }
  if (['waiting', 'design', 'review', 'blocked', 'held', 'publish_pending', 'publication_pending', 'paused'].includes(s)) {
    return 'warning';
  }
  if (['running', 'planning', 'building', 'publishing'].includes(s)) {
    return 'info';
  }
  return 'neutral';
}

export function statusDotVariant(
  status: string,
): 'success' | 'error' | 'warning' | 'accent' | 'neutral' {
  const v = statusBadgeVariant(status);
  return v === 'info' ? 'accent' : v;
}

export function StatusBadge({ status, label }: { status: string; label?: string }) {
  const normalized = (status || 'pending').toLowerCase();
  if (normalized === 'na') {
    return <span className="status-na">N/A</span>;
  }
  return <Badge variant={statusBadgeVariant(normalized)} label={label || formatAdlcState(normalized)} />;
}

export function StageDot({ status, label }: { status: string; label: string }) {
  const normalized = (status || 'pending').toLowerCase();
  return (
    <StatusDot
      variant={statusDotVariant(normalized)}
      label={label}
      isPulsing={normalized === 'running'}
    />
  );
}
