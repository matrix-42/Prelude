/* eslint-disable @typescript-eslint/no-unused-vars */
'use client';

import { createPortal } from 'react-dom';
import Markdown from '@/components/Markdown';
import { useLanguage } from '@/contexts/LanguageContext';
import { RepoInfo } from '@/types/repoinfo';
import getRepoUrl from '@/utils/getRepoUrl';
import { extractUrlDomain, extractUrlPath } from '@/utils/urlDecoder';
import Link from 'next/link';
import { useParams, useRouter, useSearchParams } from 'next/navigation';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { FaBookOpen, FaDownload, FaExclamationTriangle, FaHome, FaSync, FaTimes } from 'react-icons/fa';
import { GenerationModal, StoredTokenState } from '@/components/jobs/GenerationModal';
import { IdempotencyConflictModal } from '@/components/jobs/IdempotencyConflictModal';
import { backendHttpUrl } from '@/utils/backendUrl';
import { useContextSidebar } from '@/components/sidebar/ContextSidebarProvider';
import { contextKey, normalizeSubfolder } from '@/lib/contexts';
import { bootstrapKey, evictBootstrap, getCachedBootstrap, putCachedBootstrap } from '@/lib/wikiBootstrapCache';
import { platformOf } from '@/lib/platform';
import { useAddContextOptional } from '@/components/onboarding/AddContextProvider';
// B1: shared wiki types (previously duplicated here and in WikiTreeView).
import type { WikiPage, WikiSection, WikiStructure } from '@/lib/wiki';

// Add CSS styles for wiki with Japanese aesthetic
const wikiStyles = `
  .prose code {
    /* U10b: pink ink for inline code (file/symbol names) — the legacy
       two-color system: pink = code, purple = links. */
    @apply bg-[color:var(--surface-2)]/70 px-1.5 py-0.5 rounded font-mono text-xs border border-[color:var(--border-subtle)] text-[color:var(--code-fg)];
  }

  .prose pre code {
    /* Block code keeps the default ink — pink is for INLINE mentions only. */
    @apply text-[color:var(--text-default)] border-0 bg-transparent p-0;
  }

  .prose pre {
    @apply bg-[color:var(--surface-2)]/80 text-[color:var(--text-default)] rounded-md p-4 overflow-x-auto border border-[color:var(--border-subtle)] shadow-sm;
  }

  .prose h1, .prose h2, .prose h3, .prose h4 {
    @apply text-[color:var(--text-strong)] font-semibold;
  }

  .prose p {
    @apply text-[color:var(--text-default)] leading-relaxed;
  }

  .prose a {
    @apply text-[color:var(--accent-fg)] hover:text-[color:var(--accent-hover)] transition-colors no-underline border-b border-[color:var(--border-subtle)] hover:border-[color:var(--accent)];
  }

  .prose blockquote {
    @apply border-l-4 border-[color:var(--accent)]/30 bg-[color:var(--surface-2)]/30 pl-4 py-1 italic;
  }

  .prose ul, .prose ol {
    @apply text-[color:var(--text-default)];
  }

  .prose table {
    @apply border-collapse border border-[color:var(--border-subtle)];
  }

  .prose th {
    @apply bg-[color:var(--surface-2)]/70 text-[color:var(--text-strong)] p-2 border border-[color:var(--border-subtle)];
  }

  .prose td {
    @apply p-2 border border-[color:var(--border-subtle)];
  }
`;

// Phase 4: legacy `getCacheKey` localStorage helper removed. It only
// referenced a pre-multi-module cache that this codebase never writes
// — the wiki content lives server-side under the branch-aware (5-part)
// storage. No-op clears via this helper were dead code.


// Resolve a relative .md href to a page ID in generatedPages.
// Handles: ./page-1.md, ./arch.md (same-module), ./modules/webservice/pages/page-1.md (cross-module)
function resolveWikiHref(
  href: string,
  currentPageId: string | undefined,
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  generatedPages: Record<string, any>,
): string | undefined {
  if (!href) return undefined;
  const stem = href.split('/').pop()?.replace(/\.md$/, '');
  if (!stem) return undefined;

  // Cross-module: ./modules/{mod}/pages/{stem}.md
  const modMatch = href.match(/\/modules\/([^/]+)\/pages\/([^/]+)\.md$/i);
  if (modMatch) {
    const mod = modMatch[1].toLowerCase();
    const s = modMatch[2];
    if (generatedPages[`${mod}__${s}`]) return `${mod}__${s}`;
    // index.md removed from UI — fall back to first page of that module
    if (s === 'index') {
      const firstPage = Object.keys(generatedPages).find(id => id.startsWith(`${mod}__`));
      if (firstPage) return firstPage;
    }
  }

  // Same-module: if current page is namespaced, try same prefix
  if (currentPageId?.includes('__')) {
    const prefix = currentPageId.split('__')[0];
    if (generatedPages[`${prefix}__${stem}`]) return `${prefix}__${stem}`;
  }

  // Single-module: stem is the page ID
  if (generatedPages[stem]) return stem;
  return undefined;
}

// Helper function to add tokens and other parameters to request body
const addTokensToRequestBody = (
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  requestBody: Record<string, any>,
  token: string,
  repoType: string,
  provider: string = '',
  model: string = '',
  isCustomModel: boolean = false,
  customModel: string = '',
  language: string = 'en',
  excludedDirs?: string,
  excludedFiles?: string,
  includedDirs?: string,
  includedFiles?: string
): void => {
  if (token !== '') {
    requestBody.token = token;
  }

  // Add provider-based model selection parameters
  requestBody.provider = provider;
  requestBody.model = model;
  if (isCustomModel && customModel) {
    requestBody.custom_model = customModel;
  }

  requestBody.language = language;

  // Add file filter parameters if provided
  if (excludedDirs) {
    requestBody.excluded_dirs = excludedDirs;
  }
  if (excludedFiles) {
    requestBody.excluded_files = excludedFiles;
  }
  if (includedDirs) {
    requestBody.included_dirs = includedDirs;
  }
  if (includedFiles) {
    requestBody.included_files = includedFiles;
  }

};

const createGithubHeaders = (githubToken: string): HeadersInit => {
  const headers: HeadersInit = {
    'Accept': 'application/vnd.github.v3+json'
  };

  if (githubToken) {
    headers['Authorization'] = `Bearer ${githubToken}`;
  }

  return headers;
};

const createGitlabHeaders = (gitlabToken: string): HeadersInit => {
  const headers: HeadersInit = {
    'Content-Type': 'application/json',
  };

  if (gitlabToken) {
    headers['PRIVATE-TOKEN'] = gitlabToken;
  }

  return headers;
};

const createBitbucketHeaders = (bitbucketToken: string): HeadersInit => {
  const headers: HeadersInit = {
    'Content-Type': 'application/json',
  };

  if (bitbucketToken) {
    headers['Authorization'] = `Bearer ${bitbucketToken}`;
  }

  return headers;
};


