import { useCallback, useMemo } from 'react';
import { Job, JobsFilter } from '@/types/jobs';
import { useVisiblePolling } from './useVisiblePolling';

const POLL_VISIBLE_MS = 2_000;
const POLL_HIDDEN_MS = 30_000;


function buildQuery(filter: JobsFilter): string {
  const params = new URLSearchParams();
  if (filter.repo_key) params.set('repo_key', filter.repo_key);
  if (filter.job_type) params.set('job_type', filter.job_type);
  if (filter.status) params.set('status', filter.status);
  if (filter.limit !== undefined) params.set('limit', String(filter.limit));
  const qs = params.toString();
  return qs ? `?${qs}` : '';
}


/**
 * Polling list of jobs.
 *
 * Defaults to 2s polling while the page is visible, 30s when hidden.
 * Re-fetches when any filter field changes. Returns `data=null` until
 * the first successful response; thereafter holds the most recent
 * snapshot through subsequent error states.
 */
export function useJobs(filter: JobsFilter = {}) {
  // Stable string key so the dep array is comparable.
  const filterKey = useMemo(
    () => `${filter.repo_key ?? ''}|${filter.job_type ?? ''}|${filter.status ?? ''}|${filter.limit ?? ''}`,
    [filter.repo_key, filter.job_type, filter.status, filter.limit],
  );

  const fetcher = useCallback(async (signal: AbortSignal): Promise<Job[]> => {
    const resp = await fetch(`/api/jobs${buildQuery(filter)}`, { signal });
    if (!resp.ok) {
      throw new Error(`GET /api/jobs ${resp.status}`);
    }
    return (await resp.json()) as Job[];
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterKey]);

  return useVisiblePolling<Job[]>(fetcher, {
    intervalMs: POLL_VISIBLE_MS,
    hiddenIntervalMs: POLL_HIDDEN_MS,
    deps: [filterKey],
  });
}


/** Single-job detail polling. */
export function useJob(jobId: string | null) {
  const fetcher = useCallback(async (signal: AbortSignal): Promise<Job | null> => {
    if (!jobId) return null;
    const resp = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, { signal });
    if (resp.status === 404) return null;
    if (!resp.ok) {
      throw new Error(`GET /api/jobs/${jobId} ${resp.status}`);
    }
    return (await resp.json()) as Job;
  }, [jobId]);

  return useVisiblePolling<Job | null>(fetcher, {
    intervalMs: POLL_VISIBLE_MS,
    hiddenIntervalMs: POLL_HIDDEN_MS,
    enabled: !!jobId,
    deps: [jobId],
  });
}
