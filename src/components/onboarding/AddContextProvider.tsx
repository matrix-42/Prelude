'use client';

/**
 * AddContextProvider (Step M) — shell-level owner of the two-stage "Add new
 * context" dialog and of the accepted-job handoff.
 *
 * Responsibilities (deliberately narrow — codex Step-M review Q2: transient
 * onboarding state must NOT live in ContextsProvider, which owns the onboarded
 * LIST):
 *  - dialog open/close state, openable from the sidebar and /contexts;
 *  - the accepted-job handoff map: after the dialog's POST is accepted it
 *    records { canonicalContextKey -> job_id }; the repo page consumes the
 *    entry on its scope load and attaches polling DIRECTLY, because its own
 *    scope-aware active-job lookup is race-dependent (effectiveRepoKey resolves
 *    async and the loader does not retry when it lands late — codex Step-M
 *    BLOCKING-1). Entries are one-shot: consumed on first read.
 */
import React, { createContext, useCallback, useContext, useRef } from 'react';

interface AddContextValue {
  /** Record an accepted generation job for a canonical context key. */
  recordAcceptedJob: (canonicalKey: string, jobId: string) => void;
  /** One-shot consume: returns and removes the job id for this key, if any. */
  consumeAcceptedJob: (canonicalKey: string) => string | null;
}

const AddContextContext = createContext<AddContextValue | null>(null);

export function AddContextProvider({ children }: { children: React.ReactNode }) {
  // A ref, not state: the handoff is read imperatively by the repo page's
  // loader; it must never trigger re-renders or be captured by stale closures.
  const handoffRef = useRef<Map<string, string>>(new Map());

  const recordAcceptedJob = useCallback((canonicalKey: string, jobId: string) => {
    handoffRef.current.set(canonicalKey, jobId);
  }, []);

  const consumeAcceptedJob = useCallback((canonicalKey: string): string | null => {
    const id = handoffRef.current.get(canonicalKey) ?? null;
    if (id) handoffRef.current.delete(canonicalKey);
    return id;
  }, []);

  return (
    <AddContextContext.Provider
      value={{ recordAcceptedJob, consumeAcceptedJob }}
    >
      {children}
    </AddContextContext.Provider>
  );
}

export function useAddContext(): AddContextValue {
  const ctx = useContext(AddContextContext);
  if (!ctx) throw new Error('useAddContext must be used within AddContextProvider');
  return ctx;
}

/**
 * Null-safe variant for surfaces that render both inside and outside the shell
 * (e.g. the repo page during tests): returns null when no provider is mounted.
 */
export function useAddContextOptional(): AddContextValue | null {
  return useContext(AddContextContext);
}