export default function RepoWikiPage() {
  // Get route parameters and search params
  const params = useParams();
  const searchParams = useSearchParams();
  const router = useRouter();

  // Extract owner and repo from route params
  const owner = params.owner as string;
  const repo = params.repo as string;

  // T3: the access token is NEVER read from the URL — only from
  // sessionStorage (stashed by the home page) or via the in-page modal.
  // URL params leak via browser history / server logs / Referer headers.
  // The legacy `?token=` is ignored even if present, with a one-shot cleanup
  // to scrub it from the URL bar on first render (handled in an effect
  // below so it can call replaceState).
  const token = '';
  const branch = searchParams.get('branch') || undefined;
  // Subfolder scope (subfolder-scoped wikis). Read from the URL and
  // normalized with the SAME rules the backend folds into the identity
  // hash (U14L-003: onboarding emits canonical URLs, but a hand-typed alias like
  // `?subfolder=./services//api/` must not register a second identity).
  // A whitespace-only `?subfolder=` is treated as whole-repo. Empty ⇒ whole
  // repo ⇒ no `subfolder` is added to any request body/URL below
  // (byte-identical to the pre-feature flow).
  const subfolder = normalizeSubfolder(searchParams.get('subfolder'));
  const localPath = searchParams.get('local_path') ? decodeURIComponent(searchParams.get('local_path') || '') : undefined;
  const repoUrl = searchParams.get('repo_url') ? decodeURIComponent(searchParams.get('repo_url') || '') : undefined;
  const language = searchParams.get('language') || 'en';
  // Fresh-onboard intent from the landing page. When set, we do NOT resolve
  // the branch unauthenticated on load (a private repo would hard-fail before
  // the user can enter a token); instead we open the Generate Context modal so
  // the user supplies Branch/Subfolder/Token, and the modal's Generate resolves
  // the branch WITH the token. See the canonicalize effect + loader guard below.
  const isFreshOnboard = searchParams.get('onboard') === '1';
  const repoHost = (() => {
    if (!repoUrl) return '';
    try {
      return new URL(repoUrl).hostname.toLowerCase();
    } catch (e) {
      console.warn(`Invalid repoUrl provided: ${repoUrl}`);
      return '';
    }
  })();
  // The explicit ?type= is the PERSISTED IDENTITY label (every home card and
  // landing navigation sends it) and must win: repo_type is baked into the
  // 5-part repo_key, so re-deriving it from the URL hostname would fork the
  // same repo into a second identity — wiki_cache misses, invisible stored
  // token, unfindable schedules (provider-diff review A2: a github-labeled
  // wiki on a host whose name contains "gitlab" flipped identities here).
  // Hostname sniffing survives only as a fallback when type is absent.
  const repoType = searchParams.get('type')
    || (repoHost?.includes('bitbucket')
      ? 'bitbucket'
      : repoHost?.includes('gitlab')
        ? 'gitlab'
        : 'github');

  // Import language context for translations
  const { messages } = useLanguage();

  // Step M: the Add-context dialog POSTs before navigating here and hands the
  // accepted job id off keyed by canonical identity — consumed by loadData
  // BEFORE its race-dependent active-job lookup (codex Step-M BLOCKING-1).
  // Null-safe: tests may render the page without the shell provider.
  const addContext = useAddContextOptional();

  // Initialize repo info
  const repoInfo = useMemo<RepoInfo>(() => ({
    owner,
    repo,
    type: repoType,
    token: token || null,
    localPath: localPath || null,
    repoUrl: repoUrl || null
  }), [owner, repo, repoType, localPath, repoUrl, token]);

  // Phase 4 E (codex round 4): if the URL has no `?branch=` (legacy
  // bookmark or a branchless ProcessedProjects entry), canonicalize
  // the default server-side and REWRITE the URL via `router.replace`
  // BEFORE anything downstream runs. The rest of the page state
  // machine (`branchIntentRef`, loadData, effectiveRepoKey) assumes
  // the URL is the single source of truth — rewriting up front means
  // `/api/wiki_cache?branch=<canonical>` works on the very first
  // load, no retry needed.
  //
  // codex round 4 finding #1: on failed canonicalization (network
  // down, no resolvable default, etc.) we MUST surface an error so
  // the page renders the error UI rather than sitting on the loader
  // forever. The existing `error` state already drives the error
  // banner — reuse it here. setError is defined below; we hold the
  // resolved-error in a closure-captured setter via useRef so the
  // mount effect can fire it once setError exists.
  const earlyError = useRef<string | null>(null);
  useEffect(() => {
    if (typeof window === 'undefined') return;
    if (branch) return;  // already canonical
    // Fresh onboard (?onboard=1): skip the unauthenticated branch resolve. It
    // would hard-fail for a private repo (token: null below) and block the page
    // before the Generate Context modal can open. The modal's Generate resolves
    // the branch WITH the entered token instead.
    if (isFreshOnboard) return;
    let cancelled = false;
    (async () => {
      try {
        const r = await fetch('/api/branch/canonical', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            repo_type: repoType,
            owner,
            repo,
            language,
            branch: null,
            // Resolve the canonical branch for THIS scope's identity. Empty
            // ⇒ omitted (whole-repo identity, unchanged).
            ...(subfolder ? { subfolder } : {}),
            repo_url: repoType === 'local' ? null : (repoUrl || null),
            local_path: repoType === 'local' ? (localPath || null) : null,
            token: null,
          }),
        });
        if (cancelled) return;
        if (r.ok) {
          const j = await r.json();
          // Re-check after the json() await — a scope change in that window
          // would otherwise let a stale canonicalize write the OLD scope's
          // branch into the URL after the user already switched.
          if (cancelled) return;
          if (j?.branch) {
            // `sp` is cloned from the current searchParams, so any existing
            // `?subfolder=` is preserved automatically across the rewrite.
            const sp = new URLSearchParams(searchParams?.toString() ?? '');
            sp.set('branch', j.branch);
            router.replace(`${window.location.pathname}?${sp.toString()}`);
            return;
          }
          earlyError.current =
            'Server returned no canonical branch. Re-onboard the repo or ' +
            'pass `?branch=<name>` in the URL.';
        } else {
          const body = await r.json().catch(() => ({}));
          earlyError.current = body?.detail ||
            `Could not resolve a default branch for ${owner}/${repo} ` +
            `(status ${r.status}). Pass \`?branch=<name>\` in the URL.`;
        }
      } catch {
        if (cancelled) return;
        earlyError.current =
          'Could not reach the server to resolve the default branch. ' +
          'Retry, or pass `?branch=<name>` in the URL.';
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [branch, owner, repo, repoType, language, repoUrl, localPath, subfolder]);

  // State variables
  const [isLoading, setIsLoading] = useState(true);
  const [loadingMessage, setLoadingMessage] = useState<string | undefined>(
    messages.loading?.initializing || 'Initializing context generation...'
  );
  const [error, setError] = useState<string | null>(null);
  const [wikiStructure, setWikiStructure] = useState<WikiStructure | undefined>();
  const [currentPageId, setCurrentPageId] = useState<string | undefined>();
  const [generatedPages, setGeneratedPages] = useState<Record<string, WikiPage>>({});
  // ── U20-9 structure-first reader ─────────────────────────────────────────
  // The reader no longer downloads every page body up front (9MB for a
  // 400-page wiki): /api/wiki/bootstrap supplies the NAVIGATION model + ONE
  // page's markdown; other bodies stream in on demand via
  // /api/wiki/lookup/page/{repo_key}/{page_id}. `generatedPages` becomes a
  // METADATA map (every structure page, content '' unless it arrived through
  // generation polling); bodies live in an LRU keyed by page id, reset
  // whenever the snapshot (revision/scope) changes.
  const pageBodiesRef = useRef<Map<string, string>>(new Map());
  const [bodiesVersion, setBodiesVersion] = useState(0);       // re-render tick
  const [pageLoadingId, setPageLoadingId] = useState<string | null>(null);
  const [pageLoadError, setPageLoadError] = useState<string | null>(null);
  const pageFetchAbortRef = useRef<AbortController | null>(null);
  const bootstrapRepoKeyRef = useRef<string | null>(null);
  const wikiRevisionRef = useRef<string | null>(null);
  const [isComplete, setIsComplete] = useState(false);
  const PAGE_BODY_LRU_MAX = 12;
  const seedPageBody = useCallback((id: string, md: string) => {
    const m = pageBodiesRef.current;
    m.delete(id);            // re-insert = move to newest position
    m.set(id, md);
    while (m.size > PAGE_BODY_LRU_MAX) m.delete(m.keys().next().value as string);
    setBodiesVersion(v => v + 1);
  }, []);
  const resetPageBodies = useCallback(() => {
    pageFetchAbortRef.current?.abort();
    pageBodiesRef.current.clear();
    setPageLoadingId(null);
    setPageLoadError(null);
    setBodiesVersion(v => v + 1);
  }, []);
  /** Meta map for EVERY structure page (content '' — bodies are lazy). */
  const metaFromStructure = useCallback((structure: WikiStructure): Record<string, WikiPage> => {
    const out: Record<string, WikiPage> = {};
    for (const p of structure.pages) out[p.id] = { ...p, content: p.content || '' };
    return out;
  }, []);
  // Lazy body fetch: whenever the selected page's markdown is neither in the
  // LRU nor carried by generation polling, stream it from the per-page
  // endpoint. Stale selections abort; failures surface an inline retryable
  // message instead of a blank document.
  useEffect(() => {
    const id = currentPageId;
    if (!id) return;
    if (pageBodiesRef.current.has(id)) return;
    if (generatedPages[id]?.content) return;
    const repoKey = bootstrapRepoKeyRef.current;
    if (!repoKey) return; // pre-bootstrap states (generation flows) have no key yet
    pageFetchAbortRef.current?.abort();
    const ac = new AbortController();
    pageFetchAbortRef.current = ac;
    setPageLoadingId(id);
    setPageLoadError(null);
    (async () => {
      try {
        const r = await fetch(
          `/api/wiki/lookup/page/${encodeURIComponent(repoKey)}/${encodeURIComponent(id)}`,
          { signal: ac.signal });
        if (ac.signal.aborted) return;
        if (!r.ok) throw new Error(`page ${r.status}`);
        const md = await r.text();
        if (ac.signal.aborted) return;
        seedPageBody(id, md);
      } catch (e) {
        if (ac.signal.aborted) return;
        console.warn('page body fetch failed', id, e);
        setPageLoadError(id);
      } finally {
        if (!ac.signal.aborted) setPageLoadingId(cur => (cur === id ? null : cur));
      }
    })();
    // bodiesVersion is a legitimate dep: a reset (new revision) must re-run
    // the check for the still-selected page.
  }, [currentPageId, generatedPages, bodiesVersion, seedPageBody]);
  // Step S (regeneration): progress state kept SEPARATE from the reader so a
  // force-rebuild never blanks the visible document. `regen.active` drives the
  // in-document "viewing previous version" banner and the sidebar strip; the
  // dedicated pollRegeneration() owns it and never touches isLoading/error/
  // wikiStructure/generatedPages while running. See docs/REGENERATION_REDESIGN.md.
  const [regen, setRegen] = useState<
    { active: boolean; jobId?: string; phase?: string; pagesDone?: number; pagesTotal?: number; error?: string } | null
  >(null);
  // Immutable, SANITIZED (no token) request snapshot — so an idempotency-conflict
  // retry replays the exact force_rebuild + filters (the old retry dropped them).
  const regenRequestRef = useRef<Record<string, unknown> | null>(null);
  // Ephemeral token for retry only — never in React state or the conflict diff.
  const regenTokenRef = useRef<string | null>(null);
  const regenPollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  // Monotonic run token: a superseded/stale in-flight tick bails instead of
  // mutating a newer run's reader.
  const regenRunRef = useRef(0);
  // Live "is there a usable reader snapshot on screen?" — read by confirmRefresh
  // (whose deps intentionally EXCLUDE wikiStructure/generatedPages) to choose
  // regen mode without going stale. Kept current by the effect just below.
  const hasReaderSnapshotRef = useRef(false);
  const [isExporting, setIsExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);
  const [skillModalOpen, setSkillModalOpen] = useState(false);
  const [skillServerUrl, setSkillServerUrl] = useState('');
  const [originalMarkdown, setOriginalMarkdown] = useState<Record<string, string>>({});
  // Token (Phase 2): the raw token NEVER lives in the browser at rest.
  // The home page POSTs it directly to /api/secrets/token, and the repo
  // page only needs to know if one is stored (hasStoredToken). When the
  // user types a new value via the modal, it goes straight into the
  // request body — held in memory for that submit only.
  const [currentToken, setCurrentToken] = useState<string>('');
  // T3 defensive URL scrub: token should never be in the URL (Phase 1
  // removed all writers). Strip any `?token=` defensively in case a stale
  // URL is shared/bookmarked from before the cutover.
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const url = new URL(window.location.href);
    if (url.searchParams.has('token')) {
      url.searchParams.delete('token');
      window.history.replaceState({}, '', url.toString());
    }
  }, []);

  const [effectiveRepoInfo, setEffectiveRepoInfo] = useState(repoInfo); // Track effective repo info with cached data
  // `branchOverride` is the live (modal-editable) branch intent. It
  // must be declared BEFORE the canonical-resolve useEffect that
  // reads it. Seeded from the URL `?branch=` and resynced when the
  // URL changes (App Router can update searchParams without a
  // remount).
  const [branchOverride, setBranchOverride] = useState(branch ?? '');
  useEffect(() => {
    setBranchOverride(branch ?? '');
  }, [branch]);
  // `subfolderOverride` is the live (modal-editable) subfolder intent,
  // the exact analog of `branchOverride`. Seeded from the URL `?subfolder=`
  // and resynced when the URL changes. Subfolder is an ONBOARD-ONLY identity
  // dimension: the modal field is editable for a FRESH onboard and read-only
  // at regen (it equals the URL subfolder then, like branch). Empty ⇒ whole
  // repo ⇒ no `subfolder` is added to any request body/URL (byte-identical to
  // the pre-feature flow). The effective onboard subfolder used by the
  // resolve/lookup/generate paths below is `(subfolderOverride ?? subfolder)`.
  const [subfolderOverride, setSubfolderOverride] = useState(subfolder);
  useEffect(() => {
    setSubfolderOverride(subfolder);
  }, [subfolder]);
  // Phase 4 E (no backward compat): the FE NEVER constructs a 4-part
  // legacy repo_key. Instead, the canonical 5-part `repo_key` is
  // resolved server-side via /api/branch/canonical whenever the
  // (repo info, branch) inputs change. Until the resolve completes,
  // `effectiveRepoKey` is empty — every downstream fetch gates on it
  // so we never accidentally send a 4-part key.
  const [effectiveRepoKey, setEffectiveRepoKey] = useState<string>('');
  // Phase 2: does the server have an encrypted token stored for this repo?
  // The raw value never crosses the wire; we only get a yes/no. Shown in
  // the regen modal as a masked sentinel so the user knows a token is in
  // effect. Re-fetched whenever the canonical 5-part key changes.
  const [hasStoredToken, setHasStoredToken] = useState(false);
  // Full GET /api/secrets/token payload (expiry state + sibling wikis) —
  // drives the expiry banner and the modal's save-token section. Bumping
  // `tokenStateNonce` refetches (after a standalone save or modal close,
  // so a token stored via the generate flow is also picked up).
  const [tokenState, setTokenState] = useState<StoredTokenState | null>(null);
  const [tokenStateNonce, setTokenStateNonce] = useState(0);
  // Phase 4 E (round 2 fix): the canonical 5-part `effectiveRepoKey`
  // tracks `branchOverride` rather than the URL `?branch=` directly,
  // so the regen modal's live edit (user typing a different branch)
  // re-routes every dependent lookup (secret store, active-job
  // attach, AutoUpdateCard schedule queries) onto the NEW branch's
  // identity immediately.
  //
  // Earlier we cleared `effectiveRepoKey` to '' on every dep change
  // to avoid a transient stale-key window — but that hid the
  // AutoUpdateCard during every transition (the card is gated on a
  // non-empty key). The branch-change useEffect ALREADY resets the
  // wiki content and reloads, so any briefly-stale key only affects
  // the AutoUpdateCard's schedule query for ~one resolve round-trip;
  // we keep the previous key during the gap so the card stays
  // visible and update on success.
  // Scope inputs `effectiveRepoKey` was RESOLVED FOR, vs the live inputs.
  // While the user edits branch/subfolder, the page deliberately keeps the
  // previous key so the AutoUpdateCard stays mounted — but token WRITES
  // must not follow that grace: a fast "Save token" during the resolve
  // round-trip would land on the OLD wiki, with sibling propagation (codex
  // final gate #2). `scopeResolvePending` is computed synchronously in
  // render (no effect-timing frame gap) and gates the modal's save flow
  // and the expiry banner.
  const [resolvedScope, setResolvedScope] = useState<string | null>(null);
  const scopeResolvePending = resolvedScope !==
    `${(branchOverride ?? branch ?? '').trim()} ${(subfolderOverride ?? subfolder).trim()}`;
  // U20-9 (perf consult §5): /api/branch/canonical costs >1s for hosted
  // repos (network git). When the bootstrap read has ALREADY returned this
  // scope's canonical 5-part repo_key, reuse it and skip the POST entirely;
  // the effect below waits a short grace period for bootstrap to win the
  // race before paying for the resolve.
  const bootstrapScopeRef = useRef<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const reqB = (branchOverride ?? branch ?? '').trim();
    // Effective onboard subfolder — the live modal value at a fresh
    // onboard, the URL value at regen (they're equal then). Mirrors
    // `reqB` so the user's typed subfolder re-routes every dependent
    // lookup the instant it changes, exactly like branchOverride.
    const reqSub = (subfolderOverride ?? subfolder).trim();
    const target = `${reqB} ${reqSub}`;
    const adoptFromBootstrap = () => {
      if (bootstrapScopeRef.current === target && bootstrapRepoKeyRef.current) {
        setEffectiveRepoKey(bootstrapRepoKeyRef.current);
        setResolvedScope(target);
        return true;
      }
      return false;
    };
    const post = async () => {
    (async () => {
      try {
        const r = await fetch('/api/branch/canonical', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            repo_type: effectiveRepoInfo.type,
            owner: effectiveRepoInfo.owner,
            repo: effectiveRepoInfo.repo,
            language,
            branch: reqB || null,
            // Fold the subfolder scope into the resolved 5-part repo_key so
            // every dependent lookup (secret store, active-job attach,
            // AutoUpdateCard schedules, export/skill) addresses the scoped
            // wiki. Empty ⇒ omitted (plain branch key, unchanged).
            ...(reqSub ? { subfolder: reqSub } : {}),
            repo_url: effectiveRepoInfo.type === 'local'
              ? null
              : getRepoUrl(effectiveRepoInfo),
            local_path: effectiveRepoInfo.type === 'local'
              ? (effectiveRepoInfo.localPath || null)
              : null,
            // No token: resolve uses any pre-stored encrypted token at
            // clone time. The FE doesn't hold the raw token here.
            token: null,
          }),
        });
        if (!cancelled && r.ok) {
          const j = await r.json();
          // Re-check after json() — a scope change in that window must not let
          // a stale resolve set an OLD-scope repo_key (which feeds the secret
          // store / job-attach / AutoUpdateCard lookups).
          if (!cancelled && j?.repo_key) {
            setEffectiveRepoKey(j.repo_key);
            // Record WHICH scope inputs this key was resolved for, so
            // renders can tell synchronously whether the key is current
            // (see `scopeResolvePending` below).
            setResolvedScope(`${reqB} ${reqSub}`);
          }
        }
      } catch { /* offline / boot — leave empty; gated by callers */ }
    })();
    };
    if (adoptFromBootstrap()) return () => { cancelled = true; };
    if (reqB) {
      // Canonical URL (branch known): give the 30-50ms bootstrap read a
      // moment to supply the key before paying >1s for the resolve.
      timer = setTimeout(() => {
        if (!cancelled && !adoptFromBootstrap()) void post();
      }, 600);
    } else {
      void post();
    }
    return () => { cancelled = true; if (timer) clearTimeout(timer); };
  }, [effectiveRepoInfo, language, branch, branchOverride, subfolder, subfolderOverride]);
  // Scope change (branch/subfolder edit) → drop the previous scope's token
  // state immediately so the expiry banner never shows another wiki's token
  // (danger zone D12). `hasStoredToken` is cleared too — otherwise the
  // modal's "stored — leave blank to reuse" sentinel could describe the
  // PREVIOUS scope until the new GET lands (dual-review finding). Nonce
  // bumps deliberately do NOT clear — a refetch keeps the current display
  // until fresh data lands (no flicker).
  useEffect(() => { setTokenState(null); setHasStoredToken(false); }, [effectiveRepoKey]);
  useEffect(() => {
    let cancelled = false;
    if (!effectiveRepoKey) return;
    (async () => {
      try {
        const r = await fetch(`/api/secrets/token?repo_key=${encodeURIComponent(effectiveRepoKey)}`);
        if (!cancelled && r.ok) {
          const j = await r.json();
          setHasStoredToken(!!j?.stored);
          setTokenState(j as StoredTokenState);
        }
      } catch { /* offline / boot — fine */ }
    })();
    return () => { cancelled = true; };
  }, [effectiveRepoKey, tokenStateNonce]);
  const clearStoredToken = useCallback(async () => {
    if (!effectiveRepoKey) return;
    try {
      await fetch(`/api/secrets/token?repo_key=${encodeURIComponent(effectiveRepoKey)}`, { method: 'DELETE' });
    } finally {
      setHasStoredToken(false);
      setTokenStateNonce((n) => n + 1);
    }
  }, [effectiveRepoKey]);
  const [wikiExistsOnDisk, setWikiExistsOnDisk] = useState(false);
  // Live requested-branch intent — a latest-value ref mirror, read ONLY by
  // async branch-mismatch guards (never for render output). Assigned in the
  // render body so it reflects the latest render with no useEffect timing
  // gap. Trade-off (deliberate): a render-phase ref write is theoretically
  // imperfect under interruptible/discarded concurrent renders, but Next.js
  // App Router commits ?branch= navigations for this flow (not discarded),
  // and the only "gap-free + no-render-write" alternative (useEffectEvent)
  // is an unstable experimental React API we will not ship to production.
  // NOTE: stale-apply protection now flows through `scopeEpochRef` (below);
  // `branchIntentRef` survives only to render the branch-MISMATCH error
  // (requested branch vs the cached wiki's built branch) and the job-attach
  // branch predicate — NOT as the staleness guard.
  const branchIntentRef = useRef<string>((branch ?? '').trim());
  branchIntentRef.current = (branch ?? branchOverride ?? '').trim();
  // Single uniform stale-apply guard for EVERY async flow on this page
  // (cache load, status poll, guidance load). `scopeEpochRef` increments
  // whenever the (branch, subfolder) scope changes (bumped in the
  // scope-reset effect below, which already fires on [branch, subfolder]).
  // Each async flow captures `myEpoch = scopeEpochRef.current` at start and
  // checks `myEpoch === scopeEpochRef.current` before any setState — if the
  // user switched scope mid-flight, the stale result is dropped. This is
  // more robust than per-site (branch, subfolder) string compares because
  // it's a single source of truth that also clears the dedupe/one-shot refs
  // in lockstep, so nothing can stay pinned across a scope change.
  const scopeEpochRef = useRef(0);
  // The main loader is one-shot (effectRan). If the URL ?branch= OR
  // ?subfolder= changes after mount (App Router updates searchParams
  // without remount), the already-rendered wiki is for the OLD scope.
  // Reset + reload so we never show wiki(A) under a different identity —
  // e.g. navigating whole-repo → subfolder (same owner/repo/branch) must
  // reload the SCOPED content, not keep stale whole-repo pages.
  // loadedForScopeRef records the composite "<branch>\x00<subfolder>" the
  // loader last ran for (the NUL separator can't occur in either value);
  // null until the first load starts.
  const loadedForScopeRef = useRef<string | null>(null);
  // Modal-first onboarding: a FRESH arrival at a repo with no wiki opens the
  // Generate Context modal instead of auto-starting generation (so the user
  // can set Branch/Subfolder/filters/guidance first). But when the user
  // clicks the modal's Generate AND the chosen scope (branch/subfolder)
  // differs from the URL, confirmRefresh must NAVIGATE first (to write
  // ?subfolder=/?branch=) and return — generation then has to start AFTER
  // the scope-reset re-runs loadData under the new URL. This ref carries that
  // explicit "the user asked to generate" intent across the navigation:
  // confirmRefresh sets it true right before such a push, and loadData
  // consumes it (start generation) instead of re-opening the modal. A plain
  // arrival (flag false) always opens the modal — never auto-generates. The
  // scope-reset effect deliberately does NOT clear it, so it survives the
  // one navigation it is meant to bridge.
  // Target scope of a pending explicit-generate intent, or null. A STRING
  // (branch\x00subfolder), not a boolean (dual-analysis fix round): the
  // consumer honors it only when the loaded scope MATCHES the scope the
  // user clicked Generate for — a mid-flight scope change (Back button,
  // URL edit) can no longer leak the intent onto a scope the user never
  // asked to generate (hunt finding 3, codex-confirmed).
  const pendingGenerateRef = useRef<string | null>(null);
  // One-shot guard for the fresh-onboard modal auto-open (the modal-reopen
  // product bug, codex-confirmed fix option A): the loader effect re-fires
  // whenever its function deps are recreated (e.g. guidance/filter saves
  // recreate startBackendGeneration), and without this guard the
  // isFreshOnboard arm re-opened the modal the user's Generate had just
  // closed. Reset only on a real repo identity change (the page can
  // persist across owner/repo navigation without a remount).
  const autoOpenedOnboardModalRef = useRef(false);
  useEffect(() => {
    autoOpenedOnboardModalRef.current = false;
  }, [effectiveRepoInfo.owner, effectiveRepoInfo.repo, effectiveRepoInfo.type]);
  // Dedupe key for the guidance load: the identity the last successful (or
  // in-flight) load was for. For a WHOLE-REPO wiki the branch component is
  // '' (guidance is branch-agnostic/legacy) so branch edits are a no-op and
  // never re-fetch; for a SCOPED wiki it includes the resolved branch so the
  // load re-runs once branch is known. Prevents the per-keystroke refetch
  // loop the effect deps would otherwise cause. Cleared on any scope change
  // (below) so it can never stay pinned across scopes.
  const guidanceLoadedKeyRef = useRef<string | null>(null);
  // Guidance clobber-race fix (golden-spec discovery under load; codex
  // dual-analysis): a late guidance-file GET must not overwrite text the
  // user is typing. `guidanceEditorKeyRef` = the identity whose content
  // the editor currently reflects (stamped by USER EDITS via the wrapped
  // setter, by successful loads/saves, and promoted at the
  // pending-generate scope handoff); `guidanceFileTextRef` = live mirror
  // of the on-disk baseline so the load effect can compare against the
  // OLD baseline without stale-closure reads. A late load for the SAME
  // identity keeps a dirty editor; a different identity (repo switch)
  // still adopts/clears — the cross-repo leak protection stands.
  const guidanceEditorKeyRef = useRef<string | null>(null);
  const guidanceFileTextRef = useRef<string>('');
  // Same composition as the load effect's loadKey (branch counts only for
  // a scoped wiki — whole-repo guidance is branch-agnostic).
  const guidanceIdentityKey = (b?: string, sub?: string) => {
    const s = (sub ?? (subfolderOverride ?? subfolder)).trim();
    const bb = (b ?? (branchOverride ?? branch ?? '')).trim();
    return `${effectiveRepoInfo.owner}\x00${effectiveRepoInfo.repo}\x00${effectiveRepoInfo.type}\x00${s ? bb : ''}\x00${s}`;
  };
  const [reloadNonce, setReloadNonce] = useState(0);
  useEffect(() => {
    const reqScope = `${(branch ?? '').trim()}\x00${subfolder}`;
    // `loadedForScopeRef === null` means the initial loadData never ran. That
    // is the norm for a FRESH ONBOARD: the mount effect opens the Generate
    // Context modal WITHOUT running loadData (branch isn't resolved yet), so
    // this ref stays null. Normally we skip the reset in that state. BUT when
    // the user clicks Generate, confirmRefresh resolves the branch, navigates
    // (empty → resolved) and sets `pendingGenerateRef` — that branch change
    // fires THIS effect, and it MUST bump reloadNonce so the post-navigation
    // loadData runs and consumes the pending-generate intent. Bailing on null
    // here made the FIRST Generate click silently no-op (loadData never re-ran);
    // the SECOND click only worked because the branch was already set, so
    // confirmRefresh skipped navigation and POSTed directly. Let the null case
    // through ONLY when an explicit Generate is pending.
    if (loadedForScopeRef.current === null && pendingGenerateRef.current === null) return;
    if (loadedForScopeRef.current === reqScope) return;  // branch+subfolder unchanged
    // Scope changed → bump the epoch so EVERY in-flight async (cache load,
    // status poll, guidance load) drops its now-stale result, and clear the
    // dedupe/one-shot refs so the new scope re-loads from scratch (nothing
    // stays pinned).
    scopeEpochRef.current += 1;
    guidanceLoadedKeyRef.current = null;
    // U20-9: the body LRU and snapshot identity belong to the OLD scope.
    resetPageBodies();
    bootstrapRepoKeyRef.current = null;
    wikiRevisionRef.current = null;
    setIsComplete(false);
    if (pollingRef.current) clearInterval(pollingRef.current);
    // Step S (codex S-003): a scope navigation must also tear down any active
    // REGENERATION — otherwise the old-scope regen keeps polling and its
    // completion would swap a stale cache into the NEW context. Invalidate the
    // run token so any in-flight tick bails, stop the interval, and reset regen.
    if (regenPollRef.current) clearInterval(regenPollRef.current);
    regenPollRef.current = null;
    regenRunRef.current += 1;
    setRegen(null);
    regenRequestRef.current = null;
    regenTokenRef.current = null;
    setWikiStructure(undefined);
    setGeneratedPages({});
    setCurrentPageId(undefined);
    // Reset the existing-wiki flag too: a NEW scope must not inherit a stale
    // "wiki exists on disk" from the scope we navigated away from, or the next
    // Generate would mis-classify a fresh onboard as a regenerate and purge.
    setWikiExistsOnDisk(false);
    setError(null);
    setIsLoading(true);
    effectRan.current = false;             // allow the one-shot loader to re-run
    setReloadNonce(n => n + 1);
  }, [branch, subfolder]);
  const [modelExcludedDirs, setModelExcludedDirs] = useState(searchParams.get('excluded_dirs') ?? '');
  const [modelExcludedFiles, setModelExcludedFiles] = useState(searchParams.get('excluded_files') ?? '');
  const [modelIncludedDirs, setModelIncludedDirs] = useState(searchParams.get('included_dirs') ?? '');
  const [modelIncludedFiles, setModelIncludedFiles] = useState(searchParams.get('included_files') ?? '');


  // Apply persisted generation settings (file filters) from a wiki_cache
  // response into the modal state. Apply-only: sets the four filter fields
  // when `file_filters` is present, and never clears them on a missing block
  // (preserves prior behavior). Single source of truth for the 3 cache-read
  // sites (mount-with-pages, mount-no-pages, completion reload) so filters
  // always repopulate identically. See FullRegen/onboarding persistence.
  const applyCachedGenerationSettings = useCallback((cachedData: { file_filters?: Record<string, string | null> | null }) => {
    const ff = cachedData?.file_filters;
    if (ff) {
      setModelExcludedDirs(ff.excluded_dirs ?? '');
      setModelExcludedFiles(ff.excluded_files ?? '');
      setModelIncludedDirs(ff.included_dirs ?? '');
      setModelIncludedFiles(ff.included_files ?? '');
    }
  }, []);

  // Create a flag to ensure the effect only runs once
  const effectRan = React.useRef(false);

  // Authentication state
  const [authRequired, setAuthRequired] = useState<boolean>(false);
  const [authCode, setAuthCode] = useState<string>('');
  const [isAuthLoading, setIsAuthLoading] = useState<boolean>(true);


  const [currentJobId, setCurrentJobId] = useState<string | null>(null);
  const pollingRef = useRef<NodeJS.Timeout | null>(null);
  // Kept in sync so the polling completion handler can fetch the fresh cache
  // without capturing stale closure values (startJobPolling only re-creates on
  // currentPageId change, but effectiveRepoInfo / language can change too).
  const cacheParamsRef = useRef<Record<string, string>>({});

  // Repo-specific guidance (content of <repo>/.prelude/guidance.md).
  // The old `prelude:pending-guidance:*` sessionStorage hand-off from the
  // landing page was removed with the dead ConfigurationModal (2026-07-09):
  // nothing writes the key anymore — guidance is authored in this page's
  // Generate Context modal (and persisted via saveGuidance).
  const [guidanceText, setGuidanceText] = useState<string>('');
  const [guidanceFileText, setGuidanceFileText] = useState<string>('');  // last-loaded from server
  const [guidancePath, setGuidancePath] = useState<string>('');
  const [guidanceBusy, setGuidanceBusy] = useState<boolean>(false);

  // Git info captured at context-generation time (branch/commit/dirty/generated_at)
  const [gitInfo, setGitInfo] = useState<import('@/components/GitBanner').GitInfo | null>(null);
  // Guidance frozen in the manifest at generation time (what was actually used)
  const [guidanceUsed, setGuidanceUsed] = useState<string | null>(null);
  // Idempotency conflict on POST /api/wiki/generate — populated when the
  // backend returns 409 because an active job for this (repo, params)
  // already exists with different params.
  const [idempotencyConflict, setIdempotencyConflict] = useState<{
    existing_job_id: string;
    existing_params: Record<string, unknown>;
    attempted_params: Record<string, unknown>;
  } | null>(null);

  // Keep ref current so the polling completion handler reads fresh values
  // even though startJobPolling only recreates on currentPageId change.
  cacheParamsRef.current = {
    owner: effectiveRepoInfo.owner,
    repo: effectiveRepoInfo.repo,
    repo_type: effectiveRepoInfo.type,
    language,
    // Phase 3/4: branch-aware cache lookup. When ?branch= is present the
    // backend must look at the 5-part branch-keyed dir, otherwise main/7.6
    // collapse onto a single legacy 4-part entry.
    ...((branch ?? branchOverride ?? '').trim()
      ? { branch: (branch ?? branchOverride ?? '').trim() }
      : {}),
    // Subfolder scope for the completion-reload cache fetch. Use the
    // effective onboard subfolder (live modal value at a fresh onboard,
    // URL value at regen) so the reload hits the scoped dir even before the
    // post-generate URL resync settles — mirrors branch's override fallback.
    // Empty ⇒ no key added (whole-repo cache lookup, byte-identical).
    ...((subfolderOverride ?? subfolder).trim()
      ? { subfolder: (subfolderOverride ?? subfolder).trim() }
      : {}),
  };

  // Attach the polling loop to an already-known job ID (used both by
  // startBackendGeneration and by the active-job-check in loadData).
  const startJobPolling = useCallback((jobId: string) => {
    setCurrentJobId(jobId);
    setIsLoading(true);
    setLoadingMessage('Connecting to generation job...');

    const myEpoch = scopeEpochRef.current;  // scope captured at poll start
    if (pollingRef.current) clearInterval(pollingRef.current);
    // Capture THIS run's own interval id locally. A stale tick must stop only
    // ITSELF (clearInterval(intervalId)) and MUST NOT touch pollingRef.current
    // — by the time it fires, the shared ref may already point at a NEWER
    // scope's interval, and clearing that would kill the new scope's polling.
    // The scope-reset effect remains the owner that tears down the current
    // interval via pollingRef.
    const intervalId = setInterval(async () => {
      try {
        const statusRes = await fetch(`/api/wiki/status/${jobId}`);
        if (!statusRes.ok) return;
        // Scope (branch OR subfolder) changed since this poll started → this
        // job is for the old scope. Stop THIS interval and apply nothing.
        if (scopeEpochRef.current !== myEpoch) {
          clearInterval(intervalId);
          return;
        }
        const status = await statusRes.json();
        // Re-check after the json() await — a scope change in that window
        // would otherwise let this stale old-scope status mutate state.
        if (scopeEpochRef.current !== myEpoch) {
          clearInterval(intervalId);
          return;
        }

        setLoadingMessage(status.current_step || `Generating: ${status.pages_completed}/${status.pages_total} pages`);

        if (status.wiki_structure && status.wiki_structure.pages) {
          const structure: WikiStructure = {
            ...status.wiki_structure,
            sections: status.wiki_structure.sections || [],
            rootSections: status.wiki_structure.rootSections || [],
          };
          setWikiStructure(structure);
          if (!currentPageId && structure.pages.length > 0) {
            setCurrentPageId(structure.pages[0].id);
          }
        }

        if (status.completed_pages && Object.keys(status.completed_pages).length > 0) {
          setGeneratedPages(prev => ({ ...prev, ...status.completed_pages }));
        }

        if (status.status === 'completed') {
          // This run owns the current scope (passed the epoch checks) → stop
          // self and clear the shared ref if it still points here.
          clearInterval(intervalId);
          if (pollingRef.current === intervalId) pollingRef.current = null;
          // Always reload the full wiki from cache on completion. The status
          // endpoint only carries incremental progress; if the job finished
          // before the first poll the UI state is empty. The cache fetch
          // also supplies fresh guidance_used so the badge can transition to
          // "In effect".
          try {
            const cacheParams = new URLSearchParams(cacheParamsRef.current);
            {
              const urlPage0 = new URLSearchParams(window.location.search).get('page');
              if (urlPage0) cacheParams.set('page', urlPage0);
            }
            const cacheRes = await fetch(`/api/wiki/bootstrap?${cacheParams}`);
            if (scopeEpochRef.current !== myEpoch) return; // scope changed mid-await
            if (cacheRes.ok) {
              const cachedData = await cacheRes.json();
              if (scopeEpochRef.current !== myEpoch) return; // scope changed mid-await
              if (cachedData) {
                // Branch-mismatch guard (defense-in-depth): pre-Phase-3 all
                // branches of a repo share ONE cache dir, so a concurrent
                // other-branch job can overwrite this slot between attach and
                // completion. Never render a wiki whose built branch differs
                // from what was requested — block instead.
                const reqBranch = branchIntentRef.current;
                const builtBranch = (cachedData.git?.branch ?? '').trim();
                if (reqBranch && builtBranch && reqBranch !== builtBranch) {
                  setError(
                    `This context was generated from branch "${builtBranch}", ` +
                    `but you requested "${reqBranch}". They are different ` +
                    `contexts. Generate the "${reqBranch}" context, or open the ` +
                    `"${builtBranch}" one.`,
                  );
                  setIsLoading(false);
                  setLoadingMessage(undefined);
                  return;
                }
                if (cachedData.wiki_structure) {
                  const structure: WikiStructure = {
                    ...cachedData.wiki_structure,
                    sections: cachedData.wiki_structure.sections || [],
                    rootSections: cachedData.wiki_structure.rootSections || [],
                  };
                  // U20-9: fresh snapshot identity + seed the selected body;
                  // KEEP incrementally-polled page contents as fallbacks
                  // (they were just generated — identical to disk) so pages
                  // read during generation don't refetch.
                  bootstrapRepoKeyRef.current = cachedData.repo_key ?? null;
                  wikiRevisionRef.current = cachedData.revision ?? null;
                  bootstrapScopeRef.current = `${(branch ?? '').trim()} ${subfolder.trim()}`;
                  if (cachedData.repo_key) {
                    setEffectiveRepoKey(cachedData.repo_key);
                    setResolvedScope(bootstrapScopeRef.current);
                  }
                  setIsComplete(!!cachedData.is_complete);
                  resetPageBodies();
                  if (cachedData.initial_page?.id) {
                    seedPageBody(cachedData.initial_page.id, cachedData.initial_page.content ?? '');
                  }
                  setWikiStructure(structure);
                  setGeneratedPages(prev => {
                    const meta = metaFromStructure(structure);
                    for (const [id, p] of Object.entries(prev)) {
                      if (p?.content && meta[id]) meta[id] = { ...meta[id], content: p.content };
                    }
                    return meta;
                  });
                  setCurrentPageId(
                    cachedData.initial_page?.id
                    ?? (structure.pages.length > 0 ? structure.pages[0].id : undefined));
                }
                if (cachedData.git) setGitInfo(cachedData.git);
                if (typeof cachedData.guidance_used !== 'undefined') setGuidanceUsed(cachedData.guidance_used ?? null);
                // Restore file filters too — without this the modal loses the
                // user's Exclude/Include after a generation completes (the
                // common onboard→generate→Regenerate path).
                applyCachedGenerationSettings(cachedData);
              }
            }
          } catch (e) {
            console.error('Failed to reload wiki cache after job completion:', e);
          }
          // The cache-reload above has awaits; if the scope changed (or the
          // reload threw after a switch) these visible resets must NOT clobber
          // the new scope's loading state.
          if (scopeEpochRef.current !== myEpoch) return;
          setIsLoading(false);
          setLoadingMessage(undefined);
        } else if (status.status === 'failed') {
          // This run owns the current scope (passed the epoch checks). Stop
          // self; clear the shared ref only if it still points here.
          clearInterval(intervalId);
          if (pollingRef.current === intervalId) pollingRef.current = null;
          setIsLoading(false);
          setError(status.error || 'Context generation failed');
          setLoadingMessage(undefined);
        } else if (status.status === 'cancelled') {
          clearInterval(intervalId);
          if (pollingRef.current === intervalId) pollingRef.current = null;
          setIsLoading(false);
          setLoadingMessage(undefined);
        }
      } catch (pollError) {
        console.error('Polling error:', pollError);
      }
    }, 2000);
    // Publish this run's interval as the current one so the scope-reset effect
    // (and unmount cleanup) can tear it down. Stale ticks never touch this ref
    // — they clear their own local intervalId only.
    pollingRef.current = intervalId;
    // Stale-apply protection now flows through `scopeEpochRef` (a ref), and
    // the branch-mismatch error reads `branchIntentRef.current` (a ref), so
    // neither `branch` nor `branchOverride` needs to be a dep — the poller
    // captures its scope epoch at start and drops results once the epoch
    // moves. applyCachedGenerationSettings is a stable useCallback.
  }, [currentPageId, applyCachedGenerationSettings]);

  // Step S: a DEDICATED regeneration poller, isolated from the boot poller
  // above so a force-rebuild NEVER blanks the visible reader. It only writes
  // `regen` progress while running; on completion it atomically swaps the full
  // cache. The boot `startJobPolling` is left byte-identical. Staleness is
  // guarded by BOTH a monotonic run token (regenRunRef) and scopeEpochRef, so a
  // superseded run or a context navigation drops in-flight ticks. See
  // docs/REGENERATION_REDESIGN.md §3.
  const pollRegeneration = useCallback((jobId: string) => {
    const myRun = ++regenRunRef.current;
    const myEpoch = scopeEpochRef.current;
    setRegen({ active: true, jobId });
    if (regenPollRef.current) clearInterval(regenPollRef.current);
    const stale = () => regenRunRef.current !== myRun || scopeEpochRef.current !== myEpoch;
    // S-005/S-006 closure guards: `claimed` makes terminal handling run at most
    // once even if a slow tick overlaps; `inFlight` skips overlapping ticks;
    // `failures` bounds transient status errors so a dead job can't poll forever.
    let claimed = false;
    let inFlight = false;
    let failures = 0;
    const stop = () => {
      clearInterval(intervalId);
      if (regenPollRef.current === intervalId) regenPollRef.current = null;
    };
    const intervalId = setInterval(async () => {
      if (inFlight || claimed) return;
      inFlight = true;
      try {
        const statusRes = await fetch(`/api/wiki/status/${jobId}`);
        if (stale()) { stop(); return; }
        if (!statusRes.ok) {
          // S-006: a 404 (job/status gone) is terminal now; other errors get a
          // bounded retry before we give up. Keep the reader either way.
          if (statusRes.status === 404 || ++failures >= 5) {
            claimed = true; stop();
            setRegen({ active: false, error:
              'Lost contact with the regeneration job — the previous version is still shown. Try regenerating again.' });
          }
          return;
        }
        failures = 0;
        const status = await statusRes.json();
        if (stale()) { stop(); return; }

        // Progress ONLY — never touch the visible reader while running.
        setRegen(r => (r && r.active ? {
          ...r,
          phase: status.current_step || undefined,
          pagesDone: status.pages_completed,
          pagesTotal: status.pages_total,
        } : r));

        if (status.status === 'completed') {
          if (claimed) return;
          claimed = true;
          stop();
          try {
            const cacheParams = new URLSearchParams(cacheParamsRef.current);
            // Preserve the LIVE URL page selection (user may have navigated
            // the old reader mid-regen): bootstrap inlines that page's NEW
            // body (falls back to the first page for unknown ids).
            const urlPage = new URLSearchParams(window.location.search).get('page') || undefined;
            if (urlPage) cacheParams.set('page', urlPage);
            const cacheRes = await fetch(`/api/wiki/bootstrap?${cacheParams}`);
            if (stale()) return;
            if (!cacheRes.ok) throw new Error(`cache ${cacheRes.status}`);
            const cachedData = await cacheRes.json();
            if (stale()) return;
            // Branch-mismatch guard: keep the OLD reader, report via regen.error.
            const reqBranch = branchIntentRef.current;
            const builtBranch = (cachedData?.git?.branch ?? '').trim();
            if (reqBranch && builtBranch && reqBranch !== builtBranch) {
              setRegen({ active: false, error:
                `Regenerated context reports branch "${builtBranch}", but "${reqBranch}" was requested. The previous version is still shown.` });
              return;
            }
            // S-001 (bootstrap form): adopt ONLY a genuinely complete
            // snapshot — server-verified is_complete plus a readable initial
            // page; otherwise keep the previous reader and show a recoverable
            // "refreshing" state (the swap must never blank the document).
            const structure: WikiStructure = {
              ...cachedData?.wiki_structure,
              pages: cachedData?.wiki_structure?.pages || [],
              sections: cachedData?.wiki_structure?.sections || [],
              rootSections: cachedData?.wiki_structure?.rootSections || [],
            };
            if (structure.pages.length === 0 || !cachedData?.is_complete || !cachedData?.initial_page) {
              setRegen({ active: false, error: 'Regeneration completed; refreshing the new version…' });
              return;
            }
            const keepId: string = cachedData.initial_page.id;
            // NEW revision: every previously cached body is stale — reset the
            // LRU and seed the kept page's fresh body in the SAME commit so
            // there is no empty-page flash.
            bootstrapRepoKeyRef.current = cachedData.repo_key ?? null;
            wikiRevisionRef.current = cachedData.revision ?? null;
            bootstrapScopeRef.current = `${(branch ?? '').trim()} ${subfolder.trim()}`;
            if (cachedData.repo_key) {
              setEffectiveRepoKey(cachedData.repo_key);
              setResolvedScope(bootstrapScopeRef.current);
            }
            setIsComplete(true);
            resetPageBodies();
            seedPageBody(keepId, cachedData.initial_page.content ?? '');
            setWikiStructure(structure);
            setGeneratedPages(metaFromStructure(structure));
            if (cachedData.git) setGitInfo(cachedData.git);
            if (typeof cachedData.guidance_used !== 'undefined') setGuidanceUsed(cachedData.guidance_used ?? null);
            applyCachedGenerationSettings(cachedData);
            setCurrentPageId(keepId);
            setRegen(null);
          } catch (e) {
            if (stale()) return;
            console.error('Regeneration cache reload failed:', e);
            setRegen({ active: false, error: 'Regeneration completed; refreshing the new version…' });
          }
        } else if (status.status === 'failed' || status.status === 'cancelled') {
          if (claimed) return;
          claimed = true;
          stop();
          setRegen({ active: false, error: status.error ||
            (status.status === 'cancelled' ? 'Regeneration was cancelled.' : 'Regeneration failed.') });
        }
      } catch (pollErr) {
        console.error('Regen polling error:', pollErr);
      } finally {
        inFlight = false;
      }
    }, 2000);
    regenPollRef.current = intervalId;
  }, [applyCachedGenerationSettings]);

  // Backend-driven context generation
  const startBackendGeneration = useCallback(async (
    forceRebuild?: boolean,
    filterOverrides?: { excludedDirs: string; excludedFiles: string; includedDirs: string; includedFiles: string },
    tokenOverride?: string,
    // Step S: when true, this is a REGENERATION of an existing wiki — do NOT
    // touch isLoading/error (that would blank the reader); route progress and
    // terminal states through `regen` + the dedicated pollRegeneration instead.
    regenMode = false,
  ) => {
    // U20-9 P2: a starting generation makes any cached snapshot for this
    // scope untrustworthy — tombstone it (consult: prefetch must never mask
    // a just-completed regeneration).
    evictBootstrap(bootstrapKey({
      owner: effectiveRepoInfo.owner, repo: effectiveRepoInfo.repo,
      repo_type: effectiveRepoInfo.type, language,
      branch: (branchOverride ?? branch ?? '').trim() || null,
      subfolder: (subfolderOverride ?? subfolder).trim() || null,
    }));
    if (regenMode) {
      setRegen({ active: true });
    } else {
      setIsLoading(true);
      setError(null);
      setLoadingMessage('Starting context generation...');
    }
    const myEpoch = scopeEpochRef.current;  // scope captured at op start

    // Use explicit overrides when provided (avoids stale-state race from modal)
    const effExcludedDirs  = filterOverrides ? filterOverrides.excludedDirs  : modelExcludedDirs;
    const effExcludedFiles = filterOverrides ? filterOverrides.excludedFiles : modelExcludedFiles;
    const effIncludedDirs  = filterOverrides ? filterOverrides.includedDirs  : modelIncludedDirs;
    const effIncludedFiles = filterOverrides ? filterOverrides.includedFiles : modelIncludedFiles;

    try {
      const repoUrl = getRepoUrl(effectiveRepoInfo);
      const requestBody: Record<string, unknown> = {
        owner: effectiveRepoInfo.owner,
        repo: effectiveRepoInfo.repo,
        repo_type: effectiveRepoInfo.type,
        provider: 'claude-code-subscription',
        model: 'sonnet',
        language,
      };
      if (effectiveRepoInfo.type === 'local' && effectiveRepoInfo.localPath) {
        requestBody.local_path = effectiveRepoInfo.localPath;
      } else {
        requestBody.repo_url = repoUrl;
      }
      if (branchOverride) requestBody.branch = branchOverride;
      // Subfolder is the effective onboard value: the modal-editable
      // `subfolderOverride` for a FRESH onboard, the URL `subfolder` at regen
      // (they're equal then, since the field is read-only at regen). Mirrors
      // `branchOverride`. Empty ⇒ NO `subfolder` key so the whole-repo
      // generate body stays byte-identical to the pre-feature flow.
      const genSubfolder = (subfolderOverride ?? subfolder).trim();
      if (genSubfolder) requestBody.subfolder = genSubfolder;
      // Prefer the explicit token passed by the caller. On the regenerate-
      // in-place path confirmRefresh does setCurrentToken(token) then calls
      // this synchronously, so `currentToken` state is still the OLD value —
      // using it would POST a stale/absent token. The override fixes that.
      const effToken = tokenOverride ?? currentToken;
      if (effToken) requestBody.token = effToken;
      if (effExcludedDirs)  requestBody.excluded_dirs  = effExcludedDirs;
      if (effExcludedFiles) requestBody.excluded_files = effExcludedFiles;
      if (effIncludedDirs)  requestBody.included_dirs  = effIncludedDirs;
      if (effIncludedFiles) requestBody.included_files = effIncludedFiles;
      if (forceRebuild) requestBody.force_rebuild = true;

      // Filters are persisted by /api/wiki/generate before the job starts.
      // No separate fire-and-forget filter POST needed.

      // Only send custom_guidance when it differs from the on-disk file.
      // Otherwise leave it out so the backend reads the file itself.
      // Guarded by non-empty + dirty, so an empty regen never wipes saved guidance.
      if (guidanceText.trim() && guidanceText !== guidanceFileText) {
        requestBody.custom_guidance = guidanceText;
        // U15-5 (same class as U14L-002): at regen the modal's pre-generate
        // auto-save has ALREADY persisted the text with the correct scope
        // (whole-repo → branch-agnostic legacy file); custom_guidance_save
        // would make the generator write a SECOND, branch-scoped copy that
        // shadows the branch-agnostic file — later editor saves would then be
        // silently ignored by generation. Only the legacy fresh-onboard modal
        // path (branch unresolved, auto-save skipped) still needs the in-run
        // persistence.
        if (!regenMode) requestBody.custom_guidance_save = true;
      }

      if (regenMode) {
        // Immutable, SANITIZED (no token) snapshot so an idempotency-conflict
        // retry replays the exact force_rebuild + filters + guidance; the token
        // rides a separate ephemeral ref and never enters the conflict diff.
        const sanitized: Record<string, unknown> = { ...requestBody };
        delete sanitized.token;
        regenRequestRef.current = sanitized;
        regenTokenRef.current = effToken || null;
      }

      const response = await fetch('/api/wiki/generate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(requestBody),
      });

      // 409 — an active job for this repo exists with different params.
      // Surface the IdempotencyConflictModal so the user can decide
      // whether to view the existing job or cancel and start fresh.
      if (response.status === 409) {
        const body = await response.json().catch(() => ({}));
        if (scopeEpochRef.current !== myEpoch) return; // scope changed mid-await
        const detail = body?.detail ?? {};
        if (detail?.error === 'idempotency_conflict' && detail?.existing_job_id) {
          // The conflict modal RENDERS attempted params — never hand it the raw
          // request body, which can carry the token (codex Step-M review found
          // the fresh path leaking it; the regen path already snapshots
          // sanitized). Strip credentials for BOTH modes.
          const sanitizedAttempt: Record<string, unknown> =
            regenMode && regenRequestRef.current
              ? regenRequestRef.current
              : (() => { const c = { ...requestBody }; delete c.token; return c; })();
          setIdempotencyConflict({
            existing_job_id: detail.existing_job_id,
            existing_params: detail.existing_params ?? {},
            attempted_params: sanitizedAttempt,
          });
          if (regenMode) setRegen(null);
          else { setIsLoading(false); setLoadingMessage(undefined); }
          return;
        }
        // scope_busy: a GENERATE_WIKI/STALE_UPDATE already owns this scope and
        // the force-rebuild was REJECTED. Keep the visible reader; do NOT adopt
        // the owning job's cache (it may be an unrelated STALE_UPDATE that would
        // drop the requested filters/guidance). Report so the user retries once
        // it finishes. (codex Step-S BLOCKER 6.)
        if (detail?.error === 'scope_busy') {
          const owner = detail?.existing_job_id ? ` (job ${detail.existing_job_id})` : '';
          if (regenMode) {
            setRegen({ active: false, error: `Another update${owner} is running on this context — regenerate once it finishes.` });
          } else {
            setError(`This context is busy${owner} — another update is running. Try again once it finishes.`);
            setIsLoading(false); setLoadingMessage(undefined);
          }
          return;
        }
      }

      if (!response.ok) {
        throw new Error(`Failed to start generation: ${response.status}`);
      }

      const { job_id } = await response.json();
      // Scope flipped while this generate request was in flight → this job is
      // for the old scope. Don't attach polling under the new scope's URL;
      // the reload starts/attaches the correct-scope job.
      if (scopeEpochRef.current !== myEpoch) {
        if (regenMode) setRegen(null);
        else { setIsLoading(false); setLoadingMessage(undefined); }
        return;
      }
      console.log('Started backend generation job:', job_id);
      if (regenMode) pollRegeneration(job_id);
      else startJobPolling(job_id);

    } catch (err) {
      console.error('Failed to start backend generation:', err);
      if (regenMode) {
        setRegen({ active: false, error: err instanceof Error ? err.message : 'Failed to start regeneration' });
      } else {
        setError(err instanceof Error ? err.message : 'Failed to start generation');
        setIsLoading(false);
      }
    }
  }, [effectiveRepoInfo, language, currentToken, branchOverride, subfolder, subfolderOverride,
      modelExcludedDirs, modelExcludedFiles, modelIncludedDirs, modelIncludedFiles,
      guidanceText, guidanceFileText, startJobPolling, pollRegeneration]);

  // Step S (codex S-002): retry a regeneration by REPLAYING the exact immutable
  // request snapshot — NOT by reconstructing from current React state (guidance/
  // filters may have changed since the original click). Used by the failed-regen
  // Retry and the idempotency Cancel-and-retry so the retried run is byte-for-byte
  // the one the user confirmed; the token is merged from its ephemeral ref and
  // never lives in the snapshot or the conflict diff.
  const retryRegeneration = useCallback(async () => {
    const body = regenRequestRef.current;
    if (!body) return;
    const myEpoch = scopeEpochRef.current;
    setRegen({ active: true });
    try {
      const token = regenTokenRef.current;
      const response = await fetch('/api/wiki/generate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(token ? { ...body, token } : body),
      });
      if (scopeEpochRef.current !== myEpoch) { setRegen(null); return; }
      if (response.status === 409) {
        const b = await response.json().catch(() => ({}));
        if (scopeEpochRef.current !== myEpoch) { setRegen(null); return; }
        const detail = b?.detail ?? {};
        if (detail?.error === 'idempotency_conflict' && detail?.existing_job_id) {
          setIdempotencyConflict({
            existing_job_id: detail.existing_job_id,
            existing_params: detail.existing_params ?? {},
            attempted_params: body,
          });
          setRegen(null);
          return;
        }
        if (detail?.error === 'scope_busy') {
          const owner = detail?.existing_job_id ? ` (job ${detail.existing_job_id})` : '';
          setRegen({ active: false, error: `Another update${owner} is running on this context — regenerate once it finishes.` });
          return;
        }
      }
      if (!response.ok) throw new Error(`Failed to start regeneration: ${response.status}`);
      const { job_id } = await response.json();
      if (scopeEpochRef.current !== myEpoch) { setRegen(null); return; }
      pollRegeneration(job_id);
    } catch (err) {
      setRegen({ active: false, error: err instanceof Error ? err.message : 'Failed to start regeneration' });
    }
  }, [pollRegeneration]);

  // Cleanup polling on unmount (both the boot poller and the regen poller).
  useEffect(() => {
    return () => {
      if (pollingRef.current) clearInterval(pollingRef.current);
      if (regenPollRef.current) clearInterval(regenPollRef.current);
    };
  }, []);

  // Step S: keep the live snapshot flag current for confirmRefresh's regen-mode
  // decision (see hasReaderSnapshotRef). A scope navigation increments
  // scopeEpochRef and clears the reader, so this naturally goes false then.
  useEffect(() => {
    hasReaderSnapshotRef.current = !!wikiStructure && Object.keys(generatedPages).length > 0;
  }, [wikiStructure, generatedPages]);

  // Memoize repo info to avoid triggering updates in callbacks

  // Scroll to top when the page changes. CR-004: B6 moved the vertical
  // scroller from #wiki-content (now a non-scrolling inner div) to the
  // <main id="wiki-scroll"> shell column, and page nav uses router.push
  // with scroll:false, so we must reset the real scroll owner ourselves.
  useEffect(() => {
    const scroller =
      document.getElementById('wiki-scroll') ??
      document.getElementById('wiki-content');
    if (scroller) {
      scroller.scrollTo({ top: 0, behavior: 'smooth' });
    }
  }, [currentPageId]);

  // Fetch authentication status on component mount
  useEffect(() => {
    const fetchAuthStatus = async () => {
      try {
        setIsAuthLoading(true);
        const response = await fetch('/api/auth/status');
        if (!response.ok) {
          throw new Error(`HTTP error! status: ${response.status}`);
        }
        const data = await response.json();
        setAuthRequired(data.auth_required);
      } catch (err) {
        console.error("Failed to fetch auth status:", err);
        // Assuming auth is required if fetch fails to avoid blocking UI for safety
        setAuthRequired(true);
      } finally {
        setIsAuthLoading(false);
      }
    };

    fetchAuthStatus();
  }, []);




  // Function to export wiki content
  const exportWiki = useCallback(async (format: 'markdown' | 'json') => {
    if (!wikiStructure || Object.keys(generatedPages).length === 0) {
      setExportError('No context to export');
      return;
    }

    try {
      setIsExporting(true);
      setExportError(null);
      setLoadingMessage(`${language === 'ja' ? 'コンテキストを' : 'Exporting context as '} ${format} ${language === 'ja' ? 'としてエクスポート中...' : '...'}`);

      // U20-9: the reader no longer holds every body client-side (lazy
      // pages), so export fetches the FULL payload once, on demand — an
      // explicit user action where the multi-MB cost is fine.
      const fullRes = await fetch(`/api/wiki_cache?${new URLSearchParams(cacheParamsRef.current)}`);
      if (!fullRes.ok) throw new Error(`Error fetching content for export: ${fullRes.status}`);
      const fullData = await fullRes.json();
      const fullPages: Record<string, WikiPage> = fullData?.generated_pages || {};

      // Prepare the pages for export
      const pagesToExport = wikiStructure.pages.map(page => {
        const content = fullPages[page.id]?.content
          || generatedPages[page.id]?.content
          || 'Content not generated';
        return {
          ...page,
          content
        };
      });

      // Get repository URL
      const repoUrl = getRepoUrl(effectiveRepoInfo);

      // Make API call to export wiki
      const response = await fetch(`/export/wiki`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          repo_url: repoUrl,
          type: effectiveRepoInfo.type,
          pages: pagesToExport,
          format
        })
      });

      if (!response.ok) {
        const errorText = await response.text().catch(() => 'No error details available');
        throw new Error(`Error exporting context: ${response.status} - ${errorText}`);
      }

      // Get the filename from the Content-Disposition header if available
      const contentDisposition = response.headers.get('Content-Disposition');
      let filename = `${effectiveRepoInfo.repo}_context.${format === 'markdown' ? 'md' : 'json'}`;

      if (contentDisposition) {
        const filenameMatch = contentDisposition.match(/filename=(.+)/);
        if (filenameMatch && filenameMatch[1]) {
          filename = filenameMatch[1].replace(/"/g, '');
        }
      }

      // Convert the response to a blob and download it
      const blob = await response.blob();
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      window.URL.revokeObjectURL(url);
      document.body.removeChild(a);

    } catch (err) {
      console.error('Error exporting context:', err);
      const errorMessage = err instanceof Error ? err.message : 'Unknown error during export';
      setExportError(errorMessage);
    } finally {
      setIsExporting(false);
      setLoadingMessage(undefined);
    }
  }, [wikiStructure, generatedPages, effectiveRepoInfo, language]);

  // No longer needed as we use the modal directly

  const confirmRefresh = useCallback(async (
    token?: string,
    filterOverrides?: { excludedDirs: string; excludedFiles: string; includedDirs: string; includedFiles: string },
    // Whether this Generate is a REGENERATE of an existing wiki (purge + redo).
    // Snapshotted by the caller at click time from the modal's isRegen — NOT
    // inferred from scope equality. A fresh onboard passes false and must never
    // purge, even when the chosen scope already matches the URL (2nd click /
    // pivot-branch onboard). Only an explicit regenerate force-rebuilds.
    forceRebuild: boolean = false,
  ) => {
    if (token) {
      // T3: keep token out of the URL (browser history / Referer / logs).
      // Hold it in component state for the immediate POST body — the
      // request to /api/wiki/generate carries it and the backend stores
      // it server-side encrypted under the canonical 5-part repo_key.
      // The browser never persists the raw value at rest.
      //
      // Phase 4 E: no separate /api/secrets/token PUT here — that path
      // would build a key from FE state and could race with the
      // canonical resolve. /api/wiki/generate is the single writer.
      setCurrentToken(token);
      setHasStoredToken(true);
    }

    // Step S (codex S-004): a REGENERATION of an existing, on-screen wiki has a
    // FIXED canonical scope — the modal renders branch/subfolder as read-only,
    // so they already equal the URL's canonical identity (the page refuses to
    // load until the branch is canonical). The onboarding canonicalization
    // preflight and navigate-first arm below are therefore redundant for regen,
    // and a preflight failure would write the GLOBAL error state, which the
    // render prioritizes over the reader — blanking the previous version. So
    // POST directly in regen mode and return: no preflight, no navigate, no
    // reader clear. The reader stays until pollRegeneration's atomic swap.
    if (forceRebuild && hasReaderSnapshotRef.current) {
      await startBackendGeneration(forceRebuild, filterOverrides, token, true);
      return;
    }

    // Phase 4 E (codex round 2): the modal allows clearing the branch
    // field to mean "use the repo's remote default". So we ALWAYS
    // resolve canonical server-side here (whether override is empty
    // or explicit) and compare to the current URL branch. If they
    // differ, navigate FIRST so the rest of the FE state machine
    // (cache lookups, completion polling, branch-mismatch guards)
    // transitions onto the new branch in lockstep with the new
    // generation. The branch-change useEffect resets state and the
    // loadData re-run auto-triggers generation under the new URL.
    const curB = (branch ?? '').trim();
    const overrideB = (branchOverride ?? '').trim();
    // Effective onboard subfolder: the modal-editable value for a fresh
    // onboard, the URL value at regen (equal then, field is read-only). A
    // subfolder change is a SCOPE change — handled the same way as a branch
    // change below (navigate first so the URL drives the reload + epoch bump).
    const curSub = (subfolder ?? '').trim();
    const targetSub = (subfolderOverride ?? subfolder).trim();
    let targetBranch = curB;
    try {
      const r = await fetch('/api/branch/canonical', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          repo_type: effectiveRepoInfo.type,
          owner: effectiveRepoInfo.owner,
          repo: effectiveRepoInfo.repo,
          language,
          branch: overrideB || null,
          // Resolve canonical for the scoped identity. Use the EFFECTIVE
          // subfolder (modal-editable at fresh onboard, URL value at regen)
          // so a fresh subfolder onboard resolves the branch for that scope.
          // Empty ⇒ omitted (whole-repo, unchanged).
          ...(targetSub ? { subfolder: targetSub } : {}),
          repo_url: effectiveRepoInfo.type === 'local'
            ? null
            : getRepoUrl(effectiveRepoInfo),
          local_path: effectiveRepoInfo.type === 'local'
            ? (effectiveRepoInfo.localPath || null)
            : null,
          token: token || null,
        }),
      });
      if (r.ok) {
        const j = await r.json();
        // trim: the scope-bound pending-generate key compares against the
        // TRIMMED loaded scope — normalize at the source (codex minor note).
        if (j?.branch) targetBranch = String(j.branch).trim();
      } else {
        const body = await r.json().catch(() => ({}));
        setError(body?.detail || `Could not resolve branch (${r.status}).`);
        setIsLoading(false);
        return;
      }
    } catch {
      setError('Could not reach the server to resolve the branch.');
      setIsLoading(false);
      return;
    }
    if ((targetBranch && targetBranch !== curB) || targetSub !== curSub) {
      // Branch OR subfolder changed → this is a new/different scope. Build the
      // new URL preserving other params; useRouter().push so App Router
      // commits the navigation and the scope-reset effect (keyed on
      // [branch, subfolder]) fires — it bumps scopeEpochRef and re-runs
      // loadData under the new scope. routing through the URL keeps the
      // scopeEpochRef async-correctness intact (no need to bump it here).
      //
      // Modal-first onboarding: loadData no longer auto-starts generation on
      // a fresh URL — it opens the modal. But the user just clicked Generate,
      // so flag that explicit intent BOUND TO ITS TARGET SCOPE: the
      // post-navigation loadData consumes it only when it loads exactly this
      // scope (instead of re-opening the modal). A plain arrival never sets
      // this flag, and a mid-flight scope change orphans (drops) it.
      pendingGenerateRef.current = `${targetBranch}\x00${targetSub}`;
      // Promote the guidance editor's identity to the TARGET scope (codex
      // nuance on the clobber guard): for a scoped onboard the user typed
      // guidance under the unresolved-branch identity; the post-navigation
      // guidance load runs under the resolved key and must treat that text
      // as the SAME user intent, not foreign content to clear.
      if (guidanceEditorKeyRef.current !== null) {
        guidanceEditorKeyRef.current = guidanceIdentityKey(targetBranch, targetSub);
      }
      const sp = new URLSearchParams(searchParams?.toString() ?? '');
      if (targetBranch) sp.set('branch', targetBranch);
      // The fresh-onboard intent is CONSUMED by this navigation (hunt
      // finding 5, codex-confirmed placement): once the canonical branch is
      // committed to the URL, `?onboard=1` has done its job — leaving it in
      // place made every reload of the URL re-enter the fresh-onboard modal
      // path, and it was the standing enabler of the modal-reopen race.
      // (Deleting it EARLIER would break the unauthenticated-resolve skip
      // for private repos — this is the safe point.)
      sp.delete('onboard');
      // Reflect the subfolder so the scoped wiki is viewable and reloads its
      // scope. Single-encode via URLSearchParams (NOT encodeURIComponent) to
      // match branch and the repo page's single-decode read. Empty ⇒ remove
      // any `subfolder=` so the whole-repo URL stays byte-identical.
      if (targetSub) sp.set('subfolder', targetSub);
      else sp.delete('subfolder');
      router.push(`${window.location.pathname}?${sp.toString()}`);
      return;
    }

    // Step S: a REGENERATION of an existing, on-screen wiki must NOT blank the
    // reader — the previous version stays visible until the new cache is
    // atomically swapped in on completion. Only clear the reader for a fresh
    // onboard (no snapshot) or a regen of an incomplete/corrupt wiki that has
    // nothing usable to keep on screen (codex Step-S BLOCKER 9). hasReaderSnapshotRef
    // is read live so confirmRefresh's deps need not include wikiStructure.
    const regenMode = forceRebuild && hasReaderSnapshotRef.current;
    if (!regenMode) {
      // Phase 4: no localStorage cache to clear here — the wiki content
      // is server-authoritative under the branch-aware storage dir.
      setWikiStructure(undefined);
      setCurrentPageId(undefined);
      setGeneratedPages({});
      setError(null);
    }

    await startBackendGeneration(forceRebuild, filterOverrides, token, regenMode);
  }, [effectiveRepoInfo, language, branch, branchOverride, subfolder, subfolderOverride,
      searchParams, router, startBackendGeneration]);

  // All preconditions required before auto-starting generation.
  // Add new conditions here — they automatically apply to every call site.
  const canAutoGenerate = (repoInfo: typeof effectiveRepoInfo, token: string): boolean => {
    // Non-local repo needs auth from either a freshly-typed token or a
    // server-stored encrypted one (Phase 2): the backend will resolve
    // hasStoredToken via the secret store at clone time.
    if (repoInfo.type !== 'local' && !token && !hasStoredToken) return false;
    if (repoInfo.type === 'local' && !repoInfo.localPath) return false;
    return true;
  };

  // Start context generation when component mounts
  useEffect(() => {
    // Phase 4 E (codex round 4): wait for the URL `?branch=` to be
    // canonicalized before starting loadData. The mount-time
    // canonicalize-redirect (above) will populate `branch` shortly via
    // router.replace; the resulting branch-change useEffect resets
    // effectRan and re-fires loadData with the canonical branch in
    // hand. Running loadData without `branch` would 400 on the cache
    // GET and then fire a fresh generation under a missing identity.
    //
    // If the canonical resolve failed, surface the captured error.
    if (!(branch ?? '').trim()) {
      // Fresh onboard with no branch yet (?onboard=1): open the Generate
      // Context modal so the user sets Branch/Subfolder/Token. The modal's
      // Generate resolves the canonical branch WITH the token and starts
      // generation. Without this, a private repo (whose branch can't be
      // resolved unauthenticated) would dead-end on an error here, never
      // reaching the modal where the token is entered.
      if (isFreshOnboard) {
        setIsLoading(false);
        setLoadingMessage(undefined);
        // ONE-SHOT (modal-reopen bug fix): this effect re-fires when its
        // function deps are recreated (guidance/filter saves inside the
        // modal do exactly that), and an unguarded open here re-opened the
        // modal the user's Generate click had just closed. Auto-open only
        // once per repo identity; the user can always reopen manually.
        if (!autoOpenedOnboardModalRef.current) {
          autoOpenedOnboardModalRef.current = true;
          setIsGenerationModalOpen(true);
        }
        return;
      }
      if (earlyError.current) {
        setError(earlyError.current);
        setIsLoading(false);
      }
      return;
    }
    if (effectRan.current === false) {
      effectRan.current = true; // Set to true immediately to prevent re-entry due to StrictMode
      // Record the composite (branch, subfolder) scope this load is for, so
      // a later change to EITHER triggers a reset+reload.
      loadedForScopeRef.current = `${(branch ?? '').trim()}\x00${subfolder}`;

      const loadData = async () => {
        const myEpoch = scopeEpochRef.current;  // scope captured at op start

        // Step M (codex M-002): consume the Add-context handoff BEFORE the
        // cache read — the accepted job writes pages incrementally, so a
        // partial cache would otherwise render as "complete" and the loader
        // would return without ever attaching to the job. Polling adopts
        // incremental pages and the completed cache through its normal paths.
        {
          const handoffKey = contextKey({
            owner: effectiveRepoInfo.owner,
            repo: effectiveRepoInfo.repo,
            repo_type: effectiveRepoInfo.type,
            language,
            branch: (branch ?? '').trim() || null,
            subfolder: (subfolderOverride ?? subfolder).trim() || null,
          });
          const handoffJob = addContext?.consumeAcceptedJob(handoffKey);
          if (handoffJob) {
            console.log('Attaching to handed-off onboarding job:', handoffJob);
            startJobPolling(handoffJob);
            return;
          }
        }

        // Try loading from server-side cache first.
        // U20-9 P2 (SWR): a prefetched/previously-loaded snapshot renders
        // INSTANTLY (no "Checking..." flash); a background revalidation
        // refreshes the shared cache only — the mutation channels
        // (generation/regeneration/delete) evict + re-adopt through their
        // own flows, so a seconds-stale read-only snapshot is acceptable.
        const swrKey = bootstrapKey({
          owner: effectiveRepoInfo.owner, repo: effectiveRepoInfo.repo,
          repo_type: effectiveRepoInfo.type, language,
          branch: (branch ?? '').trim() || null, subfolder,
        });
        const prefetched = getCachedBootstrap(swrKey);
        if (!prefetched) {
          setLoadingMessage(messages.loading?.fetchingCache || 'Checking for cached context...');
        }
        try {
          const params = new URLSearchParams({
            owner: effectiveRepoInfo.owner,
            repo: effectiveRepoInfo.repo,
            repo_type: effectiveRepoInfo.type,
            language: language,
          });
          // Phase 3/4: pass branch so the cache lookup hits the 5-part
          // branch-keyed storage dir. Without this, main and 7.6 share
          // one cache slot and silently overwrite each other.
          const reqB = (branch ?? '').trim();
          if (reqB) params.set('branch', reqB);
          // Subfolder scope: empty ⇒ no param (whole-repo cache lookup,
          // byte-identical). Non-empty resolves the scoped storage dir.
          if (subfolder) params.set('subfolder', subfolder);
          // U20-9: structure-first bootstrap (8-90KB) instead of the full
          // wiki_cache payload (multi-MB) — nav model + the URL-selected
          // page's body in one small round-trip.
          {
            const urlPage0 = new URLSearchParams(window.location.search).get('page');
            if (urlPage0) params.set('page', urlPage0);
          }
          let cachedData: Record<string, any> | null; // eslint-disable-line @typescript-eslint/no-explicit-any
          if (prefetched) {
            cachedData = prefetched as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
            // Cache-only background revalidation (never touches the reader).
            void (async () => {
              try {
                const r = await fetch(`/api/wiki/bootstrap?${params.toString()}`);
                if (r.ok) putCachedBootstrap(swrKey, await r.json());
              } catch { /* revalidation is best-effort */ }
            })();
          } else {
            const response = await fetch(`/api/wiki/bootstrap?${params.toString()}`);
            if (scopeEpochRef.current !== myEpoch) return; // scope changed mid-await
            if (!response.ok) throw new Error(`bootstrap ${response.status}`);
            cachedData = await response.json(); // Returns null if no cache
            putCachedBootstrap(swrKey, cachedData);
          }

          {
            if (scopeEpochRef.current !== myEpoch) return; // scope changed mid-await
            // Adopt when something is READABLE (initial_page ≠ null keeps the
            // old partial-wiki-still-renders behavior); is_complete is kept as
            // server truth for the completeness-sensitive flows.
            if (cachedData && cachedData.wiki_structure && cachedData.wiki_structure.pages?.length > 0 && cachedData.initial_page) {
              // Branch-mismatch guard (UX invariant: a branch mismatch is a
              // blocking error, never a silent banner). If the user asked for
              // a specific branch but the cached wiki was built from a
              // different one, do NOT render the wrong-branch wiki.
              const reqBranch = branchIntentRef.current;
              const builtBranch = (cachedData.git?.branch ?? '').trim();
              if (reqBranch && builtBranch && reqBranch !== builtBranch) {
                setError(
                  `This context was generated from branch "${builtBranch}", but ` +
                  `you requested "${reqBranch}". They are different contexts. ` +
                  `Generate the "${reqBranch}" context, or open the "${builtBranch}" one.`,
                );
                setIsLoading(false);
                setLoadingMessage(undefined);
                return;
              }
              console.log('Using server-cached context data');

              // Capture git info + frozen guidance-used if present
              if (cachedData.git) setGitInfo(cachedData.git);
              if (typeof cachedData.guidance_used !== 'undefined') setGuidanceUsed(cachedData.guidance_used ?? null);

              // Update repoInfo
              if(cachedData.repo) {
                setEffectiveRepoInfo(cachedData.repo);
              } else if (cachedData.repo_url && !effectiveRepoInfo.repoUrl) {
                const updatedRepoInfo = { ...effectiveRepoInfo, repoUrl: cachedData.repo_url };
                setEffectiveRepoInfo(updatedRepoInfo); // Update effective repo info state
                console.log('Using cached repo_url:', cachedData.repo_url);
              }

              // Ensure the cached structure has sections and rootSections
              const cachedStructure = {
                ...cachedData.wiki_structure,
                sections: cachedData.wiki_structure.sections || [],
                rootSections: cachedData.wiki_structure.rootSections || []
              };

              // If sections or rootSections are missing, create intelligent ones based on page titles
              if (!cachedStructure.sections.length || !cachedStructure.rootSections.length) {
                const pages = cachedStructure.pages;
                const sections: WikiSection[] = [];
                const rootSections: string[] = [];

                // Group pages by common prefixes or categories
                const pageClusters = new Map<string, WikiPage[]>();

                // Define common categories that might appear in page titles
                const categories = [
                  { id: 'overview', title: 'Overview', keywords: ['overview', 'introduction', 'about'] },
                  { id: 'architecture', title: 'Architecture', keywords: ['architecture', 'structure', 'design', 'system'] },
                  { id: 'features', title: 'Core Features', keywords: ['feature', 'functionality', 'core'] },
                  { id: 'components', title: 'Components', keywords: ['component', 'module', 'widget'] },
                  { id: 'api', title: 'API', keywords: ['api', 'endpoint', 'service', 'server'] },
                  { id: 'data', title: 'Data Flow', keywords: ['data', 'flow', 'pipeline', 'storage'] },
                  { id: 'models', title: 'Models', keywords: ['model', 'ai', 'ml', 'integration'] },
                  { id: 'ui', title: 'User Interface', keywords: ['ui', 'interface', 'frontend', 'page'] },
                  { id: 'setup', title: 'Setup & Configuration', keywords: ['setup', 'config', 'installation', 'deploy'] }
                ];

                // Initialize clusters with empty arrays
                categories.forEach(category => {
                  pageClusters.set(category.id, []);
                });

                // Add an "Other" category for pages that don't match any category
                pageClusters.set('other', []);

                // Assign pages to categories based on title keywords
                pages.forEach((page: WikiPage) => {
                  const title = page.title.toLowerCase();
                  let assigned = false;

                  // Try to find a matching category
                  for (const category of categories) {
                    if (category.keywords.some(keyword => title.includes(keyword))) {
                      pageClusters.get(category.id)?.push(page);
                      assigned = true;
                      break;
                    }
                  }

                  // If no category matched, put in "Other"
                  if (!assigned) {
                    pageClusters.get('other')?.push(page);
                  }
                });

                // Create sections for non-empty categories
                for (const [categoryId, categoryPages] of pageClusters.entries()) {
                  if (categoryPages.length > 0) {
                    const category = categories.find(c => c.id === categoryId) ||
                                    { id: categoryId, title: categoryId === 'other' ? 'Other' : categoryId.charAt(0).toUpperCase() + categoryId.slice(1) };

                    const sectionId = `section-${categoryId}`;
                    sections.push({
                      id: sectionId,
                      title: category.title,
                      pages: categoryPages.map((p: WikiPage) => p.id)
                    });
                    rootSections.push(sectionId);

                    // Update page parentId
                    categoryPages.forEach((page: WikiPage) => {
                      page.parentId = sectionId;
                    });
                  }
                }

                // If we still have no sections (unlikely), fall back to importance-based grouping
                if (sections.length === 0) {
                  const highImportancePages = pages.filter((p: WikiPage) => p.importance === 'high').map((p: WikiPage) => p.id);
                  const mediumImportancePages = pages.filter((p: WikiPage) => p.importance === 'medium').map((p: WikiPage) => p.id);
                  const lowImportancePages = pages.filter((p: WikiPage) => p.importance === 'low').map((p: WikiPage) => p.id);

                  if (highImportancePages.length > 0) {
                    sections.push({
                      id: 'section-high',
                      title: 'Core Components',
                      pages: highImportancePages
                    });
                    rootSections.push('section-high');
                  }

                  if (mediumImportancePages.length > 0) {
                    sections.push({
                      id: 'section-medium',
                      title: 'Key Features',
                      pages: mediumImportancePages
                    });
                    rootSections.push('section-medium');
                  }

                  if (lowImportancePages.length > 0) {
                    sections.push({
                      id: 'section-low',
                      title: 'Additional Information',
                      pages: lowImportancePages
                    });
                    rootSections.push('section-low');
                  }
                }

                cachedStructure.sections = sections;
                cachedStructure.rootSections = rootSections;
              }

              // Restore last-used file filters so the modal pre-populates correctly
              applyCachedGenerationSettings(cachedData);

              // U20-9: adopt the bootstrap snapshot — meta for every page,
              // ONE body seeded (the requested/first page), lazy for the rest.
              bootstrapRepoKeyRef.current = cachedData.repo_key ?? null;
              wikiRevisionRef.current = cachedData.revision ?? null;
              bootstrapScopeRef.current = `${(branch ?? '').trim()} ${subfolder.trim()}`;
              if (cachedData.repo_key) {
                setEffectiveRepoKey(cachedData.repo_key);
                setResolvedScope(bootstrapScopeRef.current);
              }
              setIsComplete(!!cachedData.is_complete);
              resetPageBodies();
              if (cachedData.initial_page?.id) {
                seedPageBody(cachedData.initial_page.id, cachedData.initial_page.content ?? '');
              }
              setWikiStructure(cachedStructure);
              setGeneratedPages(metaFromStructure(cachedStructure));
              setCurrentPageId(
                cachedData.initial_page?.id
                ?? (cachedStructure.pages.length > 0 ? cachedStructure.pages[0].id : undefined));
              setIsLoading(false);
              setLoadingMessage(undefined);
              // The eager mount-time useEffect already opens the modal
              // when `?intent=generate` is in the URL — no extra work
              // needed here. We DON'T strip intent from the URL;
              // refreshing while the modal is open is fine UX (the
              // modal re-opens with the same intent), and the
              // router.replace previously here caused races that
              // silently dropped the modal on flaky paths.
              return; // Exit if cache is successfully loaded
            } else if (cachedData) {
              // Wiki directory exists but has no completed pages (incomplete/corrupted generation).
              // Don't auto-trigger a new job — open the modal so the user can choose to regenerate.
              if (scopeEpochRef.current !== myEpoch) return; // scope changed → don't apply
              console.log('Wiki exists on disk but has no completed pages. Opening regeneration modal.');
              // Restore filters if present
              applyCachedGenerationSettings(cachedData);
              setWikiExistsOnDisk(true);
              setIsLoading(false);
              setLoadingMessage(undefined);
              setIsGenerationModalOpen(true);
              return;
            } else {
              console.log('No valid context data in server cache or cache is empty.');
            }
          }
        } catch (error) {
          // Non-ok bootstrap responses throw above — cache is optional, so
          // fall through to the no-wiki flow either way.
          console.error('Error loading from server cache:', error);
        }

        // No completed wiki. Before starting a new job, check whether one
        // is already active (PENDING / RUNNING / RATE_LIMITED). Attach to it
        // instead of creating a duplicate (avoids spurious 409 conflicts).
        //
        // Phase 4 E: query under the canonical 5-part `effectiveRepoKey`
        // — a 4-part query would silently miss any branch-aware job
        // and produce a spurious 409 on the create attempt below.
        // If the canonical key isn't resolved yet, fall through and
        // let create_job idempotency handle any collision.
        if (!effectiveRepoKey) {
          console.warn('Active-job check skipped: canonical repo_key not yet resolved');
        }
        try {
          if (!effectiveRepoKey) throw new Error('canonical repo_key pending');
          const activeRes = await fetch(`/api/jobs?repo_key=${encodeURIComponent(effectiveRepoKey)}&limit=5`);
          if (activeRes.ok) {
            const jobs: Array<{
              job_id: string; status: string; job_type: string;
              params?: { branch?: string | null; subfolder?: string | null };
            }> = await activeRes.json();
            if (scopeEpochRef.current !== myEpoch) return; // scope changed mid-await
            const reqBranch = branchIntentRef.current;
            // Effective subfolder scope — folds in the modal override exactly
            // like branchIntentRef folds in branchOverride, so a fresh-onboard
            // job (created with the typed subfolder) is matched once the URL
            // resync settles. Equal to the URL subfolder at regen.
            const reqSubfolder = (subfolderOverride ?? subfolder).trim();
            const active = jobs.find(
              j => j.job_type === 'GENERATE_WIKI' &&
                   ['PENDING', 'RUNNING', 'RATE_LIMITED'].includes(j.status) &&
                   // Scope-aware attach: only latch onto a job whose (branch,
                   // subfolder) matches the CURRENT scope. Attaching to a
                   // different-branch OR different-subfolder job would show the
                   // wrong codebase's wiki (silent contradiction). The backend
                   // omits subfolder from whole-repo job params, so compare
                   // against '' there. effectiveRepoKey already folds the
                   // subfolder into its hash, so jobs returned for THIS key are
                   // normally same-scope; this is defense-in-depth against a
                   // stale (old-scope) effectiveRepoKey during a transition.
                   (!reqBranch ||
                    (j.params?.branch ?? '').trim() === reqBranch) &&
                   (j.params?.subfolder ?? '').trim() === reqSubfolder,
            );
            if (active) {
              console.log('Attaching to active generation job:', active.job_id);
              startJobPolling(active.job_id);
              return;
            }
          }
        } catch (e) {
          console.warn('Active-job check failed, will start new generation', e);
        }

        // Final epoch gate: never act on an old-scope load after a
        // branch/subfolder flip (the reload will handle the new scope).
        if (scopeEpochRef.current !== myEpoch) return;

        // The user already clicked Generate and confirmRefresh navigated to
        // this (new-scope) URL — honor that EXPLICIT intent and start
        // generation now, under the resolved scope, rather than re-opening the
        // modal. Checked BEFORE the canAutoGenerate token gate on purpose: a
        // fresh onboard always changes the branch (empty URL → resolved
        // branch), which routes the click through here; gating on a token
        // first would SILENTLY drop the click for a public repo (no token
        // needed) or a Chrome-autofilled token React never captured — the
        // "click Generate → flash → nothing happens" bug. Honor the click and
        // let the backend decide: a public repo succeeds; a private repo with
        // no usable token fails at clone with a clear error, which is far
        // better than an identical modal silently reopening. Consume the
        // one-shot intent so a later plain reload of this URL opens the modal.
        if (pendingGenerateRef.current !== null) {
          // SCOPE-BOUND (hunt finding 3, codex-confirmed): honor the intent
          // only when this load IS the scope the user clicked Generate for;
          // any other scope reaching here means the user navigated away
          // mid-flight — the intent is stale and is dropped, never replayed
          // onto a scope they did not ask to generate.
          const loadedScope = `${(branch ?? '').trim()}\x00${subfolder}`;
          const matches = pendingGenerateRef.current === loadedScope;
          pendingGenerateRef.current = null;
          if (matches) {
            console.log('Pending generate intent — starting backend context generation.');
            startBackendGeneration();
            return;
          }
          console.log('Pending generate intent was for a different scope — dropped.');
        }

        // No explicit click: a non-local repo with neither a typed nor a
        // stored token can't usefully auto-anything — open the modal so the
        // user can supply one (rather than auto-starting a doomed clone).
        if (!canAutoGenerate(effectiveRepoInfo, currentToken)) {
          setIsLoading(false);
          setLoadingMessage(undefined);
          setIsGenerationModalOpen(true);
          return;
        }

        // FRESH ONBOARD (modal-first): no completed wiki, no incomplete
        // wiki dir, and no active job for this (branch, subfolder) identity.
        // Do NOT auto-start generation — that would drop the user straight
        // into a "Generating: 0/0" spinner with no chance to set the
        // (now modal-only) Subfolder field, choose a Branch, or adjust
        // filters/guidance. Instead open the Generate Context modal with
        // isRegen=false (generatedPages is empty + wikiExistsOnDisk is false
        // here, so the modal renders fresh with Branch AND Subfolder
        // EDITABLE). The user reviews/sets options and clicks Generate,
        // which routes through confirmRefresh → startBackendGeneration using
        // branchOverride/subfolderOverride + the modal's filters/guidance,
        // and (when the scope changes) updates the URL to ?subfolder=….
        console.log('No wiki for this identity — opening Generate Context modal (fresh onboard).');
        setIsLoading(false);
        setLoadingMessage(undefined);
        setIsGenerationModalOpen(true);
      };

      loadData();

    } else {
      console.log('Skipping duplicate repository fetch/cache check');
    }

  // reloadNonce is bumped by the branch-change effect to re-run this
  // one-shot loader for the new branch. subfolder/branch are part of the
  // URL identity and a change to either remounts or trips the branch-change
  // reset (which bumps reloadNonce), so they are intentionally omitted here.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reloadNonce, effectiveRepoInfo, effectiveRepoInfo.owner, effectiveRepoInfo.repo, effectiveRepoInfo.type, language, messages.loading?.fetchingCache, startBackendGeneration, startJobPolling, applyCachedGenerationSettings]);

  // Load stored guidance for this repo identity (any repo type).
  useEffect(() => {
    if (!effectiveRepoInfo.owner || !effectiveRepoInfo.repo || !effectiveRepoInfo.type) return;
    const sp = new URLSearchParams({
      owner: effectiveRepoInfo.owner,
      repo: effectiveRepoInfo.repo,
      repo_type: effectiveRepoInfo.type,
    });
    // Guidance is per-wiki-identity. For a SUBFOLDER wiki we must scope by
    // (branch, subfolder) — the backend requires `branch` when `subfolder`
    // is set (400 otherwise), and an unscoped read would return the WRONG
    // (legacy whole-repo) guidance. So for a scoped wiki we send branch +
    // subfolder, and if the branch isn't resolved yet we SKIP the call
    // entirely (never issue a legacy unscoped read for a scoped wiki). The
    // branch deps below re-run this effect once the branch is known.
    // For the whole repo we send NEITHER (the legacy repo-level path —
    // byte-identical to today, no regression).
    const reqB = (branchOverride ?? branch ?? '').trim();
    // Effective subfolder scope — modal-editable at fresh onboard, URL value
    // at regen (mirrors reqB). For a scoped wiki guidance is read under
    // (branch, subfolder); for the whole repo neither is sent (legacy path).
    const reqSub = (subfolderOverride ?? subfolder).trim();
    if (reqSub) {
      if (!reqB) return;   // scoped wiki, branch not resolved yet → wait
      sp.set('branch', reqB);
      sp.set('subfolder', reqSub);
    }
    // Dedupe: claim this exact identity synchronously so a re-render during
    // the async window can't spawn a duplicate fetch. The branch component is
    // only part of the key for a scoped wiki, so a branch edit on a
    // WHOLE-REPO wiki (legacy/branch-agnostic guidance) does NOT re-fetch —
    // no per-keystroke refetch loop. CRITICAL: the claim is rolled back to
    // null on EVERY non-success path (non-2xx, no data, cancelled, error,
    // cleanup) so the key stays pinned ONLY after a successful apply — a
    // failed/cancelled/scope-changed load never permanently skips a retry.
    const loadKey = `${effectiveRepoInfo.owner}\x00${effectiveRepoInfo.repo}\x00${effectiveRepoInfo.type}\x00${reqSub ? reqB : ''}\x00${reqSub}`;
    if (guidanceLoadedKeyRef.current === loadKey) return;
    guidanceLoadedKeyRef.current = loadKey;          // claim (in-flight)
    const releaseClaim = () => {
      if (guidanceLoadedKeyRef.current === loadKey) guidanceLoadedKeyRef.current = null;
    };

    let cancelled = false;
    const myEpoch = scopeEpochRef.current;  // scope captured at op start
    const qs = sp.toString();
    (async () => {
      try {
        const r = await fetch(`/api/wiki/guidance?${qs}`);
        // Drop (and un-pin) if scope changed mid-flight or the response is
        // non-ok — so the next run re-fetches this identity.
        if (cancelled || scopeEpochRef.current !== myEpoch) { releaseClaim(); return; }
        if (!r.ok) { releaseClaim(); return; }
        const d = await r.json();
        if (cancelled || scopeEpochRef.current !== myEpoch) { releaseClaim(); return; }
        if (!d) { releaseClaim(); return; }
        // Success → the claim becomes the pinned key (left as-is).
        // Always track the on-disk baseline (drives dirty-state for the editor).
        // CLOBBER GUARD (codex-verified ordering): capture the OLD baseline
        // BEFORE updating it; apply the loaded text to the EDITOR only when
        // the editor is clean or belongs to a different identity. A dirty
        // same-identity editor (user typed while this GET was in flight)
        // keeps the user's text — the fresh baseline then renders it as
        // "Unsaved changes", exactly right.
        const oldBaseline = guidanceFileTextRef.current;
        const nextBaseline = d.text || '';
        const sameIdentity = guidanceEditorKeyRef.current === loadKey;
        setGuidanceFileText(nextBaseline);
        guidanceFileTextRef.current = nextBaseline;
        setGuidancePath(d.path || '');
        setGuidanceText(prev =>
          (sameIdentity && prev !== oldBaseline) ? prev : nextBaseline);
        guidanceEditorKeyRef.current = loadKey;
      } catch (e) {
        releaseClaim();   // transient failure → allow a retry of this identity
        if (cancelled) return;
        console.warn('guidance load failed', e);
      }
    })();
    // Cleanup: a scope/identity change re-runs this effect; release the claim
    // so the new run isn't blocked, and flip cancelled so the in-flight apply
    // is dropped.
    return () => { cancelled = true; releaseClaim(); };
  }, [effectiveRepoInfo.owner, effectiveRepoInfo.repo, effectiveRepoInfo.type, subfolder, subfolderOverride, branch, branchOverride]);

  const saveGuidance = useCallback(async () => {
    setGuidanceBusy(true);
    try {
      const body: Record<string, unknown> = {
        owner: effectiveRepoInfo.owner,
        repo: effectiveRepoInfo.repo,
        repo_type: effectiveRepoInfo.type,
        text: guidanceText,
      };
      // Scope the SAVE to the subfolder wiki's identity (branch + subfolder)
      // so it doesn't overwrite the whole-repo / legacy guidance file. A
      // scoped wiki MUST carry a branch — if it isn't resolved yet, refuse
      // rather than fall back to a legacy unscoped write (which would
      // clobber the wrong file). Uses the EFFECTIVE subfolder (modal-editable
      // at fresh onboard, URL value at regen). Empty subfolder ⇒ neither field
      // sent (legacy path, byte-identical).
      const reqSub = (subfolderOverride ?? subfolder).trim();
      if (reqSub) {
        const reqB = (branchOverride ?? branch ?? '').trim();
        if (!reqB) {
          // FRESH ONBOARD (hunt finding 1, codex-confirmed): a scoped
          // onboard with the Branch field left blank has no resolved branch
          // yet — the branch is resolved by the Generate click DOWNSTREAM of
          // this save. Throwing here hard-blocked the whole onboard (the
          // modal's auto-save runs before onGenerate and its catch never
          // calls it). Skipping is LOSSLESS on this path: the generate
          // request carries the dirty guidance as custom_guidance +
          // custom_guidance_save=true and the backend persists it under the
          // resolved identity during generation. At REGEN a wiki exists and
          // the branch is always resolved, so a scoped save must still
          // refuse rather than clobber the legacy unscoped file.
          const isFreshOnboardSave =
            Object.keys(generatedPages).length === 0 && !wikiExistsOnDisk;
          if (isFreshOnboardSave) return;
          throw new Error(
            'Cannot save subfolder-scoped guidance until the branch is ' +
            'resolved. Retry in a moment.',
          );
        }
        body.branch = reqB;
        body.subfolder = reqSub;
      }
      const res = await fetch('/api/wiki/guidance', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error(`save failed: ${res.status}`);
      setGuidanceFileText(guidanceText);
      // Keep the live baseline mirror + editor identity in sync after a
      // successful save (clobber-guard bookkeeping).
      guidanceFileTextRef.current = guidanceText;
      guidanceEditorKeyRef.current = guidanceIdentityKey();
    } finally {
      setGuidanceBusy(false);
    }
  }, [effectiveRepoInfo.owner, effectiveRepoInfo.repo, effectiveRepoInfo.type, guidanceText, subfolder, subfolderOverride, branch, branchOverride, generatedPages, wikiExistsOnDisk]);



  // B2: page selection is URL-backed via ?page=<id>. All identity params
  // (type/language/branch/subfolder/repo_url/local_path) are preserved —
  // only `page` changes — so wiki pages are bookmarkable and Back/Forward
  // navigates reading history. The scope-reset effect is keyed on
  // branch\x00subfolder only, so writing ?page= never triggers a reload.
  const urlPage = searchParams.get('page') || undefined;

  const handlePageSelect = (pageId: string) => {
    if (!pageId || pageId === currentPageId) return;
    setCurrentPageId(pageId); // optimistic; the URL effect reconciles
    const sp = new URLSearchParams(searchParams?.toString() ?? '');
    sp.set('page', pageId);
    router.push(`${window.location.pathname}?${sp.toString()}`, { scroll: false });
  };

  // Reconcile currentPageId with ?page= once the structure is known.
  // Invalid/missing page → fall back to the first page and canonicalize
  // the URL with replace (no history entry for the correction).
  useEffect(() => {
    if (!wikiStructure || wikiStructure.pages.length === 0) return;
    const valid = (id?: string) =>
      !!id && wikiStructure.pages.some((p) => p.id === id && !p.isSection);
    if (valid(urlPage)) {
      if (urlPage !== currentPageId) setCurrentPageId(urlPage);
      return;
    }
    const fallback =
      wikiStructure.pages.find((p) => !p.isSection)?.id ??
      wikiStructure.pages[0].id;
    if (fallback && fallback !== currentPageId) setCurrentPageId(fallback);
    if (urlPage && !valid(urlPage) && fallback) {
      const sp = new URLSearchParams(searchParams?.toString() ?? '');
      sp.set('page', fallback);
      router.replace(`${window.location.pathname}?${sp.toString()}`, { scroll: false });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wikiStructure, urlPage]);

  const [isGenerationModalOpen, setIsGenerationModalOpen] = useState(false);

  // B3: register this page's context model with the global sidebar, gated
  // on a RESOLVED canonical identity (effectiveRepoKey) so a half-resolved
  // or stale scope never registers. The sidebar does not render from this
  // yet (that is B5) — this establishes the identity-gated bridge and its
  // clean unregister. contextKey() must exactly match the sidebar's
  // URL-derived key for the registration to be shown.
  const { register: registerContextSidebar, unregister: unregisterContextSidebar } =
    useContextSidebar();
  const registeredKeyRef = useRef<string | null>(null);
  useEffect(() => {
    // B6 (biggest-risk guard): while the canonical scope is unresolved,
    // the sidebar panel must NOT show a stale/over-permissive context —
    // actively unregister the previous scope rather than merely returning,
    // so no prior branch's controls (carrying the old repoKey) linger.
    if (!effectiveRepoKey || scopeResolvePending) {
      if (registeredKeyRef.current) {
        unregisterContextSidebar(registeredKeyRef.current);
        registeredKeyRef.current = null;
      }
      return;
    }
    const key = contextKey({
      owner: effectiveRepoInfo.owner,
      repo: effectiveRepoInfo.repo,
      repo_type: effectiveRepoInfo.type,
      language,
      branch: branchOverride ?? branch ?? null,
      subfolder: (subfolderOverride ?? subfolder) || null,
    });
    registeredKeyRef.current = key;
    registerContextSidebar({
      contextKey: key,
      name: wikiStructure?.title || `${effectiveRepoInfo.owner}/${effectiveRepoInfo.repo}`,
      owner: effectiveRepoInfo.owner,
      repo: effectiveRepoInfo.repo,
      // Display-only provider label (U8): the stored type says 'github' even
      // for self-hosted GitLab; the identity card should say the real host.
      repoType: platformOf(effectiveRepoInfo.type, repoUrl).key,
      branch: branchOverride ?? branch ?? null,
      subfolder: (subfolderOverride ?? subfolder) || null,
      git: gitInfo,
      guidanceQuote: guidanceUsed
        ? guidanceUsed.split('\n').find((l) => l.trim()) ?? null
        : null,
      dirty: gitInfo?.dirty ?? false,
      wikiStructure,
      currentPageId,
      // Step S: during a regeneration the strip is driven by `regen` (progress
      // + error + Retry) while the reader keeps showing the previous version;
      // otherwise it mirrors the boot load.
      generation: regen
        ? { active: regen.active, error: regen.error ?? null, phase: regen.phase,
            pagesTotal: regen.pagesTotal, pagesDone: regen.pagesDone }
        : { active: isLoading, error: error || null },
      repoKey: effectiveRepoKey,
      // B6: mirror the OLD render gate exactly — Configure existed only
      // after loading, with no error, and with a structure. A blanket
      // `true` would break branch_identity_phase0's toHaveCount(0) on a
      // blocking identity error once the panel is the only control.
      // Disable Configure while a regeneration runs so a second click can't
      // fire a duplicate force-rebuild (codex Step-S BLOCKER 10).
      canConfigure: !isLoading && !error && !!wikiStructure && !regen?.active,
      canAutoUpdate: Object.keys(generatedPages).length > 0 && !!effectiveRepoKey,
      canExport: Object.keys(generatedPages).length > 0 && !!effectiveRepoKey,
      canDownloadSkill: Object.keys(generatedPages).length > 0 && !!effectiveRepoKey,
      exportHref: effectiveRepoKey ? `/api/wiki/pages-zip/${effectiveRepoKey}` : undefined,
      tokenWarning:
        tokenState &&
        (tokenState.state === 'expired' ||
          tokenState.state === 'expiring' ||
          tokenState.state === 'auth_failing')
          ? {
              state: tokenState.state,
              expiresAt: tokenState.expires_at,
              daysLeft: tokenState.days_left,
            }
          : null,
      onConfigure: () => setIsGenerationModalOpen(true),
      onUpdateToken: () => setIsGenerationModalOpen(true),
      onSelectPage: handlePageSelect,
      onDownloadSkill: () => {
        setSkillServerUrl(window.location.origin);
        setSkillModalOpen(true);
      },
      // Step S: retry a FAILED regeneration in place (keeps the old reader) by
      // replaying the exact request snapshot. Only meaningful when regen.error
      // is set and a snapshot exists.
      onRetry: regen?.error && regenRequestRef.current
        ? () => { void retryRegeneration(); }
        : undefined,
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [effectiveRepoKey, scopeResolvePending, wikiStructure, currentPageId,
      branchOverride, subfolderOverride, branch, subfolder, language, gitInfo,
      guidanceUsed, isLoading, error, generatedPages, tokenState, regen,
      retryRegeneration, registerContextSidebar, unregisterContextSidebar]);

  // Clean unregister on unmount (identity-gated inside the provider).
  useEffect(() => {
    return () => {
      if (registeredKeyRef.current) unregisterContextSidebar(registeredKeyRef.current);
    };
  }, [unregisterContextSidebar]);

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-[color:var(--canvas)]">
      <style>{wikiStyles}</style>

      {/* A13 (user, 2026-07-12): the page's own Home header is gone — the
          global sidebar owns navigation now, so content starts flush. */}

      <main id="wiki-scroll" className="min-h-0 w-full flex-1 overflow-y-auto overflow-x-hidden">
        {isLoading ? (
          /* U20-8: a frameless, PANE-CENTERED indicator — the old version was
             a bordered card hugging the top of the pane, which read as a
             stray white band. */
          <div className="flex min-h-full flex-col items-center justify-center p-8">
            <div className="relative mb-6">
              <div className="absolute -inset-4 bg-[color:var(--accent)]/10 rounded-full blur-md animate-pulse"></div>
              <div className="relative flex items-center justify-center">
                <div className="w-3 h-3 bg-[color:var(--accent)]/70 rounded-full animate-pulse"></div>
                <div className="w-3 h-3 bg-[color:var(--accent)]/70 rounded-full animate-pulse delay-75 mx-2"></div>
                <div className="w-3 h-3 bg-[color:var(--accent)]/70 rounded-full animate-pulse delay-150"></div>
              </div>
            </div>
            <p className="text-[color:var(--text-default)] text-center mb-3">
              {loadingMessage || messages.common?.loading || 'Loading...'}
              {isExporting && (messages.loading?.preparingDownload || ' Please wait while we prepare your download...')}
            </p>

            {/* Progress bar for page generation */}
            {wikiStructure && (() => {
              const completedCount = Object.keys(generatedPages).length;
              const totalCount = wikiStructure.pages.length;
              const pending = wikiStructure.pages.filter(p => !generatedPages[p.id]);
              const pendingCount = pending.length;
              return (
                <div className="w-full max-w-md mt-3">
                  <div className="bg-[color:var(--surface-2)]/50 rounded-full h-2 mb-3 overflow-hidden border border-[color:var(--border-subtle)]">
                    <div
                      className="bg-[color:var(--accent)] h-2 rounded-full transition-all duration-300 ease-in-out"
                      style={{
                        width: `${Math.max(5, 100 * completedCount / Math.max(totalCount, 1))}%`
                      }}
                    />
                  </div>
                  <p className="text-xs text-[color:var(--text-muted)] text-center">
                    {language === 'ja'
                      ? `${totalCount}ページ中${completedCount}ページ完了`
                      : messages.repoPage?.pagesCompleted
                          ? messages.repoPage.pagesCompleted
                              .replace('{completed}', completedCount.toString())
                              .replace('{total}', totalCount.toString())
                          : `${completedCount} of ${totalCount} pages completed`}
                  </p>

                  {/* Show list of pending pages */}
                  {pendingCount > 0 && (
                    <div className="mt-4 text-xs">
                      <p className="text-[color:var(--text-muted)] mb-2">
                        {messages.repoPage?.currentlyProcessing || 'Currently processing:'}
                      </p>
                      <ul className="text-[color:var(--text-default)] space-y-1">
                        {pending.slice(0, 3).map(p => (
                          <li key={p.id} className="truncate border-l-2 border-[color:var(--accent)]/30 pl-2">{p.title}</li>
                        ))}
                        {pendingCount > 3 && (
                          <li className="text-[color:var(--text-muted)]">
                            {language === 'ja'
                              ? `...他に${pendingCount - 3}ページ`
                              : messages.repoPage?.andMorePages
                                  ? messages.repoPage.andMorePages.replace('{count}', (pendingCount - 3).toString())
                                  : `...and ${pendingCount - 3} more`}
                          </li>
                        )}
                      </ul>
                    </div>
                  )}
                </div>
              );
            })()}
          </div>
        ) : error ? (
          <div className="bg-[color:var(--danger-soft)]/5 border border-[color:var(--danger)]/30 rounded-lg p-5 mb-4 shadow-sm">
            <div className="flex items-center text-[color:var(--danger-fg)] mb-3">
              <FaExclamationTriangle className="mr-2" />
              <span className="font-bold">{messages.repoPage?.errorTitle || messages.common?.error || 'Error'}</span>
            </div>
            {/* data-testid: the branch-identity specs anchor here — the old
                selector was CLASS-coupled (p.text-[var(--foreground)]) and
                silently broke when D4 retokened the class. */}
            <p data-testid="page-error-text" className="text-[color:var(--text-default)] text-sm mb-3">{error}</p>
            <p className="text-[color:var(--text-muted)] text-xs">
              {messages.repoPage?.errorMessageDefault || 'Please check that your repository exists and is public. Valid formats are "owner/repo", "https://github.com/owner/repo", "https://gitlab.com/owner/repo", "https://bitbucket.org/owner/repo", or local folder paths like "C:\\path\\to\\folder" or "/path/to/folder".'}
            </p>
            <div className="mt-5">
              <Link
                href="/"
                className="bg-[color:var(--accent)] text-[color:var(--on-accent)] hover:bg-[color:var(--accent-hover)] transition-colors rounded-md px-5 py-2 inline-flex items-center gap-1.5"
              >
                <FaHome className="text-sm" />
                {messages.repoPage?.backToHome || 'Back to Home'}
              </Link>
            </div>
          </div>
        ) : wikiStructure ? (
          // B6: single-column document surface — the wiki tree + actions
          // now live in the global sidebar's context panel.
          <div className="w-full">
            {/* Step S: a regeneration is running — the document below is the
                PREVIOUS successful version; it is atomically replaced when the
                new build completes. Detailed counts live in the sidebar strip;
                this banner exists because the sidebar may be collapsed or on
                "All contexts". */}
            {regen?.active && (
              <div
                role="status"
                aria-live="polite"
                data-testid="regen-banner"
                className="flex items-center gap-2 border-b border-[color:var(--border-subtle)] bg-[color:var(--info-soft)] px-6 py-2 text-[13px] text-[color:var(--info-fg)]"
              >
                <FaSync className="animate-spin text-[11px]" aria-hidden />
                Regenerating context — you are viewing the previous successful version.
              </div>
            )}
            <div id="wiki-content" className="w-full p-6 lg:p-8" aria-busy={!!pageLoadingId}>
              {currentPageId && generatedPages[currentPageId] ? (
                (() => {
                  // U20-9: body resolution — LRU first, then any content the
                  // generation poller carried; null means "still streaming".
                  const currentBody =
                    pageBodiesRef.current.get(currentPageId)
                    ?? (generatedPages[currentPageId].content || null);
                  if (currentBody == null) {
                    return (
                      <div className="flex min-h-[40vh] flex-col items-center justify-center text-[color:var(--text-muted)]">
                        {pageLoadError === currentPageId ? (
                          <>
                            <p className="mb-3 text-sm" data-testid="page-body-error">
                              Could not load this page.
                            </p>
                            <button
                              type="button"
                              className="rounded-md bg-[color:var(--surface-2)] px-3 py-1.5 text-sm hover:bg-[color:var(--surface-hover)]"
                              onClick={() => setBodiesVersion(v => v + 1)}
                            >
                              Retry
                            </button>
                          </>
                        ) : (
                          <>
                            <div className="mb-3 flex items-center justify-center gap-1.5">
                              <span className="size-2 animate-pulse rounded-full bg-[color:var(--accent)]/70" />
                              <span className="size-2 animate-pulse rounded-full bg-[color:var(--accent)]/70 [animation-delay:75ms]" />
                              <span className="size-2 animate-pulse rounded-full bg-[color:var(--accent)]/70 [animation-delay:150ms]" />
                            </div>
                            <p className="text-sm">{generatedPages[currentPageId].title}</p>
                          </>
                        )}
                      </div>
                    );
                  }
                  return (
                <div className="max-w-[900px] xl:max-w-[1000px] mx-auto">
                  {/* U16 (codex round-1 §4): generated pages open with their
                      own H1 — render the reader's title header only when the
                      body does NOT, so every page stops showing its name
                      twice. */}
                  {!/^\s*#\s/.test(currentBody) && (
                    <h3 className="text-xl font-bold text-[color:var(--text-default)] mb-4 break-words">
                      {generatedPages[currentPageId].title}
                    </h3>
                  )}
                  <div className="prose prose-sm md:prose-base lg:prose-lg max-w-none">
                    <Markdown
                      content={currentBody}
                      onWikiLinkClick={(href) => {
                        const target = resolveWikiHref(href, currentPageId, generatedPages);
                        if (target) handlePageSelect(target); // B2: URL-backed
                      }}
                    />
                  </div>

                  {generatedPages[currentPageId].relatedPages.length > 0 && (
                    <div className="mt-8 pt-4 border-t border-[color:var(--border-subtle)]">
                      <h4 className="text-sm font-semibold text-[color:var(--text-muted)] mb-3">
                        {messages.repoPage?.relatedPages || 'Related Pages:'}
                      </h4>
                      <div className="flex flex-wrap gap-2">
                        {generatedPages[currentPageId].relatedPages.map(relatedId => {
                          const relatedPage = wikiStructure.pages.find(p => p.id === relatedId);
                          return relatedPage ? (
                            <button
                              key={relatedId}
                              className="bg-[color:var(--accent)]/10 hover:bg-[color:var(--accent)]/20 text-xs text-[color:var(--accent-fg)] px-3 py-1.5 rounded-md transition-colors truncate max-w-full border border-[color:var(--accent)]/20"
                              onClick={() => handlePageSelect(relatedId)}
                            >
                              {relatedPage.title}
                            </button>
                          ) : null;
                        })}
                      </div>
                    </div>
                  )}
                </div>
                  );
                })()
              ) : (
                <div className="flex flex-col items-center justify-center p-8 text-[color:var(--text-muted)] h-full">
                  <div className="relative mb-4">
                    <div className="absolute -inset-2 bg-[color:var(--accent)]/5 rounded-full blur-md"></div>
                    <FaBookOpen className="text-4xl relative z-10" />
                  </div>
                  <p className="">
                    {messages.repoPage?.selectPagePrompt || 'Select a page from the navigation to view its content'}
                  </p>
                </div>
              )}
            </div>
          </div>
        ) : null}
      </main>

      <GenerationModal
        isOpen={isGenerationModalOpen}
        onClose={() => {
          setIsGenerationModalOpen(false);
          // Dual-path explicitness: a token stored through EITHER path
          // (standalone save or the generate flow) is reflected on reopen.
          setTokenStateNonce((n) => n + 1);
        }}
        isRegen={Object.keys(generatedPages).length > 0 || wikiExistsOnDisk}
        // The home page's collision-fork "Onboard another branch"
        // button navigates with `?intent=generate&focus=branch` so the
        // modal opens here with the Branch field focused — the user's
        // cursor lands directly where they need to type the new
        // branch name. Cleared by the modal after first open.
        focusOnOpen={searchParams.get('focus') === 'branch' ? 'branch' : undefined}
        excludedDirs={modelExcludedDirs}    setExcludedDirs={setModelExcludedDirs}
        excludedFiles={modelExcludedFiles}  setExcludedFiles={setModelExcludedFiles}
        includedDirs={modelIncludedDirs}    setIncludedDirs={setModelIncludedDirs}
        includedFiles={modelIncludedFiles}  setIncludedFiles={setModelIncludedFiles}
        guidanceText={guidanceText}
        // USER EDITS stamp the editor's identity (clobber guard): a late
        // same-identity load then preserves this text instead of wiping it.
        setGuidanceText={(v) => {
          guidanceEditorKeyRef.current = guidanceIdentityKey();
          setGuidanceText(v);
        }}
        guidanceFileText={guidanceFileText}
        guidanceUsed={guidanceUsed}
        guidancePath={guidancePath}
        guidanceBusy={guidanceBusy}
        onSaveGuidance={saveGuidance}
        showTokenInput={effectiveRepoInfo.type !== 'local'}
        hasStoredToken={hasStoredToken}
        onClearStoredToken={clearStoredToken}
        // Standalone save-token flow (token-expiry design): only enabled
        // once the canonical key is resolved — the modal hides the save UI
        // when repoKey is undefined (danger zone D12 gating).
        // Undefined while a branch/subfolder edit's canonical resolve is
        // in flight (scopeResolvePending): the modal hides its save-token
        // section, so a fast save can never land on the PREVIOUS scope
        // (codex final gate #2).
        repoKey={scopeResolvePending ? undefined : (effectiveRepoKey || undefined)}
        tokenState={tokenState}
        onTokenStateChange={() => setTokenStateNonce((n) => n + 1)}
        repositoryType={effectiveRepoInfo.type as 'github' | 'gitlab' | 'bitbucket'}
        branch={branchOverride}
        onBranchChange={setBranchOverride}
        // Subfolder mirrors branch: the modal field is EDITABLE for a fresh
        // onboard and read-only at regen (the modal disables it when isRegen).
        // Pass the live override + its setter exactly like branch. Empty ⇒
        // whole repo ⇒ no `subfolder` reaches any URL/body downstream.
        subfolder={subfolderOverride}
        onSubfolderChange={setSubfolderOverride}
        authRequired={authRequired}
        authCode={authCode}                 setAuthCode={setAuthCode}
        isAuthLoading={isAuthLoading}
        onGenerate={(token, filters) => {
          setIsGenerationModalOpen(false);
          // The generate flow may store the submitted token server-side at
          // clone time — refetch so the banner/sentinel reflect it.
          setTokenStateNonce((n) => n + 1);
          // Snapshot the action mode AT CLICK TIME: force_rebuild (purge) only
          // for a genuine Regenerate of an existing wiki — same signal the modal
          // renders as isRegen. A fresh onboard (no pages, not on disk) passes
          // false → never purges.
          const isRegen = Object.keys(generatedPages).length > 0 || wikiExistsOnDisk;
          confirmRefresh(token, filters, isRegen);
        }}
      />

      {/* 409 idempotency-conflict modal — opened when POST
          /api/wiki/generate returns 409 because an active job for
          this (repo_key, params) already exists. */}
      <IdempotencyConflictModal
        conflict={idempotencyConflict}
        onClose={() => setIdempotencyConflict(null)}
        onCancelAndRetry={async () => {
          // After the existing job is cancelled (handled inside the modal),
          // retry the SAME kind of run. Step S: the old retry called
          // startBackendGeneration() with no args, silently dropping
          // force_rebuild + the token — so a conflicted REGENERATION retried as
          // a non-rebuild. Derive the original mode from the attempted params
          // and replay with force_rebuild + regen mode + the ephemeral token.
          const attempted = idempotencyConflict?.attempted_params as Record<string, unknown> | undefined;
          const wasRegen = !!attempted?.force_rebuild && !!regenRequestRef.current;
          setIdempotencyConflict(null);
          // Regen: replay the EXACT snapshot (S-002). Fresh onboard: the
          // original state-rebuilt path.
          if (wasRegen) await retryRegeneration();
          else await startBackendGeneration();
        }}
      />

      {/* Download Skill modal — portaled: inside the transformed inset a
          fixed overlay is clipped to the pane and can't cover the sidebar
          (codex U14L-005). */}
      {skillModalOpen && effectiveRepoKey && typeof document !== 'undefined' && createPortal(
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-[color:var(--overlay)]"
          onClick={() => setSkillModalOpen(false)}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-label="Download Bound Skill"
            className="bg-[color:var(--surface-1)] border border-[color:var(--border-subtle)] rounded-lg shadow-xl w-full max-w-md mx-4 p-6"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between mb-4">
              <h3 className="text-base font-semibold text-[color:var(--text-default)]">Download Bound Skill</h3>
              <button
                type="button"
                aria-label="Close"
                onClick={() => setSkillModalOpen(false)}
                className="text-[color:var(--text-muted)] hover:text-[color:var(--text-default)]"
              >
                <FaTimes />
              </button>
            </div>
            <p className="text-xs text-[color:var(--text-muted)] mb-4">
              A skill bound to <span className="text-[color:var(--text-default)]">this context</span> — your
              agents always get exactly this repo, branch, and folder, with no
              runtime matching.
            </p>
            <label
              htmlFor="bound-skill-server-url"
              className="block text-[10px] font-semibold uppercase tracking-wide text-[color:var(--text-muted)] mb-1"
            >
              Prelude server URL
            </label>
            <input
              id="bound-skill-server-url"
              type="text"
              value={skillServerUrl}
              onChange={(e) => setSkillServerUrl(e.target.value)}
              className="w-full px-3 py-2 text-sm rounded-md border border-[color:var(--border-default)] bg-[color:var(--surface-2)] text-[color:var(--text-default)] font-mono mb-2 outline-none focus:border-[color:var(--focus-ring)]"
            />
            <p className="text-xs text-[color:var(--text-muted)] mb-4">
              Edit if agents connect from a different network (VPN, SSH tunnel, etc.)
            </p>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setSkillModalOpen(false)}
                className="px-4 py-2 text-sm rounded-md border border-[color:var(--border-subtle)] text-[color:var(--text-muted)] hover:text-[color:var(--text-default)] hover:bg-[color:var(--surface-2)] transition-colors"
              >
                Cancel
              </button>
              <a
                href={`/api/wiki/skill-package/${effectiveRepoKey}?server_url=${encodeURIComponent(skillServerUrl)}`}
                download="prelude-skill-bound.zip"
                onClick={() => setSkillModalOpen(false)}
                className="bg-[color:var(--accent)] text-[color:var(--on-accent)] hover:bg-[color:var(--accent-hover)] transition-colors px-4 py-2 text-sm rounded-md flex items-center gap-2"
              >
                <FaDownload />
                Download
              </a>
            </div>
          </div>
        </div>,
        document.body,
      )}


    </div>
  );
}
