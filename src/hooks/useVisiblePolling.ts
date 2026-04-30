import { useEffect, useRef, useState } from 'react';

/**
 * Visibility-aware polling hook with error backoff.
 *
 * - Polls every `intervalMs` while the page is visible.
 * - Switches to `hiddenIntervalMs` when the tab is hidden.
 * - Backs off exponentially on consecutive fetch failures
 *   (intervalMs → 2× → 4× → ... up to `maxBackoffMs`), snaps back to
 *   `intervalMs` on the next success.
 * - Calls `fetcher` immediately on mount and on every interval.
 * - `fetcher` errors are caught and surfaced via the `error` state;
 *   they don't crash the hook.
 *
 * Usage:
 *   const { data, isLoading, error } = useVisiblePolling(
 *     async (signal) => fetchJobs(filter, { signal }),
 *     { intervalMs: 2000, deps: [filterKey] }
 *   );
 *
 * The optional AbortSignal is passed to the fetcher; pass it to fetch
 * so an in-flight request is aborted when the next tick fires or the
 * component unmounts.
 */
export interface UseVisiblePollingOptions {
  intervalMs: number;
  hiddenIntervalMs?: number;
  maxBackoffMs?: number;
  /** Re-create the polling cycle when any of these values change. */
  deps?: React.DependencyList;
  /** Set to false to pause the hook (useful when a downstream filter is invalid). */
  enabled?: boolean;
}

export interface UseVisiblePollingResult<T> {
  data: T | null;
  isLoading: boolean;
  error: string | null;
  /** Force an immediate refetch, bypassing the schedule. */
  refresh: () => void;
}

const DEFAULT_HIDDEN = 30_000;
const DEFAULT_MAX_BACKOFF = 30_000;

export function useVisiblePolling<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  opts: UseVisiblePollingOptions,
): UseVisiblePollingResult<T> {
  const {
    intervalMs,
    hiddenIntervalMs = DEFAULT_HIDDEN,
    maxBackoffMs = DEFAULT_MAX_BACKOFF,
    deps = [],
    enabled = true,
  } = opts;

  const [data, setData] = useState<T | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // refs so the timer callback always sees the latest values without
  // re-creating the cycle.
  const failureCountRef = useRef(0);
  const visibleRef = useRef(
    typeof document === 'undefined' ? true : !document.hidden,
  );
  const refreshRequestRef = useRef(0);
  const [refreshTick, setRefreshTick] = useState(0);

  const refresh = () => {
    refreshRequestRef.current += 1;
    setRefreshTick(t => t + 1);
  };

  useEffect(() => {
    if (!enabled) return;

    let cancelled = false;
    let timeoutId: ReturnType<typeof setTimeout> | null = null;
    let abortController: AbortController | null = null;

    const tick = async () => {
      if (cancelled) return;
      abortController?.abort();
      abortController = new AbortController();
      try {
        const next = await fetcher(abortController.signal);
        if (cancelled) return;
        setData(next);
        setError(null);
        failureCountRef.current = 0;
      } catch (e: unknown) {
        if (cancelled) return;
        // AbortError is expected on cleanup — don't surface.
        if (e instanceof Error && e.name === 'AbortError') return;
        const message = e instanceof Error ? e.message : String(e);
        setError(message);
        failureCountRef.current += 1;
      } finally {
        if (!cancelled) setIsLoading(false);
      }
      schedule();
    };

    const schedule = () => {
      if (cancelled) return;
      const failures = failureCountRef.current;
      const base = visibleRef.current ? intervalMs : hiddenIntervalMs;
      // 2^failures, but never less than `base` and never more than maxBackoffMs.
      const delay = Math.min(
        Math.max(base, base * 2 ** failures),
        maxBackoffMs,
      );
      timeoutId = setTimeout(tick, delay);
    };

    const onVisChange = () => {
      visibleRef.current = !document.hidden;
      // Trigger an immediate poll on becoming visible if data is stale.
      if (visibleRef.current && timeoutId) {
        clearTimeout(timeoutId);
        timeoutId = setTimeout(tick, 0);
      }
    };

    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisChange);
    }

    setIsLoading(true);
    tick();   // immediate first fetch

    return () => {
      cancelled = true;
      if (timeoutId) clearTimeout(timeoutId);
      abortController?.abort();
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisChange);
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, intervalMs, hiddenIntervalMs, maxBackoffMs, refreshTick, ...deps]);

  return { data, isLoading, error, refresh };
}
