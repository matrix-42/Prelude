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
  useState,
} from 'react';

import { type ProjectContext, contextKey } from '@/lib/contexts';

interface ContextsState {
  contexts: ProjectContext[];
  isLoading: boolean;
  error: string | null;
  /** Re-fetch the list (after onboarding, deletion, generation). */
  refresh: () => Promise<void>;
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

export default function ContextsProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const [contexts, setContexts] = useState<ProjectContext[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setIsLoading(true);
    setError(null);
    try {
      const response = await fetch('/api/wiki/projects');
      if (!response.ok) {
        throw new Error(`Failed to fetch projects: ${response.statusText}`);
      }
      const data = await response.json();
      if (data.error) {
        throw new Error(data.error);
      }
      setContexts(data as ProjectContext[]);
    } catch (e: unknown) {
      console.error('Failed to load contexts from API:', e);
      setError(e instanceof Error ? e.message : 'An unknown error occurred.');
      setContexts([]);
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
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
