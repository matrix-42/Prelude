'use client';

import React, { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { Job } from '@/types/jobs';
import { useJob } from '@/hooks/useJobs';
import { StatusBadge } from './StatusBadge';
import { ProgressBar } from './ProgressBar';
import { RelativeTime } from './RelativeTime';
import { RateLimitCountdown } from './RateLimitCountdown';
import { EventTimeline } from './EventTimeline';
import { cancelJob, resumeJob, retryJob } from '@/utils/jobActions';


export interface JobDetailDrawerProps {
  jobId: string | null;
  onClose: () => void;
  /** Called after a successful Retry so the parent can navigate / refresh. */
  onRetried?: (newJobId: string) => void;
}


/** Stable rendering of any value as JSON for the params block. */
function prettyJson(v: unknown): string {
  try { return JSON.stringify(v, null, 2); } catch { return String(v); }
}


export function JobDetailDrawer({ jobId, onClose, onRetried }: JobDetailDrawerProps) {
  const { data: job, error, refresh } = useJob(jobId);
  const [actionPending, setActionPending] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  // Close on Escape.
  useEffect(() => {
    if (!jobId) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [jobId, onClose]);

  if (!jobId) return null;

  if (typeof document === 'undefined') return null;
  return createPortal(
    <div
      data-testid="job-detail-drawer"
      data-job-id={jobId}
      className="fixed inset-0 z-40 flex pointer-events-none"
    >
      {/* Backdrop. Click-through dismiss. */}
      <div
        data-testid="drawer-backdrop"
        onClick={onClose}
        className="flex-1 bg-black/30 pointer-events-auto"
      />
      {/* Panel. */}
      <aside className="w-[36rem] max-w-full bg-[color:var(--surface-1)] shadow-xl border-l border-[color:var(--border-subtle)] pointer-events-auto overflow-y-auto">
        <header className="sticky top-0 bg-[color:var(--surface-1)] border-b border-[color:var(--border-subtle)] px-4 py-3 flex items-center gap-2">
          <h2 className="text-sm font-semibold text-[color:var(--text-default)] truncate flex-1">
            Job <span className="font-mono">{jobId.slice(0, 8)}…</span>
          </h2>
          {job && <StatusBadge status={job.status} retryAt={job.retry_at} />}
          <button
            type="button"
            data-testid="drawer-close"
            onClick={onClose}
            aria-label="Close"
            className="ml-2 px-2 text-[color:var(--text-muted)] hover:text-[color:var(--text-strong)]"
          >
            ×
          </button>
        </header>

        {error && !job && (
          <div data-testid="drawer-error" className="px-4 py-3 text-sm text-[color:var(--danger-fg)]">
            Couldn&apos;t load job: {error}
          </div>
        )}

        {job && (
          <>
            {job.status === 'RATE_LIMITED' && job.retry_at && (
              <RateLimitBanner retryAt={job.retry_at} />
            )}
            {/* EXACT match: 'poison_pill' is the rate-limit-requeue cap.
                'poison_pill_after_resume' is a crash/rescue loop — waiting
                for a rate-limit reset would be the WRONG advice there. */}
            {job.status === 'FAILED' && job.error === 'poison_pill' && (
              <PoisonPillBanner />
            )}
            <SummarySection job={job} />
            <ActionsSection
              job={job}
              pending={actionPending}
              setPending={setActionPending}
              setError={setActionError}
              onRetried={onRetried}
              onAfterAction={refresh}
            />
            {actionError && (
              <div
                data-testid="drawer-action-error"
                className="mx-4 mb-3 px-3 py-2 text-xs rounded border border-[color:var(--danger)]/30 bg-[color:var(--danger-soft)] text-[color:var(--danger-fg)]"
              >
                {actionError}
              </div>
            )}
            <ProgressSection job={job} />
            <ParamsSection job={job} />
            <section className="px-4 py-3 border-t border-[color:var(--border-subtle)]">
              <h3 className="text-xs uppercase tracking-wider text-[color:var(--text-muted)] mb-2">
                Event timeline
              </h3>
              <EventTimeline jobId={job.job_id} />
            </section>
          </>
        )}
      </aside>
    </div>,
    document.body,
  );
}


function RateLimitBanner({ retryAt }: { retryAt: string }) {
  return (
    <div
      data-testid="rate-limit-banner"
      role="status"
      className="mx-4 mt-3 mb-1 px-3 py-2.5 rounded border border-[color:var(--warning)]/30 bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)] text-xs flex items-center gap-2"
    >
      <span aria-hidden>⏳</span>
      <span className="flex-1">
        Rate-limited. Will auto-resume in{' '}
        <RateLimitCountdown
          retryAt={retryAt}
          prefix=""
          duePrefix="now"
        />
        .
      </span>
    </div>
  );
}


/** Recovery hint for a job the poison-pill cap routed to FAILED after
 * repeated rate-limit interruptions. The failure is NOT data loss: every
 * completed page is on disk, and Retry resumes from where it left off —
 * this banner turns that tribal knowledge into UI. */
function PoisonPillBanner() {
  return (
    <div
      data-testid="poison-pill-banner"
      role="status"
      className="mx-4 mt-3 mb-1 px-3 py-2.5 rounded border border-[color:var(--warning)]/30 bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)] text-xs flex items-center gap-2"
    >
      <span aria-hidden>⏸️</span>
      <span className="flex-1">
        Stopped after repeated rate-limit interruptions. Completed work is
        safe on disk — once your rate limit resets, click Retry to continue
        from where it left off.
      </span>
    </div>
  );
}


function SummarySection({ job }: { job: Job }) {
  return (
    <section className="px-4 py-3 border-b border-[color:var(--border-subtle)] grid grid-cols-2 gap-y-1 gap-x-3 text-xs">
      <span className="text-[color:var(--text-muted)]">job_id</span>
      <span className="font-mono break-all">{job.job_id}</span>
      <span className="text-[color:var(--text-muted)]">repo</span>
      <span className="font-mono break-all">{job.repo_key}</span>
      <span className="text-[color:var(--text-muted)]">type</span>
      <span>{job.job_type}</span>
      <span className="text-[color:var(--text-muted)]">trigger</span>
      <span>{job.trigger}</span>
      <span className="text-[color:var(--text-muted)]">priority</span>
      <span>{['URGENT', 'HIGH', 'NORMAL'][job.priority] ?? job.priority}</span>
      <span className="text-[color:var(--text-muted)]">provider</span>
      <span>{job.provider}</span>
      <span className="text-[color:var(--text-muted)]">created</span>
      <span><RelativeTime iso={job.created_at} /></span>
      <span className="text-[color:var(--text-muted)]">started</span>
      <span><RelativeTime iso={job.started_at} /></span>
      <span className="text-[color:var(--text-muted)]">completed</span>
      <span><RelativeTime iso={job.completed_at} /></span>
      {job.retry_at && (
        <>
          <span className="text-[color:var(--text-muted)]">retry_at</span>
          <span><RelativeTime iso={job.retry_at} /></span>
        </>
      )}
      {job.retry_count > 0 && (
        <>
          <span className="text-[color:var(--text-muted)]">retry_count</span>
          <span>{job.retry_count}</span>
        </>
      )}
      {job.requeue_count > 0 && (
        <>
          <span className="text-[color:var(--text-muted)]">requeue_count</span>
          <span>{job.requeue_count}</span>
        </>
      )}
      {job.error && (
        <>
          <span className="text-[color:var(--text-muted)] col-span-2 mt-1">error</span>
          <pre
            data-testid="drawer-error-message"
            className="col-span-2 px-2 py-1 rounded bg-[color:var(--danger-soft)] text-[color:var(--danger-fg)] whitespace-pre-wrap break-all"
          >
            {job.error}
          </pre>
        </>
      )}
    </section>
  );
}


function ProgressSection({ job }: { job: Job }) {
  return (
    <section className="px-4 py-3 border-b border-[color:var(--border-subtle)] space-y-2">
      <h3 className="text-xs uppercase tracking-wider text-[color:var(--text-muted)]">Progress</h3>
      <div className="text-sm text-[color:var(--text-default)]">
        {job.progress.current_step || '—'}
      </div>
      {job.progress.pages_total > 0 && (
        <>
          <ProgressBar
            pct={job.progress.pct}
            label={`${job.progress.pages_completed} of ${job.progress.pages_total} pages`}
          />
          <div className="text-xs text-[color:var(--text-muted)]">
            {job.progress.pages_completed} of {job.progress.pages_total} pages
          </div>
        </>
      )}
    </section>
  );
}


function ParamsSection({ job }: { job: Job }) {
  // The list endpoint returns a `progress` summary but not raw params.
  // The detail endpoint we read is from /api/jobs/{id} which currently
  // also doesn't expose `params` (only the progress + state). When the
  // backend exposes them, this section renders. For now show a
  // collapsed placeholder so the drawer layout is stable.
  const raw = (job as unknown as { params?: unknown }).params;
  if (raw === undefined) return null;
  return (
    <section className="px-4 py-3 border-b border-[color:var(--border-subtle)]">
      <h3 className="text-xs uppercase tracking-wider text-[color:var(--text-muted)] mb-2">Params</h3>
      <pre
        data-testid="drawer-params"
        className="text-xs font-mono p-2 rounded bg-[color:var(--surface-2)] overflow-x-auto"
      >
        {prettyJson(raw)}
      </pre>
    </section>
  );
}


function ActionsSection({
  job,
  pending,
  setPending,
  setError,
  onRetried,
  onAfterAction,
}: {
  job: Job;
  pending: boolean;
  setPending: (b: boolean) => void;
  setError: (s: string | null) => void;
  onRetried?: (newJobId: string) => void;
  onAfterAction: () => void;
}) {
  const cancellable = ['PENDING', 'RUNNING', 'RATE_LIMITED'].includes(job.status);
  const resumable = job.status === 'RATE_LIMITED';
  const retryable = ['FAILED', 'CANCELLED', 'COMPLETED'].includes(job.status);

  const wrap = async (fn: () => Promise<{ ok: boolean; error?: string }>) => {
    setPending(true);
    setError(null);
    try {
      const r = await fn();
      if (!r.ok) setError(r.error ?? 'Action failed');
      onAfterAction();
    } finally {
      setPending(false);
    }
  };

  return (
    <section className="px-4 py-3 border-b border-[color:var(--border-subtle)] flex flex-wrap gap-2">
      {cancellable && (
        <button
          type="button"
          data-testid="drawer-cancel"
          disabled={pending}
          onClick={() => wrap(() => cancelJob(job.job_id))}
          className="px-3 py-1 text-xs rounded border border-[color:var(--border-default)] hover:bg-[color:var(--surface-hover)] disabled:opacity-50"
        >
          Cancel
        </button>
      )}
      {resumable && (
        <button
          type="button"
          data-testid="drawer-resume"
          disabled={pending}
          onClick={() => wrap(() => resumeJob(job.job_id))}
          className="px-3 py-1 text-xs rounded border border-[color:var(--accent)] text-[color:var(--accent-fg)] hover:bg-[color:var(--accent-soft)] disabled:opacity-50"
        >
          Resume now
        </button>
      )}
      {retryable && (
        <button
          type="button"
          data-testid="drawer-retry"
          disabled={pending}
          onClick={async () => {
            setPending(true);
            setError(null);
            const r = await retryJob(job);
            setPending(false);
            if (r.ok) {
              onRetried?.(r.job_id);
              onAfterAction();
            } else if ('conflict' in r) {
              setError(
                `An active job for this repo exists (${r.conflict.existing_job_id.slice(0, 8)}…) with different params.`,
              );
            } else {
              setError(r.error);
            }
          }}
          className="px-3 py-1 text-xs rounded border border-[color:var(--border-default)] hover:bg-[color:var(--surface-hover)] disabled:opacity-50"
        >
          Retry
        </button>
      )}
    </section>
  );
}
