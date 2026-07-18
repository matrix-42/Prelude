'use client';

/**
 * ContextsProvider — the single owner of the onboarded-context list
 * (GET/DELETE /api/wiki/projects). Phase A of the sidebar-shell
 * redesign: replaces the duplicated fetches in useProcessedProjects and
 * ProcessedProjects so the persistent sidebar, the management page, and
 * onboarding/deletion flows can never disagree about the list.
 *
 * Deletion semantics are moved verbatim from ProcessedProjects.tsx:
 * branch is REQUIRED by the backend; subfolder scopes the delete so a
 * scoped wiki's removal never touches the whole-repo sibling.
 */
import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';

import { type ProjectContext, contextKey } from '@/lib/contexts';

interface ContextsState {
  contexts: ProjectContext[];
  isLoading: boolean;
  error: string | null;
  /** Re-fetch the list (after onboarding, deletion, generation, schedule
   *  toggles). `silent` skips the loading flash and, on failure, leaves all
   *  visible state untouched — for background/piggyback refreshes. */
  refresh: (opts?: { silent?: boolean }) => Promise<void>;
  /**
   * Delete one context (scoped by branch + subfolder). Returns an error
   * message string on failure, null on success. The list refreshes on
   * success.
   */
  deleteContext: (ctx: ProjectContext) => Promise<string | null>;
}

const Ctx = createContext<ContextsState | null>(null);

export function useContexts(): ContextsState {
  const v = useContext(Ctx);
  if (!v) {
    throw new Error('useContexts must be used within a ContextsProvider.');
  }
  return v;
}

/** Like useContexts, but returns null outside a ContextsProvider instead of
 *  throwing. For components that merely PIGGYBACK on the contexts list when
 *  it happens to be mounted (e.g. schedule mutators nudging the sidebar's
 *  Auto pill) — they must keep working standalone (branch risk review:
 *  the hard dependency broke provider-less renders/tests). */
export function useContextsOptional(): ContextsState | null {
  return useContext(Ctx);
}

export default function ContextsProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const [contexts, setContexts] = useState<ProjectContext[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // Refresh ordering guard (branch risk review M1, revised after codex
  // round 2): timers, focus, deletes and schedule mutations all call
  // refresh(), so several fetches can be in flight at once. Ordering is by
  // WRITE, not by issuance: `issuedRef` hands out tickets; `appliedRef`
  // records the ticket of the last call that actually WROTE state. A
  // response only lands if nothing newer has written yet — so a stale
  // pre-delete poll can't resurrect a deleted card, but a newer poll that
  // FAILED (and thus wrote nothing) does not invalidate an older in-flight
  // success (codex round 2: issuance-ordering left the sidebar empty when
  // the mount refresh lost the race to a failing focus poll).
  const issuedRef = useRef(0);
  const appliedRef = useRef(0);

  const refresh = useCallback(async (opts?: { silent?: boolean }) => {
    const ticket = ++issuedRef.current;
    // silent: background repolls must not flash the loading state — the
    // sidebar would flicker every poll tick while a generation runs.
    if (!opts?.silent) {
      setIsLoading(true);
      setError(null);
    }
    try {
      const response = await fetch('/api/wiki/projects');
      if (!response.ok) {
        throw new Error(`Failed to fetch projects: ${response.statusText}`);
      }
      const data = await response.json();
      if (data.error) {
        throw new Error(data.error);
      }
      if (ticket <= appliedRef.current) return; // a newer write landed first
      appliedRef.current = ticket;
      setContexts(data as ProjectContext[]);
      // A successful poll (silent or not) clears any stale error — otherwise
      // consumers stay stuck in their error branches after a transient
      // explicit-refresh failure even though data recovered (codex CR-004).
      setError(null);
    } catch (e: unknown) {
      console.error('Failed to load contexts from API:', e);
      // A FAILED SILENT poll must not disturb ANY visible state (codex badge
      // CR-003, both rounds): blanking contexts would empty the sidebar
      // mid-generation, and setting `error` flips consumers into their error
      // branches — same blank result. Keep last good data; the next tick
      // retries. Explicit refreshes keep the old error+blank contract so
      // real failures stay visible — that error+blank is a WRITE, so it
      // claims the ticket too.
      if (!opts?.silent && ticket > appliedRef.current) {
        appliedRef.current = ticket;
        setError(e instanceof Error ? e.message : 'An unknown error occurred.');
        setContexts([]);
      }
    } finally {
      // Unconditional (not ticket-gated): matches the pre-guard contract —
      // the loading flash always resolves, even when the data write was
      // superseded (the newer call manages its own flash).
      if (!opts?.silent) setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  // Live badge upkeep (codex generating-badge CR-001, both rounds): the
  // Generating badge renders from listing data that otherwise only loads on
  // mount, so it would freeze. Poll quietly ALWAYS at a slow cadence (60s —
  // catches generations started from THIS tab's regen flows, other tabs, or
  // the API without wiring every start path), tightening to 20s while any
  // context reports an active generation; plus a catch-up poll on window
  // refocus.
  const anyGenerating = contexts.some((c) => c.generating);
  useEffect(() => {
    const id = setInterval(
      () => refresh({ silent: true }),
      anyGenerating ? 20_000 : 60_000,
    );
    return () => clearInterval(id);
  }, [anyGenerating, refresh]);
  useEffect(() => {
    const onFocus = () => refresh({ silent: true });
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [refresh]);

  const deleteContext = useCallback(
    async (ctx: ProjectContext): Promise<string | null> => {
      // Branch is REQUIRED by the backend; every healthy listing entry
      // carries one. A missing branch means stale metadata — refuse with
      // direction instead of guessing.
      const branch = (ctx.branch ?? '').trim();
      if (!branch) {
        return (
          `Cannot delete ${ctx.name}: the server returned no branch for ` +
          `this entry. Re-onboard the repo so its branch metadata is recorded.`
        );
      }
      const sub = (ctx.subfolder ?? '').trim();
      try {
        const response = await fetch('/api/wiki/projects', {
          method: 'DELETE',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            owner: ctx.owner,
            repo: ctx.repo,
            repo_type: ctx.repo_type,
            language: ctx.language,
            branch,
            ...(sub ? { subfolder: sub } : {}),
          }),
        });
        if (!response.ok) {
          const body = await response.text();
          throw new Error(body || response.statusText);
        }
        // Drop locally for instant feedback, then re-sync with the server.
        // The optimistic removal is a WRITE — claim a ticket for it so any
        // in-flight poll that started before the delete can no longer land
        // on top and resurrect the card (M1); the follow-up refresh() takes
        // a newer ticket still and brings the server truth.
        appliedRef.current = ++issuedRef.current;
        setContexts((prev) =>
          prev.filter((p) => contextKey(p) !== contextKey(ctx)),
        );
        void refresh();
        return null;
      } catch (e: unknown) {
        console.error('Failed to delete context:', e);
        return e instanceof Error ? e.message : 'Unknown error';
      }
    },
    [refresh],
  );

  const value = useMemo<ContextsState>(
    () => ({ contexts, isLoading, error, refresh, deleteContext }),
    [contexts, isLoading, error, refresh, deleteContext],
  );

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
