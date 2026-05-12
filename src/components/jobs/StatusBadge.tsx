import React from 'react';
import { JobStatus } from '@/types/jobs';
import { RateLimitCountdown } from './RateLimitCountdown';

const STATUS_CLASSES: Record<JobStatus, string> = {
  PENDING:      'bg-gray-200 text-gray-800 dark:bg-gray-700 dark:text-gray-200',
  RUNNING:      'bg-blue-100 text-blue-800 dark:bg-blue-900/40 dark:text-blue-300',
  RATE_LIMITED: 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300',
  COMPLETED:    'bg-green-100 text-green-800 dark:bg-green-900/40 dark:text-green-300',
  FAILED:       'bg-red-100 text-red-800 dark:bg-red-900/40 dark:text-red-300',
  CANCELLED:    'bg-gray-200 text-gray-600 dark:bg-gray-700 dark:text-gray-400 line-through',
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
