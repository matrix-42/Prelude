import { useCallback } from 'react';
import { JobType, Schedule } from '@/types/jobs';
import { useVisiblePolling } from './useVisiblePolling';


/**
 * Schedules list. Doesn't change often, so polling is slow (30s).
 * Mutations (PUT/DELETE) call refresh() to pick up changes faster.
 */
export function useSchedules() {
  const fetcher = useCallback(async (signal: AbortSignal): Promise<Schedule[]> => {
    const resp = await fetch('/api/schedules', { signal });
    if (!resp.ok) {
      throw new Error(`GET /api/schedules ${resp.status}`);
    }
    return (await resp.json()) as Schedule[];
  }, []);

  return useVisiblePolling<Schedule[]>(fetcher, {
    intervalMs: 30_000,
    hiddenIntervalMs: 5 * 60_000,
  });
}


export interface SchedulePatch {
  cron?: string;
  enabled?: boolean;
}


export async function updateSchedule(
  jobType: JobType, repoKey: string, patch: SchedulePatch,
): Promise<{ ok: boolean; error?: { error: string; cron?: string; message?: string } }> {
  const resp = await fetch(
    `/api/schedules/${encodeURIComponent(jobType)}/${encodeURIComponent(repoKey)}`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    },
  );
  if (resp.status === 422) {
    const body = await resp.json();
    return { ok: false, error: body.detail };
  }
  if (!resp.ok) {
    return { ok: false, error: { error: `HTTP ${resp.status}` } };
  }
  return { ok: true };
}


export async function deleteSchedule(jobType: JobType, repoKey: string): Promise<boolean> {
  const resp = await fetch(
    `/api/schedules/${encodeURIComponent(jobType)}/${encodeURIComponent(repoKey)}`,
    { method: 'DELETE' },
  );
  return resp.ok;
}
