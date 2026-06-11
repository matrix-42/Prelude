/**
 * Wire types matching the backend's job-system endpoints.
 *
 * Source of truth: api/api.py + api/job_model.py. Keep in sync — when
 * the backend response changes, fix the type here in the same PR.
 */

export type JobType = 'GENERATE_WIKI' | 'STALE_UPDATE';
// Future: 'FAQ_UPDATE' | 'CORRECTIONS'

export type JobStatus =
  | 'PENDING'
  | 'RUNNING'
  | 'RATE_LIMITED'
  | 'COMPLETED'
  | 'FAILED'
  | 'CANCELLED';

export type JobTrigger =
  | 'MANUAL'
  | 'SCHEDULED'
  | 'RATE_LIMIT_RESUME'
  | 'RETRY';

// Priority enum: 0=URGENT, 1=HIGH, 2=NORMAL.
export type JobPriority = 0 | 1 | 2;

/** /api/jobs and /api/jobs/{id} response shape. */
export interface Job {
  job_id: string;
  job_type: JobType;
  repo_key: string;
  status: JobStatus;
  trigger: JobTrigger;
  priority: JobPriority;
  provider: string;
  retry_count: number;
  requeue_count: number;
  error: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  retry_at: string | null;
  progress: JobProgress;
  /** Job params dict (includes branch for branch-aware attach). The
   *  /api/jobs list + detail endpoints serialize this; only the
   *  branch-relevant subset is typed here. */
  params?: { branch?: string | null; [k: string]: unknown };
}

export interface JobProgress {
  steps_total: number;
  steps_done: number;
  current_step: string;
  pages_total: number;
  pages_completed: number;
  pct: number;
}

/** /api/jobs/{id}/events response shape. */
export interface JobEvent {
  id: number;
  ts: string;
  kind: 'transition' | 'progress' | 'rollback' | 'error' | 'step';
  payload: string;   // JSON-encoded; parse in the consumer
}

/** Decoded event payload (after JSON.parse). Best-effort union. */
export interface TransitionPayload {
  from?: JobStatus;
  to?: JobStatus;
  reason?: string | null;
}

/** /api/schedules response shape. */
export interface Schedule {
  id: number;
  job_type: JobType;
  repo_key: string;
  cron: string;
  enabled: boolean;
  params: string;       // JSON-encoded
  last_fired: string | null;
}

/** /api/quota response shape — empty array means all healthy. */
export interface QuotaEntry {
  provider: string;
  available: false;     // by spec, only unavailable rows are returned
  reset_at: string | null;
}

/** Job-list filter parameters for `useJobs`. */
export interface JobsFilter {
  repo_key?: string;
  job_type?: JobType;
  status?: JobStatus;
  limit?: number;
}

/** Response shape for the 409 idempotency-conflict on POST /api/wiki/generate
 *  and POST /api/jobs/trigger/{type}. */
export interface IdempotencyConflict {
  detail: {
    error: 'idempotency_conflict';
    existing_job_id: string;
    existing_params: Record<string, unknown>;
  };
}
