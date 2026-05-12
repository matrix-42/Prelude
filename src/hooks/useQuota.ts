import { useCallback } from 'react';
import { QuotaEntry } from '@/types/jobs';
import { useVisiblePolling } from './useVisiblePolling';


/**
 * Quota banner data. Polls every 30s while visible, 5min when hidden.
 *
 * `data` is the array of UNAVAILABLE providers — empty array means
 * everything is healthy. The banner component should render iff
 * data && data.length > 0.
 */
export function useQuota() {
  const fetcher = useCallback(async (signal: AbortSignal): Promise<QuotaEntry[]> => {
    const resp = await fetch('/api/quota', { signal });
    if (!resp.ok) {
      throw new Error(`GET /api/quota ${resp.status}`);
    }
    return (await resp.json()) as QuotaEntry[];
  }, []);

  return useVisiblePolling<QuotaEntry[]>(fetcher, {
    intervalMs: 30_000,
    hiddenIntervalMs: 5 * 60_000,
  });
}
