import { useCallback } from 'react';
import { JobEvent } from '@/types/jobs';
import { useVisiblePolling } from './useVisiblePolling';


/**
 * Event timeline for a single job. Polls slightly faster than
 * `useJobs` (2s) since the drawer is the focused view.
 */
export function useJobEvents(jobId: string | null, limit: number = 200) {
  const fetcher = useCallback(async (signal: AbortSignal): Promise<JobEvent[]> => {
    if (!jobId) return [];
    const resp = await fetch(
      `/api/jobs/${encodeURIComponent(jobId)}/events?limit=${limit}`,
      { signal },
    );
    if (resp.status === 404) return [];
    if (!resp.ok) {
      throw new Error(`GET /api/jobs/${jobId}/events ${resp.status}`);
    }
    return (await resp.json()) as JobEvent[];
  }, [jobId, limit]);

  return useVisiblePolling<JobEvent[]>(fetcher, {
    intervalMs: 2_000,
    hiddenIntervalMs: 30_000,
    enabled: !!jobId,
    deps: [jobId, limit],
  });
}


/** Decode an event's JSON-encoded `payload` field. Best-effort —
 *  returns the raw string when parsing fails. */
export function parseEventPayload(event: JobEvent): unknown {
  try {
    return JSON.parse(event.payload);
  } catch {
    return event.payload;
  }
}
