import { describe, it, expect, vi, afterEach } from 'vitest';
import { renderHook, act, waitFor } from '@testing-library/react';
import React from 'react';
import ContextsProvider, { useContexts } from '@/components/ContextsProvider';

// Overlapping-refresh ordering (branch risk review M1 + codex round 2).
// The provider is polled from timers, focus, deletes and schedule mutations,
// so several /api/wiki/projects fetches can be in flight at once. Ordering
// is by WRITE, not issuance — these tests pin the three poles:
//   1. a NEWER silent poll that FAILS must not invalidate an OLDER in-flight
//      success (codex round 2: the mount refresh lost the race to a failing
//      focus poll and the sidebar stayed empty);
//   2. once a newer response has written, a slower older response is dropped;
//   3. a pre-delete poll can't resurrect an optimistically removed card.

afterEach(() => vi.unstubAllGlobals());

type Pending = {
  resolve: (data: unknown) => void;
  reject: (e: unknown) => void;
  url: string;
  method: string;
};

/** fetch stub where every call parks until the test settles it. */
function deferredFetch() {
  const pending: Pending[] = [];
  const fn = vi.fn(
    (url: string, init?: RequestInit) =>
      new Promise((resolve, reject) => {
        pending.push({
          resolve: (data: unknown) =>
            resolve({ ok: true, statusText: 'OK', json: async () => data }),
          reject,
          url,
          method: init?.method ?? 'GET',
        });
      }),
  );
  vi.stubGlobal('fetch', fn);
  return pending;
}

const CTX = {
  id: 'github__alice__myrepo__en',
  owner: 'alice',
  repo: 'myrepo',
  name: 'alice/myrepo',
  repo_type: 'github',
  submittedAt: Date.UTC(2026, 0, 1),
  language: 'en',
  branch: 'main',
};

function mount() {
  return renderHook(() => useContexts(), {
    wrapper: ({ children }: { children: React.ReactNode }) => (
      <ContextsProvider>{children}</ContextsProvider>
    ),
  });
}

describe('ContextsProvider — overlapping refresh ordering', () => {
  it('a newer FAILED silent poll does not discard an older in-flight success', async () => {
    const pending = deferredFetch();
    const { result } = mount();
    await waitFor(() => expect(pending.length).toBe(1)); // mount refresh in flight

    act(() => { void result.current.refresh({ silent: true }); });
    await waitFor(() => expect(pending.length).toBe(2));

    // Newer silent poll fails FIRST (wrote nothing)…
    await act(async () => { pending[1].reject(new Error('network down')); });
    // …then the older mount refresh succeeds — it must still land.
    await act(async () => { pending[0].resolve([CTX]); });

    await waitFor(() => expect(result.current.contexts).toHaveLength(1));
    expect(result.current.error).toBeNull();
    expect(result.current.isLoading).toBe(false);
  });

  it('an explicit failure claims its ticket — an older late success cannot overwrite the error', async () => {
    const pending = deferredFetch();
    const { result } = mount();
    await waitFor(() => expect(pending.length).toBe(1)); // ticket 1 (slow)

    act(() => { void result.current.refresh(); });       // explicit, ticket 2
    await waitFor(() => expect(pending.length).toBe(2));

    // The newer EXPLICIT refresh fails — error + blank is a real write.
    await act(async () => { pending[1].reject(new Error('backend down')); });
    await waitFor(() => expect(result.current.error).toBe('backend down'));

    // The older request now succeeds late — it must NOT overwrite the
    // newer failure's visible state (write-ordering, codex round 3).
    await act(async () => { pending[0].resolve([CTX]); });
    expect(result.current.error).toBe('backend down');
    expect(result.current.contexts).toHaveLength(0);
  });

  it('a slower OLDER success cannot overwrite a newer applied result', async () => {
    const pending = deferredFetch();
    const { result } = mount();
    await waitFor(() => expect(pending.length).toBe(1)); // ticket 1 (slow)

    act(() => { void result.current.refresh({ silent: true }); });
    await waitFor(() => expect(pending.length).toBe(2)); // ticket 2 (fast)

    // Newer resolves first with the fresh list…
    await act(async () => { pending[1].resolve([CTX]); });
    await waitFor(() => expect(result.current.contexts).toHaveLength(1));
    // …then the older, stale response lands empty — must be dropped.
    await act(async () => { pending[0].resolve([]); });

    expect(result.current.contexts).toHaveLength(1);
  });

  it('a pre-delete poll cannot resurrect an optimistically deleted card', async () => {
    const pending = deferredFetch();
    const { result } = mount();
    await waitFor(() => expect(pending.length).toBe(1));
    await act(async () => { pending[0].resolve([CTX]); });
    await waitFor(() => expect(result.current.contexts).toHaveLength(1));

    // A silent poll goes in flight BEFORE the delete (it will answer with
    // the stale pre-delete list).
    act(() => { void result.current.refresh({ silent: true }); });
    await waitFor(() => expect(pending.length).toBe(2));

    let deleteResult: Promise<string | null>;
    act(() => {
      deleteResult = result.current.deleteContext(
        CTX as unknown as Parameters<typeof result.current.deleteContext>[0],
      );
    });
    // The DELETE call parks at index 2; settle it OK.
    await waitFor(() => expect(pending.length).toBe(3));
    expect(pending[2].method).toBe('DELETE');
    await act(async () => { pending[2].resolve({}); });
    await act(async () => { expect(await deleteResult!).toBeNull(); });
    expect(result.current.contexts).toHaveLength(0); // optimistic removal

    // deleteContext fired its own follow-up refresh (index 3). The STALE
    // pre-delete poll now lands with the old list — must be dropped…
    await waitFor(() => expect(pending.length).toBe(4));
    await act(async () => { pending[1].resolve([CTX]); });
    expect(result.current.contexts).toHaveLength(0);

    // …and the follow-up refresh brings server truth — a DISTINGUISHABLE
    // list (codex round 3: an empty response here would pass vacuously
    // even if the follow-up were wrongly dropped).
    const OTHER = { ...CTX, id: 'github__bob__other__en', owner: 'bob', repo: 'other' };
    await act(async () => { pending[3].resolve([OTHER]); });
    await waitFor(() => expect(result.current.contexts).toHaveLength(1));
    expect(result.current.contexts[0].repo).toBe('other');
  });
});
