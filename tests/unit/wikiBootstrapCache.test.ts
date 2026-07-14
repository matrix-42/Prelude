/**
 * wikiBootstrapCache — the U20-9 in-memory prefetch/SWR store.
 * Contracts: exact-identity keys (page selection excluded), LRU cap 8,
 * in-flight dedup, tombstone eviction, null results never cached.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  bootstrapKey,
  clearBootstrapCache,
  evictBootstrap,
  getCachedBootstrap,
  idlePrefetchBootstraps,
  prefetchBootstrap,
  putCachedBootstrap,
} from '@/lib/wikiBootstrapCache';

afterEach(() => {
  clearBootstrapCache();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('bootstrapKey', () => {
  it('includes identity dims, omits empty branch/subfolder (whole-repo byte-identity)', () => {
    const k = bootstrapKey({ owner: 'o', repo: 'r', repo_type: 'github', language: 'en' });
    expect(k).toBe('owner=o&repo=r&repo_type=github&language=en');
    const k2 = bootstrapKey({
      owner: 'o', repo: 'r', repo_type: 'github', language: 'en',
      branch: 'main', subfolder: 'srv/api',
    });
    expect(k2).toContain('branch=main');
    expect(k2).toContain('subfolder=srv%2Fapi');
  });
});

describe('cache + eviction', () => {
  it('put/get round-trips; evict tombstones; null never cached', () => {
    putCachedBootstrap('k1', { revision: 'r1' });
    expect(getCachedBootstrap('k1')?.revision).toBe('r1');
    evictBootstrap('k1');
    expect(getCachedBootstrap('k1')).toBeNull();
    putCachedBootstrap('k2', null);
    expect(getCachedBootstrap('k2')).toBeNull();
  });

  it('caps at 8 entries, evicting oldest first', () => {
    for (let i = 0; i < 10; i++) putCachedBootstrap(`k${i}`, { revision: `r${i}` });
    expect(getCachedBootstrap('k0')).toBeNull();
    expect(getCachedBootstrap('k1')).toBeNull();
    expect(getCachedBootstrap('k9')?.revision).toBe('r9');
  });
});

describe('prefetchBootstrap', () => {
  it('fetches once, dedupes concurrent calls, serves cache afterwards', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      json: async () => ({ revision: 'rX' }),
    }));
    vi.stubGlobal('fetch', fetchMock);
    const [a, b] = await Promise.all([prefetchBootstrap('kk'), prefetchBootstrap('kk')]);
    expect(a?.revision).toBe('rX');
    expect(b?.revision).toBe('rX');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await prefetchBootstrap('kk'); // cache hit — no second request
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('failure resolves null and caches nothing', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false })));
    expect(await prefetchBootstrap('kf')).toBeNull();
    expect(getCachedBootstrap('kf')).toBeNull();
  });
});

describe('idlePrefetchBootstraps', () => {
  it('respects Data-Saver', () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubGlobal('navigator', { connection: { saveData: true } });
    idlePrefetchBootstraps(['a', 'b']);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
