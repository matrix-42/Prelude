'use client';

import React, { useState } from 'react';
import { Job, JobStatus, JobType } from '@/types/jobs';
import { StatusBadge } from './StatusBadge';
import { ProgressBar } from './ProgressBar';
import { RelativeTime } from './RelativeTime';
import { repoLabel } from '@/utils/repoLabel';


type StatusFilter = 'all' | 'active' | 'completed' | 'failed';

const ACTIVE_STATUSES: JobStatus[] = ['PENDING', 'RUNNING', 'RATE_LIMITED'];


function formatDuration(start: string | null, end: string | null): string {
  if (!start) return '—';
  const startMs = Date.parse(start);
  const endMs = end ? Date.parse(end) : Date.now();
  const sec = Math.max(0, Math.round((endMs - startMs) / 1000));
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  const remSec = sec % 60;
  if (min < 60) return `${min}m ${remSec}s`;
  const hr = Math.floor(min / 60);
  return `${hr}h ${min % 60}m`;
}


export interface JobsTableProps {
  jobs: Job[];
  onRowClick?: (job: Job) => void;
  /** Show the "Repo" column. Hide it when the table is already scoped
   *  to one repo (e.g. on the repo page's RecentJobsList). */
  showRepoColumn?: boolean;
  /** Show built-in filter chips above the table. Defaults to true on
   *  the global view. */
  showFilters?: boolean;
  /**
   * Deep-link seed for the status chips (?status=… on /activity?tab=jobs,
   * e.g. the QuotaBanner's RATE_LIMITED link). Accepts a chip name
   * (all/active/completed/failed) or a raw job status, mapped onto the
   * nearest chip (RATE_LIMITED/RUNNING/PENDING → active).
   */
  initialStatus?: string;
}

/** Map a chip name or raw job status onto the chip model. */
function toStatusFilter(v: string): StatusFilter | null {
  const s = v.toLowerCase();
  if (s === 'all' || s === 'active' || s === 'completed' || s === 'failed') {
    return s as StatusFilter;
  }
  const raw = v.toUpperCase();
  if (ACTIVE_STATUSES.includes(raw as JobStatus)) return 'active';
  if (raw === 'COMPLETED') return 'completed';
  if (raw === 'FAILED') return 'failed';
  return null;
}


/** Skeleton row used while the first fetch is in flight. Same height
 *  as data rows so the page doesn't jump. */
function SkeletonRow({ showRepoColumn }: { showRepoColumn: boolean }) {
  const ncols = showRepoColumn ? 7 : 6;
  return (
    <tr data-testid="skeleton-row">
      {Array.from({ length: ncols }).map((_, i) => (
        <td key={i} className="px-3 py-2">
          <div className="h-4 bg-[color:var(--surface-3)] rounded animate-pulse" />
        </td>
      ))}
    </tr>
  );
}


