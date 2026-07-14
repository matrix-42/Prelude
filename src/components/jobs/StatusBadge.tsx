import React from 'react';
import { JobStatus } from '@/types/jobs';
import { RateLimitCountdown } from './RateLimitCountdown';

// C1: semantic status tokens (light+dark handled by the token values in
// globals.css — no more raw gray-*/blue-* + dark: pairs).
// CR-004: text uses the contrast-safe -fg tokens (>=4.5:1 on the soft bg);
// CANCELLED uses text-muted (not the sub-contrast disabled ink).
const STATUS_CLASSES: Record<JobStatus, string> = {
  PENDING:      'bg-[color:var(--surface-3)] text-[color:var(--text-default)]',
  RUNNING:      'bg-[color:var(--info-soft)] text-[color:var(--info-fg)]',
  RATE_LIMITED: 'bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)]',
  COMPLETED:    'bg-[color:var(--success-soft)] text-[color:var(--success-fg)]',
  FAILED:       'bg-[color:var(--danger-soft)] text-[color:var(--danger-fg)]',
  CANCELLED:    'bg-[color:var(--surface-3)] text-[color:var(--text-muted)] line-through',
};

const STATUS_LABELS: Record<JobStatus, string> = {
  PENDING:      'pending',
  RUNNING:      'running',
  RATE_LIMITED: 'rate-limited',
  COMPLETED:    'completed',
  FAILED:       'failed',
  CANCELLED:    'cancelled',
};

export function StatusBadge({
  status,
  retryAt,
}: {
  status: JobStatus;
  /** When status==RATE_LIMITED, render an inline countdown to retry_at. */
  retryAt?: string | null;
}) {
  return (
    <span
      data-testid="status-badge"
      data-status={status}
      className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded text-xs font-medium ${STATUS_CLASSES[status]}`}
    >
      <span>{STATUS_LABELS[status]}</span>
      {status === 'RATE_LIMITED' && retryAt && (
        <span className="opacity-80">·</span>
      )}
      {status === 'RATE_LIMITED' && retryAt && (
        <RateLimitCountdown retryAt={retryAt} prefix="" />
      )}
    </span>
  );
}
