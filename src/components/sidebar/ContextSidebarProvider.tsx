'use client';

/**
 * ContextSidebarProvider (Phase B3) — the registration bridge between the
 * repo/wiki page and the persistent global sidebar.
 *
 * The repo page stays the owner of all loading/generation/token/modal
 * state; it REGISTERS a small view-model + callbacks here on mount/update
 * and unregisters on unmount. AppSidebar reads the registration to render
 * "context mode" (identity card + actions + wiki tree) in its middle
 * region — per docs/CONTEXT_SIDEBAR_DESIGN.md.
 *
 * Identity gating (design risk #1 "a persistent sidebar can outlive a
 * route page"): a registration is only visible while its `contextKey`
 * exactly matches the sidebar's URL-derived identity, so a stale
 * registration from a just-unmounted branch/subfolder can never flash
 * under another context.
 */
import React, {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useRef,
  useState,
} from 'react';

import type { WikiStructure } from '@/lib/wiki';
import type { GitInfo } from '@/components/GitBanner';

export interface GenerationView {
  active: boolean;
  phase?: string;
  pagesDone?: number;
  pagesTotal?: number;
  error?: string | null;
}

/** Token-health warning migrated from the repo page's second column (B6). */
export interface TokenWarningView {
  state: 'expiring' | 'expired' | 'auth_failing';
  expiresAt?: string | null;
  daysLeft?: number | null;
}

/** The serialisable projection the repo page hands to the sidebar. */
export interface ContextSidebarRegistration {
  /** contextKey() of the registering page — the identity gate. */
  contextKey: string;
  name: string;
  owner: string;
  repo: string;
  repoType: string;
  branch?: string | null;
  subfolder?: string | null;
  git?: GitInfo | null;
  /** frozen guidance quote, clamped in the identity card */
  guidanceQuote?: string | null;
  committedLabel?: string | null;
  generatedLabel?: string | null;
  dirty?: boolean;
  wikiStructure?: WikiStructure;
  currentPageId?: string;
  generation?: GenerationView;
  /** canonical repo_key — feeds AutoUpdateCard inside the panel */
  repoKey?: string;
  canConfigure: boolean;
  canAutoUpdate: boolean;
  canExport: boolean;
  canDownloadSkill: boolean;
  exportHref?: string;
  tokenWarning?: TokenWarningView | null;
  onConfigure: () => void;
  onSelectPage: (pageId: string) => void;
  onDownloadSkill: () => void;
  onUpdateToken?: () => void;
  onRetry?: () => void;
}

type SidebarView = 'list' | 'context';

interface ContextSidebarState {
  /** The current registration, or null when no repo page is mounted. */
  registration: ContextSidebarRegistration | null;
  /** Which mode the sidebar middle region shows. */
  view: SidebarView;
  setView: (v: SidebarView) => void;
  /** Register/replace the active repo-page model. Returns an unregister fn. */
  register: (reg: ContextSidebarRegistration) => void;
  unregister: (contextKey: string) => void;
}

const Ctx = createContext<ContextSidebarState | null>(null);

export function useContextSidebar(): ContextSidebarState {
  const v = useContext(Ctx);
  if (!v) {
    throw new Error(
      'useContextSidebar must be used within a ContextSidebarProvider.',
    );
  }
  return v;
}

export default function ContextSidebarProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const [registration, setRegistration] =
    useState<ContextSidebarRegistration | null>(null);
  const [view, setView] = useState<SidebarView>('context');
  // Last contextKey we entered context mode for. CR-002: the repo page
  // re-registers on EVERY view-model change (progress, token, git, error…);
  // only a NEW context should force context mode, or a same-key refresh
  // would yank the user out of the "All contexts" list they opened.
  const lastEnteredKeyRef = useRef<string | null>(null);

  const register = useCallback((reg: ContextSidebarRegistration) => {
    setRegistration(reg);
    if (lastEnteredKeyRef.current !== reg.contextKey) {
      lastEnteredKeyRef.current = reg.contextKey;
      setView('context');
    }
  }, []);

  const unregister = useCallback((contextKey: string) => {
    // Only clear if the unmounting page owns the current registration —
    // a late unmount from a previous context must not wipe a newer one.
    setRegistration((cur) => (cur && cur.contextKey === contextKey ? null : cur));
    // CR-102: forget the entered key too, so re-opening this same context
    // later (after leaving the route) re-enters context mode instead of
    // seeing an "unchanged" key and staying stuck in the All-contexts list.
    if (lastEnteredKeyRef.current === contextKey) {
      lastEnteredKeyRef.current = null;
    }
  }, []);

  const value = useMemo<ContextSidebarState>(
    () => ({ registration, view, setView, register, unregister }),
    [registration, view, register, unregister],
  );

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