export function JobsTable({
  jobs,
  onRowClick,
  showRepoColumn = true,
  showFilters = true,
  initialStatus,
}: JobsTableProps) {
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');
  const [typeFilter, setTypeFilter] = useState<JobType | 'all'>('all');
  const [repoQuery, setRepoQuery] = useState('');

  // Deep-link seed arrives after mount (read from the URL in an effect
  // upstream), so respond to changes rather than only the first render.
  React.useEffect(() => {
    if (!initialStatus) return;
    const mapped = toStatusFilter(initialStatus);
    if (mapped) setStatusFilter(mapped);
  }, [initialStatus]);

  const filtered = jobs.filter(job => {
    if (statusFilter === 'active' && !ACTIVE_STATUSES.includes(job.status)) return false;
    if (statusFilter === 'completed' && job.status !== 'COMPLETED') return false;
    if (statusFilter === 'failed' && job.status !== 'FAILED') return false;
    if (typeFilter !== 'all' && job.job_type !== typeFilter) return false;
    if (repoQuery && !job.repo_key.toLowerCase().includes(repoQuery.toLowerCase())) return false;
    return true;
  });

  return (
    <div className="space-y-3">
      {showFilters && (
        <div className="flex flex-wrap items-center gap-2">
          {(['all', 'active', 'completed', 'failed'] as StatusFilter[]).map(f => (
            <button
              key={f}
              type="button"
              data-testid={`filter-status-${f}`}
              data-active={statusFilter === f}
              onClick={() => setStatusFilter(f)}
              className={
                'px-2 py-1 text-xs rounded border ' +
                (statusFilter === f
                  ? 'bg-[color:var(--accent)] text-[color:var(--on-accent)] border-[color:var(--accent)]'
                  : 'bg-transparent border-[color:var(--border-default)] text-[color:var(--text-default)] hover:bg-[color:var(--surface-hover)]')
              }
            >
              {f}
            </button>
          ))}
          <select
            data-testid="filter-type"
            value={typeFilter}
            onChange={e => setTypeFilter(e.target.value as JobType | 'all')}
            className="ml-2 px-2 py-1 text-xs border rounded bg-transparent border-[color:var(--border-default)]"
          >
            <option value="all">All types</option>
            <option value="GENERATE_WIKI">GENERATE_WIKI</option>
            <option value="STALE_UPDATE">STALE_UPDATE</option>
          </select>
          {showRepoColumn && (
            <input
              data-testid="filter-repo"
              type="search"
              placeholder="Filter by repo..."
              value={repoQuery}
              onChange={e => setRepoQuery(e.target.value)}
              className="ml-auto px-2 py-1 text-xs border rounded bg-transparent border-[color:var(--border-default)] w-48"
            />
          )}
        </div>
      )}

      <div className="overflow-x-auto rounded border border-[color:var(--border-subtle)]">
        <table className="min-w-full divide-y divide-[color:var(--border-subtle)] text-sm">
          <thead className="bg-[color:var(--surface-2)] text-xs uppercase tracking-wider text-[color:var(--text-muted)]">
            <tr>
              <th className="px-3 py-2 text-left">Job ID</th>
              {showRepoColumn && <th className="px-3 py-2 text-left">Repo</th>}
              <th className="px-3 py-2 text-left">Type</th>
              <th className="px-3 py-2 text-left">Status</th>
              <th className="px-3 py-2 text-left">Started</th>
              <th className="px-3 py-2 text-left">Duration</th>
              <th className="px-3 py-2 text-left">Step / Progress</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[color:var(--border-subtle)]">
            {jobs.length === 0 ? (
              <>
                <SkeletonRow showRepoColumn={showRepoColumn} />
                <SkeletonRow showRepoColumn={showRepoColumn} />
                <SkeletonRow showRepoColumn={showRepoColumn} />
              </>
            ) : filtered.length === 0 ? (
              <tr>
                <td
                  data-testid="no-matches"
                  colSpan={showRepoColumn ? 7 : 6}
                  className="px-3 py-8 text-center text-[color:var(--text-muted)]"
                >
                  No jobs match the current filter.
                </td>
              </tr>
            ) : (
              filtered.map(job => (
                <tr
                  key={job.job_id}
                  data-testid="job-row"
                  data-job-id={job.job_id}
                  onClick={() => onRowClick?.(job)}
                  className={
                    'hover:bg-[color:var(--surface-hover)] ' +
                    (onRowClick ? 'cursor-pointer' : '')
                  }
                >
                  <td className="px-3 py-2 font-mono text-sm text-[color:var(--text-muted)]">
                    {job.job_id.slice(0, 8)}…
                  </td>
                  {showRepoColumn && (
                    <td className="px-3 py-2 text-sm" title={job.repo_key}>
                      {/* U7c: block wrapper with a width cap — in an auto-layout
                          table `truncate` alone never bites, and one long value
                          forces whole-page horizontal scrolling. */}
                      <div className="max-w-[12rem] truncate">{repoLabel(job.repo_key)}</div>
                    </td>
                  )}
                  <td className="px-3 py-2 text-sm">{job.job_type}</td>
                  <td className="px-3 py-2">
                    <StatusBadge status={job.status} retryAt={job.retry_at} />
                  </td>
                  <td className="px-3 py-2 text-sm text-[color:var(--text-muted)]">
                    <RelativeTime iso={job.started_at ?? job.created_at} />
                  </td>
                  <td className="px-3 py-2 text-sm text-[color:var(--text-muted)]">
                    {formatDuration(job.started_at, job.completed_at)}
                  </td>
                  <td className="px-3 py-2 w-64">
                    {/* U7c: cap + tooltip — long step text must truncate inside
                        the cell, never widen the table past the page. */}
                    <div
                      className="max-w-[18rem] truncate text-sm text-[color:var(--text-default)]"
                      title={job.progress.current_step || undefined}
                    >
                      {job.progress.current_step || '—'}
                    </div>
                    {job.progress.pages_total > 0 && (
                      <div className="mt-1">
                        <ProgressBar
                          pct={job.progress.pct}
                          label={`${job.progress.pages_completed}/${job.progress.pages_total} pages`}
                        />
                      </div>
                    )}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
