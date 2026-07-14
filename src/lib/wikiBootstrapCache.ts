/**
 * In-memory bootstrap cache + prefetch (U20-9 / perf consult §2).
 *
 * The reader's first paint needs only the 20-90KB /api/wiki/bootstrap
 * payload. This module keeps those payloads in memory for the session so
 * (a) revisiting a context renders INSTANTLY (stale-while-revalidate: the
 * reader adopts the cached snapshot, then revalidates in the background and
 * re-adopts only if the revision moved), and (b) the sidebar can prefetch
 * the most-recent contexts during browser idle time, making the FIRST click
 * instant too.
 *
 * Design constraints (codex consult):
 * - In-memory ONLY (no sessionStorage: serialization + staleness recovery
 *   cost more than the 30-50ms request it would save).
 * - Keyed by the EXACT identity query string + the payload's revision kept
 *   alongside for the revalidation comparison.
 * - Entries are small (≤ ~100KB); cap at 8 to bound memory.
 * - Generation-side mutations must EVICT (tombstone) so a prefetched stale
 *   snapshot can never mask a just-completed regeneration.
 * - navigator.connection.saveData disables idle prefetch (click-path
 *   requests are unaffected).
 */

export interface BootstrapPayload {
  repo_key?: string | null;
  revision?: string | null;
  is_complete?: boolean;
  initial_page?: { id: string; content: string } | null;
  wiki_structure?: unknown;
  git?: { branch?: string | null } | null;
  [k: string]: unknown;
}

interface Entry {
  data: BootstrapPayload;
  at: number;
}

const MAX_ENTRIES = 8;
const cache = new Map<string, Entry>();
const inflight = new Map<string, Promise<BootstrapPayload | null>>();

/** Canonical cache key: the identity params WITHOUT the page selection. */
export function bootstrapKey(params: {
  owner: string; repo: string; repo_type: string; language: string;
  branch?: string | null; subfolder?: string | null;
}): string {
  const sp = new URLSearchParams({
    owner: params.owner, repo: params.repo,
    repo_type: params.repo_type, language: params.language,
  });
  const b = (params.branch ?? '').trim();
  if (b) sp.set('branch', b);
  const sub = (params.subfolder ?? '').trim();
  if (sub) sp.set('subfolder', sub);
  return sp.toString();
}

export function getCachedBootstrap(key: string): BootstrapPayload | null {
  return cache.get(key)?.data ?? null;
}

export function putCachedBootstrap(key: string, data: BootstrapPayload | null): void {
  if (!data) return;
  cache.delete(key);
  cache.set(key, { data, at: Date.now() });
  while (cache.size > MAX_ENTRIES) cache.delete(cache.keys().next().value as string);
}

/** Tombstone: a mutation (generation accepted, regen started, delete) makes
 *  any cached snapshot for this identity untrustworthy. */
export function evictBootstrap(key: string): void {
  cache.delete(key);
}

export function clearBootstrapCache(): void {
  cache.clear();
}

/** Fetch (deduplicated) and cache one context's bootstrap. Failures resolve
 *  null and cache nothing — prefetch is a convenience, never a gate. */
export async function prefetchBootstrap(key: string): Promise<BootstrapPayload | null> {
  const hit = cache.get(key);
  if (hit) return hit.data;
  const pending = inflight.get(key);
  if (pending) return pending;
  const p = (async () => {
    try {
      const r = await fetch(`/api/wiki/bootstrap?${key}`);
      if (!r.ok) return null;
      const data = (await r.json()) as BootstrapPayload | null;
      if (data) putCachedBootstrap(key, data);
      return data;
    } catch {
      return null;
    } finally {
      inflight.delete(key);
    }
  })();
  inflight.set(key, p);
  return p;
}

/** Idle-prefetch a list of contexts' bootstraps, concurrency-capped at 2.
 *  Respects Data-Saver. Safe to call repeatedly (dedup via cache/inflight). */
export function idlePrefetchBootstraps(keys: string[]): void {
  if (typeof window === 'undefined') return;
  const nav = navigator as Navigator & { connection?: { saveData?: boolean } };
  if (nav.connection?.saveData) return;
  const queue = keys.filter((k) => !cache.has(k));
  if (queue.length === 0) return;
  const run = () => {
    let active = 0;
    const next = () => {
      if (queue.length === 0) return;
      while (active < 2 && queue.length > 0) {
        const k = queue.shift()!;
        active += 1;
        void prefetchBootstrap(k).finally(() => { active -= 1; next(); });
      }
    };
    next();
  };
  const ric = (window as Window & {
    requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
  }).requestIdleCallback;
  if (ric) ric(run, { timeout: 3000 });
  else setTimeout(run, 800);
}
