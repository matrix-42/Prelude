import { describe, it, expect, vi, afterEach } from 'vitest';
import { renderHook, act, waitFor } from '@testing-library/react';
import React from 'react';
import ContextsProvider from '@/components/ContextsProvider';
import { useJobs } from '@/hooks/useJobs';
import { useJobEvents } from '@/hooks/useJobEvents';
import { useQuota } from '@/hooks/useQuota';
import { useSchedules } from '@/hooks/useSchedules';
import { useProcessedProjects } from '@/hooks/useProcessedProjects';

// The polling CYCLE is covered by useVisiblePolling.test.ts. These pin what
// each wrapper adds on top: the exact endpoint/query it builds and its
// special-case response handling.

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

type FetchImpl = () => Promise<{ ok: boolean; status?: number; json: () => Promise<unknown> }>;
const OK: FetchImpl = async () => ({ ok: true, status: 200, json: async () => [] });

function mockFetch(impl: FetchImpl = OK) {
  // Typed (url, init) signature so f.mock.calls[i][0] is a string for tsc.
  const fn = vi.fn((_url: string, _init?: RequestInit) => impl());
  vi.stubGlobal('fetch', fn);
  return fn;
}
async function flush(ms = 0) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

describe('useVisiblePolling wrappers — endpoint + query', () => {
  it('useJobs builds the /api/jobs query from every filter field', async () => {
    vi.useFakeTimers();
    const f = mockFetch();
    renderHook(() => useJobs({ repo_key: 'k1', job_type: 'STALE_UPDATE', status: 'RUNNING', limit: 5 }));
    await flush();
    const url = String(f.mock.calls[0][0]);
    expect(url.startsWith('/api/jobs?')).toBe(true);
    // Exact param set — no missing, no EXTRA params (codex: `contains` alone
    // would pass even if the hook leaked an unwanted param).
    const params = new URL('http://x' + url.slice('/api/jobs'.length)).searchParams;
    expect([...params.keys()].sort()).toEqual(['job_type', 'limit', 'repo_key', 'status']);
    expect(params.get('repo_key')).toBe('k1');
    expect(params.get('job_type')).toBe('STALE_UPDATE');
    expect(params.get('status')).toBe('RUNNING');
    expect(params.get('limit')).toBe('5');
  });

  it('useJobs with no filter hits /api/jobs with no query string', async () => {
    vi.useFakeTimers();
    const f = mockFetch();
    renderHook(() => useJobs());
    await flush();
    expect(f.mock.calls[0][0]).toBe('/api/jobs');
  });

  it('useQuota polls /api/quota', async () => {
    vi.useFakeTimers();
    const f = mockFetch();
    renderHook(() => useQuota());
    await flush();
    expect(f.mock.calls[0][0]).toBe('/api/quota');
  });

  it('useSchedules polls /api/schedules', async () => {
    vi.useFakeTimers();
    const f = mockFetch();
    renderHook(() => useSchedules());
    await flush();
    expect(f.mock.calls[0][0]).toBe('/api/schedules');
  });
});

describe('useJobEvents — jobId gate + 404 handling', () => {
  it('does not fetch when jobId is null (no network for an empty drawer)', async () => {
    // This pins the observable product contract (no request when there is no
    // job). Note: useJobEvents's fetcher ALSO self-guards on !jobId, so this
    // alone does not isolate the `enabled` mechanism — that gate is proven
    // independently in useVisiblePolling.test.ts ("does not fetch while
    // disabled") (codex review).
    vi.useFakeTimers();
    const f = mockFetch();
    renderHook(() => useJobEvents(null));
    await flush(3000);
    expect(f).not.toHaveBeenCalled();
  });

  it('fetches the job-scoped events endpoint with the limit', async () => {
    vi.useFakeTimers();
    const f = mockFetch();
    renderHook(() => useJobEvents('job 1/x', 50));
    await flush();
    const url = String(f.mock.calls[0][0]);
    expect(url).toBe(`/api/jobs/${encodeURIComponent('job 1/x')}/events?limit=50`);
  });

  it('treats 404 as an empty timeline, not an error', async () => {
    vi.useFakeTimers();
    mockFetch(async () => ({ ok: false, status: 404, json: async () => ({}) }));
    const { result } = renderHook(() => useJobEvents('j1'));
    await flush();
    expect(result.current.data).toEqual([]);
    expect(result.current.error).toBeNull();
  });
});

describe('useProcessedProjects — one-shot load', () => {
  // CR-003/CR-101 (sidebar-shell A): the hook now delegates to
  // ContextsProvider, so renders need the provider around them. The
  // fetch/error contract under test is unchanged — it just lives in the
  // provider now.
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <ContextsProvider>{children}</ContextsProvider>
  );

  it('loads /api/wiki/projects into data', async () => {
    const f = mockFetch(async () => ({ ok: true, json: async () => [{ id: 'a' }] }));
    const { result } = renderHook(() => useProcessedProjects(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(f.mock.calls[0][0]).toBe('/api/wiki/projects');
    expect(result.current.projects).toEqual([{ id: 'a' }]);
    expect(result.current.error).toBeNull();
  });

  it('surfaces an {error} payload and clears projects', async () => {
    mockFetch(async () => ({ ok: true, json: async () => ({ error: 'backend down' }) }));
    const { result } = renderHook(() => useProcessedProjects(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.error).toBe('backend down');
    expect(result.current.projects).toEqual([]);
  });

  it('surfaces a non-ok response as an error', async () => {
    mockFetch(async () => ({ ok: false, status: 500, statusText: 'Server Error', json: async () => ({}) }));
    const { result } = renderHook(() => useProcessedProjects(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.error).toMatch(/Server Error|500/);
    expect(result.current.projects).toEqual([]);
  });
});
