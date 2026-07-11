import { describe, it, expect, vi, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useVisiblePolling } from '@/hooks/useVisiblePolling';

// This hook drives every live-polling surface (jobs, schedules, quota,
// projects) — a bug here shows up as stale/looping UI, so the core cycle is
// pinned: immediate fetch, interval poll, enabled gate, error backoff,
// AbortError silence, refresh, and unmount cleanup. Fake timers + the async
// timer API flush the fetcher promises deterministically.

afterEach(() => { vi.useRealTimers(); });

function setup<T>(
  fetcher: (s: AbortSignal) => Promise<T>,
  opts: Parameters<typeof useVisiblePolling>[1],
) {
  return renderHook(() => useVisiblePolling(fetcher, opts));
}

async function flush(ms = 0) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

describe('useVisiblePolling', () => {
  it('fetches immediately on mount and exposes the result', async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue('A');
    const { result } = setup(fetcher, { intervalMs: 1000 });
    await flush();
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(result.current.data).toBe('A');
    expect(result.current.isLoading).toBe(false);
    expect(result.current.error).toBeNull();
  });

  it('polls again after intervalMs', async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue('A');
    setup(fetcher, { intervalMs: 1000 });
    await flush();
    expect(fetcher).toHaveBeenCalledTimes(1);
    await flush(1000);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('does not fetch while disabled', async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue('A');
    setup(fetcher, { intervalMs: 1000, enabled: false });
    await flush(3000);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it('surfaces errors and backs off 2× before the next poll', async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockRejectedValue(new Error('boom'));
    const { result } = setup(fetcher, { intervalMs: 1000, maxBackoffMs: 100_000 });
    await flush();
    expect(result.current.error).toBe('boom');
    expect(fetcher).toHaveBeenCalledTimes(1);
    // One failure → next delay is base×2 = 2000ms, so nothing fires at 1000ms…
    await flush(1000);
    expect(fetcher).toHaveBeenCalledTimes(1);
    // …but does at 2000ms.
    await flush(1000);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('clears the error and snaps back to base interval after a success', async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn()
      .mockRejectedValueOnce(new Error('boom'))
      .mockResolvedValue('A');
    const { result } = setup(fetcher, { intervalMs: 1000, maxBackoffMs: 100_000 });
    await flush();               // call 1: fails
    expect(result.current.error).toBe('boom');
    await flush(2000);           // call 2 at base×2: succeeds
    expect(result.current.error).toBeNull();
    expect(result.current.data).toBe('A');
    // Back to base: next poll at 1000ms (not 2000ms).
    await flush(1000);
    expect(fetcher).toHaveBeenCalledTimes(3);
  });

  it('does not surface an AbortError', async () => {
    vi.useFakeTimers();
    const err = new Error('aborted');
    err.name = 'AbortError';
    const fetcher = vi.fn().mockRejectedValue(err);
    const { result } = setup(fetcher, { intervalMs: 1000 });
    await flush();
    expect(result.current.error).toBeNull();
  });

  it('refresh() forces an immediate refetch', async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue('A');
    const { result } = setup(fetcher, { intervalMs: 100_000 });
    await flush();
    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => { result.current.refresh(); await vi.advanceTimersByTimeAsync(0); });
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('stops polling after unmount', async () => {
    vi.useFakeTimers();
    const fetcher = vi.fn().mockResolvedValue('A');
    const { unmount } = setup(fetcher, { intervalMs: 1000 });
    await flush();
    expect(fetcher).toHaveBeenCalledTimes(1);
    unmount();
    await flush(5000);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
});
