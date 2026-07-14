'use client';

/**
 * AddContextForm (Step M) — the two-stage onboarding view, rendered as a
 * region embedded on the HOME page, always open (U17; like ChatGPT's
 * new-chat — the input appears in the content area, NOT a floating modal).
 *
 * Stage 1: repository identity (owner/repo, hosted/self-hosted URL, or local
 * path). A debounced default-branch probe offers "Open existing" early — a
 * CONVENIENCE only, never the safety gate (codex Step-M BLOCKING-2).
 * Stage 2: configuration (branch/subfolder/token/filters/guidance) and the
 * awaited submit sequence:
 *   sync latch -> token DOM capture BEFORE any await -> canonicalize ONCE
 *   (token + subfolder; result used in BOTH the POST body and the destination
 *   URL) -> exact-scope completed-wiki collision check -> immutable request
 *   (sanitized copy for the conflict modal; token in an ephemeral ref only)
 *   -> POST /api/wiki/generate -> on 200: record the accepted-job handoff,
 *   close, navigate to the canonical URL (contextHref — carries repo_url/
 *   local_path transport identity). NO ?onboard=1.
 *
 * The dialog never navigates on failure; every failure path releases the latch
 * and keeps the dialog open with an inline error.
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';

import { FaArrowRight, FaBookOpen } from 'react-icons/fa';
import { useLanguage } from '@/contexts/LanguageContext';
import { parseRepoInput, type ParsedRepoInput } from '@/lib/parseRepoInput';
import { contextKey } from '@/lib/contexts';
import { useAddContext } from '@/components/onboarding/AddContextProvider';
import { useContexts } from '@/components/ContextsProvider';
import { IdempotencyConflictModal } from '@/components/jobs/IdempotencyConflictModal';

type Stage = 'identity' | 'configure';

interface ExistingHit {
  branch: string;
  /** Canonical (backend-normalized) subfolder of the existing wiki — '' for
   *  whole-repo. Kept alongside branch so "Open it" navigates to the identity
   *  that actually exists, never a form-typed alias (U14L-003). */
  subfolder: string;
}

interface AddContextFormProps {
  /** Prefill for the repo input (U16: the parent owns URL state — /new and
   *  its useSearchParams coupling are gone; Home passes ?repo= through). */
  initialRepo?: string;
  /** Rendered inside Home's expandable add region: no full-pane scroll /
   *  vertical-centering shell, no hero glyph. */
  embedded?: boolean;
  /** Parent-owned dismissal (Home collapses its add region). */
  onCancel: () => void;
}

export default function AddContextForm({
  initialRepo = '', embedded = false, onCancel,
}: AddContextFormProps) {
  const { recordAcceptedJob } = useAddContext();
  const { refresh: refreshContexts } = useContexts();
  const { language } = useLanguage();
  const router = useRouter();

  const [stage, setStage] = useState<Stage>('identity');
  const [repoInput, setRepoInput] = useState(initialRepo);
  const [parsed, setParsed] = useState<ParsedRepoInput | null>(null);
  const [inputError, setInputError] = useState<string | null>(null);
  // Stage-1 convenience probe result (default identity only).
  const [defaultExisting, setDefaultExisting] = useState<ExistingHit | null>(null);
  const probeRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Stage 2 fields. The token input is UNCONTROLLED (raw ref, DOM-captured at
  // submit) so Chrome autofill without onChange still submits — the same
  // contract GenerationModal uses.
  const [branch, setBranch] = useState('');
  const [subfolder, setSubfolder] = useState('');
  const tokenRef = useRef<HTMLInputElement | null>(null);
  const [excludedDirs, setExcludedDirs] = useState('');
  const [excludedFiles, setExcludedFiles] = useState('');
  const [includedDirs, setIncludedDirs] = useState('');
  const [includedFiles, setIncludedFiles] = useState('');
  const [guidance, setGuidance] = useState('');
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [exactExisting, setExactExisting] = useState<ExistingHit | null>(null);
  const [submitting, setSubmitting] = useState(false);
  // Synchronous double-click latch (codex Step-M BLOCKING-6): React state
  // alone commits too late for rapid double clicks.
  const submitLockRef = useRef(false);
  // Immutable sanitized request + ephemeral token, for conflict retry (the
  // regeneration pattern). Never render or persist the token.
  const requestRef = useRef<Record<string, unknown> | null>(null);
  const ephemeralTokenRef = useRef<string | null>(null);
  // M-003: liveness + per-submit abort — the persistent sidebar lets the user
  // leave the home mid-submit; a late success must not navigate them back.
  const aliveRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);
  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
      abortRef.current?.abort();
    };
  }, []);
  const [conflict, setConflict] = useState<{
    existing_job_id: string;
    existing_params: Record<string, unknown>;
    attempted_params: Record<string, unknown>;
  } | null>(null);

  const apiType = parsed ? (parsed.type === 'web' ? 'github' : parsed.type) : 'github';

  const resetAll = useCallback(() => {
    setStage('identity');
    setRepoInput('');
    setParsed(null);
    setInputError(null);
    setDefaultExisting(null);
    setBranch('');
    setSubfolder('');
    setExcludedDirs(''); setExcludedFiles(''); setIncludedDirs(''); setIncludedFiles('');
    setGuidance('');
    setSubmitError(null);
    setExactExisting(null);
    setSubmitting(false);
    submitLockRef.current = false;
    requestRef.current = null;
    ephemeralTokenRef.current = null;
    // Clear the credential field explicitly — the dialog may stay mounted.
    if (tokenRef.current) tokenRef.current.value = '';
  }, []);

  // Cancel (U17): the form is the always-open home focal point, so cancel
  // RESETS it to stage 1 and lets the parent strip any ?repo= URL state.
  const cancel = useCallback(() => {
    resetAll();
    onCancel();
  }, [resetAll, onCancel]);

  // Stage-1 convenience probe: default-identity only, tokenless — mirrors the
  // home page probe. Private/unreachable repos silently skip it.
  useEffect(() => {
    if (stage !== 'identity') return;
    setDefaultExisting(null);
    const p = parseRepoInput(repoInput);
    setParsed(p);
    if (!p) return;
    if (probeRef.current) clearTimeout(probeRef.current);
    let cancelled = false;
    probeRef.current = setTimeout(async () => {
      try {
        const t = p.type === 'web' ? 'github' : p.type;
        const probe = await fetch('/api/branch/canonical', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            repo_type: t, owner: p.owner, repo: p.repo, language,
            branch: null,
            repo_url: p.localPath ? null : (p.repoUrl ?? repoInput.trim()),
            local_path: p.localPath || null,
            token: null,
          }),
        });
        if (!probe.ok || cancelled) return;
        const { branch: defBranch } = await probe.json();
        if (!defBranch || cancelled) return;
        const sp = new URLSearchParams({
          owner: p.owner, repo: p.repo, repo_type: t, language, branch: defBranch,
        });
        // Perf canary (consult step 3): the 8-90KB bootstrap replaces the
        // full multi-MB wiki_cache payload; is_complete is the server truth
        // (any wiki_structure used to count, even a partial artifact).
        const cache = await fetch(`/api/wiki/bootstrap?${sp.toString()}`);
        if (!cache.ok || cancelled) return;
        const body = await cache.json();
        if (body?.is_complete && !cancelled) setDefaultExisting({ branch: defBranch, subfolder: '' });
      } catch { /* convenience only */ }
    }, 500);
    return () => { cancelled = true; if (probeRef.current) clearTimeout(probeRef.current); };
  }, [stage, repoInput, language]);

  // Same URL shape as lib/contexts.contextHref (which requires a full
  // ProjectContext — we only have identity here): type + language + canonical
  // branch + subfolder + the repo_url/local_path TRANSPORT identity (omitting
  // those breaks local/self-hosted repos — codex Step-M BLOCKING-4).
  // U14L-003: takes the CANONICAL subfolder explicitly (backend-normalized —
  // e.g. `./services//api/` → `services/api`), never the live form value; an
  // alias in the URL would split the context identity from the stored wiki.
  const destinationFor = useCallback((canonicalBranch: string, canonicalSub: string) => {
    if (!parsed) return '/';
    return (
      `/${encodeURIComponent(parsed.owner)}/${encodeURIComponent(parsed.repo)}?type=${apiType}&language=${language}` +
      `&branch=${encodeURIComponent(canonicalBranch)}` +
      `${canonicalSub ? `&subfolder=${encodeURIComponent(canonicalSub)}` : ''}` +
      `${parsed.localPath
        ? `&local_path=${encodeURIComponent(parsed.localPath)}`
        : `&repo_url=${encodeURIComponent(parsed.repoUrl ?? repoInput.trim())}`}`
    );
  }, [parsed, apiType, language, repoInput]);

  const openExisting = useCallback((canonicalBranch: string, canonicalSub: string) => {
    router.push(destinationFor(canonicalBranch, canonicalSub));
  }, [destinationFor, router]);

  const handleContinue = useCallback(() => {
    const p = parseRepoInput(repoInput);
    if (!p) {
      setInputError('Unrecognized format. Use "owner/repo", a GitHub/GitLab/BitBucket URL, or a local folder path.');
      return;
    }
    setInputError(null);
    setParsed(p);
    setStage('configure');
  }, [repoInput]);

  // M-004/M-009: destination + handoff key derived SOLELY from the immutable
  // sanitized request (never from live form state — the user can edit fields
  // while a retry is in flight), with every path segment encoded (local repo
  // folder names may contain #, ?, spaces).
  const destFromSanitized = useCallback((sanitized: Record<string, unknown>) => {
    const owner = String(sanitized.owner);
    const repo = String(sanitized.repo);
    const sub = (sanitized.subfolder as string | undefined) || '';
    return (
      `/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}` +
      `?type=${encodeURIComponent(String(sanitized.repo_type))}` +
      `&language=${encodeURIComponent(String(sanitized.language))}` +
      `&branch=${encodeURIComponent(String(sanitized.branch ?? ''))}` +
      `${sub ? `&subfolder=${encodeURIComponent(sub)}` : ''}` +
      `${sanitized.local_path
        ? `&local_path=${encodeURIComponent(String(sanitized.local_path))}`
        : `&repo_url=${encodeURIComponent(String(sanitized.repo_url ?? ''))}`}`
    );
  }, []);

  const handoffKeyFromSanitized = useCallback((sanitized: Record<string, unknown>) =>
    contextKey({
      owner: String(sanitized.owner), repo: String(sanitized.repo),
      repo_type: String(sanitized.repo_type),
      language: String(sanitized.language),
      branch: String(sanitized.branch ?? '') || null,
      subfolder: (sanitized.subfolder as string | undefined) || null,
    }), []);

  // POST an already-built immutable request and finish (handoff + navigate on
  // 200). Shared by the first submit and the conflict cancel-and-retry, so the
  // retry replays the EXACT snapshot instead of rebuilding from state.
  // Returns 'accepted' | 'conflict' (M-006: the CALLER owns modal closure).
  // All state writes / navigation are suppressed once the view is abandoned
  // (M-003: the persistent sidebar lets the user leave mid-flight).
  const submitRequest = useCallback(async (
    sanitized: Record<string, unknown>,
    token: string | null,
    signal?: AbortSignal,
  ): Promise<'accepted' | 'conflict'> => {
    const res = await fetch('/api/wiki/generate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(token ? { ...sanitized, token } : sanitized),
      signal,
    });
    if (res.status === 409) {
      const body = await res.json().catch(() => ({}));
      const detail = body?.detail ?? {};
      if (detail?.error === 'idempotency_conflict' && detail?.existing_job_id) {
        if (aliveRef.current) {
          setConflict({
            existing_job_id: detail.existing_job_id,
            existing_params: detail.existing_params ?? {},
            attempted_params: sanitized,
          });
        }
        return 'conflict';
      }
      throw new Error('This context is busy — another job owns it. Try again once it finishes.');
    }
    if (!res.ok) throw new Error(`Failed to start generation: ${res.status}`);
    const { job_id } = await res.json();
    if (!aliveRef.current) return 'accepted'; // abandoned mid-flight: no side effects
    if (job_id) recordAcceptedJob(handoffKeyFromSanitized(sanitized), String(job_id));
    refreshContexts();
    router.push(destFromSanitized(sanitized));
    return 'accepted';
  }, [recordAcceptedJob, handoffKeyFromSanitized, destFromSanitized, refreshContexts, router]);

  const handleGenerate = useCallback(async () => {
    // 1. Synchronous latch BEFORE anything else.
    if (submitLockRef.current || !parsed) return;
    submitLockRef.current = true;
    setSubmitting(true);
    setSubmitError(null);
    setExactExisting(null);
    // M-003: one AbortController per submit — unmount aborts it, and every
    // await below re-checks liveness before touching state or navigating.
    const ac = new AbortController();
    abortRef.current = ac;
    const gone = () => ac.signal.aborted || !aliveRef.current;
    try {
      // 2. Token DOM capture BEFORE any await.
      const token = tokenRef.current?.value?.trim() || '';

      // 3. Canonicalize ONCE — with token + subfolder — for blank AND explicit
      //    branch. The result feeds BOTH the POST body and the destination URL.
      const canonRes = await fetch('/api/branch/canonical', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // NOTE: `subfolder` is a plain (non-Optional) str on the backend
        // model — sending null 422s. Omit it when empty (live-caught 422,
        // user report 2026-07-13).
        body: JSON.stringify({
          repo_type: apiType, owner: parsed.owner, repo: parsed.repo, language,
          branch: branch.trim() || null,
          ...(subfolder.trim() ? { subfolder: subfolder.trim() } : {}),
          repo_url: parsed.localPath ? null : (parsed.repoUrl ?? repoInput.trim()),
          local_path: parsed.localPath || null,
          token: token || null,
        }),
        signal: ac.signal,
      });
      if (gone()) return;
      if (!canonRes.ok) {
        const body = await canonRes.json().catch(() => ({}));
        throw new Error(
          typeof body?.detail === 'string'
            ? body.detail
            : `Could not resolve the branch (${canonRes.status}). Check the repository URL, branch name, and token.`,
        );
      }
      const { branch: canonicalBranch, repo_key: canonicalRepoKey,
              subfolder: canonSubRaw } = await canonRes.json();
      // U14L-003: use the server-NORMALIZED subfolder for every subsequent
      // identity surface (aliases like './x/' must not split the identity).
      const effSub: string = (canonSubRaw ?? subfolder.trim()) || '';
      if (gone()) return;
      if (!canonicalBranch) throw new Error('The server did not return a canonical branch.');

      // 4a. M-001: an ACTIVE generation for this exact identity wins — attach
      //     to it via the handoff instead of mis-reading its partial artifacts
      //     as a "completed context" (the backend writes pages incrementally).
      if (canonicalRepoKey) {
        try {
          const jobsRes = await fetch(
            `/api/jobs?repo_key=${encodeURIComponent(canonicalRepoKey)}&limit=5`,
            { signal: ac.signal },
          );
          if (gone()) return;
          if (jobsRes.ok) {
            const jobs: Array<{ job_id: string; status: string; job_type: string }> =
              await jobsRes.json();
            if (gone()) return;
            const active = jobs.find(
              (j) => j.job_type === 'GENERATE_WIKI' &&
                ['PENDING', 'RUNNING', 'RATE_LIMITED'].includes(j.status),
            );
            if (active) {
              const key = contextKey({
                owner: parsed.owner, repo: parsed.repo, repo_type: apiType,
                language, branch: canonicalBranch,
                subfolder: effSub || null,
              });
              recordAcceptedJob(key, active.job_id);
              refreshContexts();
              router.push(
                `/${encodeURIComponent(parsed.owner)}/${encodeURIComponent(parsed.repo)}` +
                `?type=${apiType}&language=${language}` +
                `&branch=${encodeURIComponent(canonicalBranch)}` +
                `${effSub ? `&subfolder=${encodeURIComponent(effSub)}` : ''}` +
                `${parsed.localPath
                  ? `&local_path=${encodeURIComponent(parsed.localPath)}`
                  : `&repo_url=${encodeURIComponent(parsed.repoUrl ?? repoInput.trim())}`}`,
              );
              return;
            }
          }
        } catch (e) {
          if (gone()) return;
          console.warn('Active-job pre-check failed; continuing to generate', e);
        }
      }

      // 4b. Exact-scope collision: only a genuinely COMPLETE wiki counts.
      //     Perf canary (consult step 3): bootstrap's is_complete is the
      //     manifest-vs-disk server verdict — same semantics as the old
      //     client-side "every structure page has content" check, without
      //     downloading every page body. Partial artifacts without an active
      //     job fall through to POST — the backend's idempotency handles any
      //     race.
      const sp = new URLSearchParams({
        owner: parsed.owner, repo: parsed.repo, repo_type: apiType, language,
        branch: canonicalBranch,
      });
      if (effSub) sp.set('subfolder', effSub);
      const cacheRes = await fetch(`/api/wiki/bootstrap?${sp.toString()}`, { signal: ac.signal });
      if (gone()) return;
      if (cacheRes.ok) {
        const cacheBody = await cacheRes.json().catch(() => null);
        if (gone()) return;
        if (cacheBody?.is_complete) {
          setExactExisting({ branch: canonicalBranch, subfolder: effSub });
          return; // finally releases the latch
        }
      }

      // 4c. Persist guidance at ACCEPT TIME (the generator also persists
      //     custom_guidance_save in-run, but that never happens when a run
      //     fails early — and the legacy modal saved before generating).
      //     Scoping contract: whole-repo guidance is branch-agnostic;
      //     subfolder guidance is keyed by branch + subfolder (possible here
      //     because this form resolves the canonical branch FIRST — the legacy
      //     fresh-onboard path could not and had to skip the scoped save).
      if (guidance.trim()) {
        const saveRes = await fetch('/api/wiki/guidance', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            owner: parsed.owner, repo: parsed.repo, repo_type: apiType,
            text: guidance,
            ...(effSub
              ? { branch: canonicalBranch, subfolder: effSub }
              : {}),
          }),
          signal: ac.signal,
        });
        if (gone()) return;
        if (!saveRes.ok) {
          const b = await saveRes.json().catch(() => ({}));
          throw new Error(typeof b?.detail === 'string' ? b.detail : `Could not save guidance (${saveRes.status}).`);
        }
      }

      // 5. Immutable request; sanitized copy for the conflict modal.
      const requestBody: Record<string, unknown> = {
        owner: parsed.owner,
        repo: parsed.repo,
        repo_type: apiType,
        provider: 'claude-code-subscription',
        model: 'sonnet',
        language,
        branch: canonicalBranch,
      };
      if (parsed.localPath) requestBody.local_path = parsed.localPath;
      else requestBody.repo_url = parsed.repoUrl ?? repoInput.trim();
      if (effSub) requestBody.subfolder = effSub;
      if (excludedDirs) requestBody.excluded_dirs = excludedDirs;
      if (excludedFiles) requestBody.excluded_files = excludedFiles;
      if (includedDirs) requestBody.included_dirs = includedDirs;
      if (includedFiles) requestBody.included_files = includedFiles;
      if (guidance.trim()) {
        // U14L-002: the accept-time POST above is the SOLE persistence path
        // (whole-repo saves are branch-agnostic; the generator's
        // custom_guidance_save would write a SECOND, branch-keyed identity
        // file and the two scopes then fight). The body carries the text as
        // the run override only.
        requestBody.custom_guidance = guidance;
      }
      // The immutable request is stored SANITIZED (no token); the token rides
      // its own ephemeral ref — never in the conflict diff or React state.
      const sanitized = { ...requestBody };
      requestRef.current = sanitized;
      ephemeralTokenRef.current = token || null;

      // 6-7. POST + handoff + navigate.
      await submitRequest(sanitized, token || null, ac.signal);
    } catch (e) {
      if (gone()) return; // aborted/abandoned: no error UI on a dead view
      setSubmitError(e instanceof Error ? e.message : 'Failed to start generation.');
    } finally {
      submitLockRef.current = false;
      if (aliveRef.current) setSubmitting(false);
    }
  }, [parsed, apiType, language, branch, subfolder, repoInput, excludedDirs,
      excludedFiles, includedDirs, includedFiles, guidance, submitRequest,
      recordAcceptedJob, refreshContexts, router, destinationFor]);

  const inputCls =
    'block w-full rounded-md border border-[color:var(--border-default)] bg-[color:var(--surface-2)] px-3 py-2 text-sm text-[color:var(--text-default)] outline-none focus:border-[color:var(--focus-ring)]';
  const labelCls =
    'block text-[10px] font-semibold uppercase tracking-wide text-[color:var(--text-muted)] mb-1';

  return (
    /* U16 embedded mode: a borderless region inside Home's add slot — no
       full-pane scroll shell, no vertical centering. Standalone mode keeps
       the ChatGPT-like centered column (kept for completeness; Home is the
       only mount since /new was deleted). */
    <div className={embedded ? '' : 'min-h-0 flex-1 overflow-y-auto'}>
    <div
      data-testid="add-context-view"
      className={
        embedded
          ? 'mx-auto flex w-full max-w-[640px] flex-col px-2 py-4'
          : 'mx-auto flex min-h-full w-full max-w-[640px] flex-col justify-center px-6 pb-[6svh]'
      }
    >
      {stage === 'identity' ? (
        /* Lively new-chat-style stage (user, 2026-07-13): friendly centered
           greeting, a big pill composer with an embedded go-arrow, and
           clickable example chips — the ChatGPT/Claude/Gemini idiom. */
        <div className="flex flex-col items-center text-center">
          {/* U17 "可爱一点": the glyph + friendly greeting stay in both
              modes — the form is the home's face, not a utility widget. */}
          <span className="mb-4 flex size-12 items-center justify-center rounded-2xl bg-[color:var(--accent)] shadow-[var(--shadow-raised)]">
            <FaBookOpen className="size-6 text-[color:var(--on-accent)]" />
          </span>
          <h1 className={embedded
            ? 'text-[24px] font-semibold text-[color:var(--text-strong)]'
            : 'text-[28px] font-semibold text-[color:var(--text-strong)]'}>
            What shall we document?
          </h1>
          <p className="mt-1.5 mb-7 text-[15px] text-[color:var(--text-muted)]">
            Point Prelude at a repository — it becomes documentation your AI can trust.
          </p>
          <div className="relative w-full">
            <input
              id="add-context-repo"
              data-testid="add-context-repo-input"
              type="text"
              autoFocus
              autoComplete="off"
              autoCorrect="off"
              autoCapitalize="off"
              spellCheck={false}
              placeholder="owner/repo, repository URL, or /path/to/folder"
              value={repoInput}
              onChange={(e) => setRepoInput(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') handleContinue(); }}
              className="h-14 w-full rounded-2xl border border-[color:var(--border-default)] bg-[color:var(--surface-1)] pl-5 pr-14 font-mono text-[15px] text-[color:var(--text-default)] shadow-[var(--shadow-raised)] outline-none transition-shadow focus:border-[color:var(--focus-ring)] focus:shadow-[0_0_0_3px_var(--accent-soft)]"
            />
            <button
              type="button"
              data-testid="add-context-continue"
              aria-label="Continue"
              disabled={!repoInput.trim()}
              onClick={handleContinue}
              className="absolute right-2.5 top-1/2 flex size-9 -translate-y-1/2 items-center justify-center rounded-xl bg-[color:var(--accent)] text-[color:var(--on-accent)] transition-all hover:bg-[color:var(--accent-hover)] disabled:opacity-35"
            >
              <FaArrowRight className="size-3.5" />
            </button>
          </div>
          <div className="mt-2 h-5 self-start pl-1">
            {inputError ? (
              <p data-testid="add-context-error" className="text-xs text-[color:var(--danger-fg)]">{inputError}</p>
            ) : parsed ? (
              <p className="font-mono text-[11px] text-[color:var(--text-muted)]">
                {parsed.localPath
                  ? `local · ${parsed.localPath}`
                  : `${apiType} · ${parsed.owner}/${parsed.repo}`}
              </p>
            ) : null}
          </div>
          {defaultExisting && (
            <div className="mt-5 w-full rounded-xl bg-[color:var(--info-soft)] px-4 py-2.5 text-left text-xs text-[color:var(--info-fg)]">
              A context for the default branch <span className="font-mono">{defaultExisting.branch}</span> already exists.{' '}
              <button
                type="button"
                data-testid="add-context-open-existing"
                onClick={() => openExisting(defaultExisting.branch, defaultExisting.subfolder)}
                className="font-medium underline"
              >
                Open it
              </button>
              {' '}— or continue to onboard another branch or subfolder.
            </div>
          )}
          {/* M-008→U17: stage 1 IS the home's resting state — nothing to
              cancel when embedded; the standalone mode keeps its way out. */}
          {!embedded && (
            <button
              type="button"
              data-testid="add-context-cancel"
              disabled={submitting}
              onClick={cancel}
              className="mt-4 text-xs text-[color:var(--text-muted)] underline-offset-2 hover:text-[color:var(--text-default)] hover:underline disabled:opacity-50"
            >
              Cancel
            </button>
          )}
        </div>
      ) : (
        <>
      <div className="mb-6">
        <h1 className="text-[24px] font-semibold text-[color:var(--text-strong)]">
          Configure context
        </h1>
        <p className="mt-1 text-sm text-[color:var(--text-muted)]">
          Optional settings — everything here can be changed later from the context panel.
        </p>
      </div>
      <div>

        {(
          /* M-004: a native fieldset disables EVERY input while a submit is in
             flight — the immutable snapshot must stay the only truth (editing
             subfolder mid-retry must not change where we navigate). */
          <fieldset disabled={submitting} className="m-0 min-w-0 border-0 p-0">
          <div className="space-y-3">
            <div className="rounded-md border-l-2 border-[color:var(--accent-rail)] bg-[color:var(--surface-active)] px-2.5 py-1.5 font-mono text-[11px] text-[color:var(--text-muted)]">
              {parsed?.localPath ? `local · ${parsed.localPath}` : `${apiType} · ${parsed?.owner}/${parsed?.repo}`}
            </div>
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label htmlFor="add-context-branch" className={labelCls}>Branch (blank = default)</label>
                <input
                  id="add-context-branch" data-testid="add-context-branch" type="text"
                  autoComplete="off" spellCheck={false}
                  value={branch} onChange={(e) => setBranch(e.target.value)}
                  className={inputCls + ' font-mono'}
                />
              </div>
              <div>
                <label htmlFor="add-context-subfolder" className={labelCls}>Subfolder (optional)</label>
                <input
                  id="add-context-subfolder" data-testid="add-context-subfolder" type="text"
                  autoComplete="off" spellCheck={false}
                  value={subfolder} onChange={(e) => setSubfolder(e.target.value)}
                  className={inputCls + ' font-mono'}
                />
              </div>
            </div>
            {!parsed?.localPath && (
              <div>
                <label htmlFor="add-context-token" className={labelCls}>Access token (private repos)</label>
                {/* Uncontrolled on purpose: DOM-captured at submit so Chrome
                    autofill without onChange still counts. */}
                <input
                  id="add-context-token" data-testid="add-context-token" type="password"
                  ref={tokenRef}
                  autoComplete="off"
                  name="prelude-add-context-token"
                  className={inputCls + ' font-mono'}
                />
              </div>
            )}
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className={labelCls}>Excluded dirs</label>
                <textarea rows={2} value={excludedDirs} onChange={(e) => setExcludedDirs(e.target.value)}
                       className={inputCls + ' font-mono resize-y'} data-testid="add-context-excluded-dirs"
                       placeholder="One name per line" />
              </div>
              <div>
                <label className={labelCls}>Excluded files</label>
                <textarea rows={2} value={excludedFiles} onChange={(e) => setExcludedFiles(e.target.value)}
                       className={inputCls + ' font-mono resize-y'} data-testid="add-context-excluded-files"
                       placeholder="One name per line" />
              </div>
              <div>
                <label className={labelCls}>Included dirs</label>
                <textarea rows={2} value={includedDirs} onChange={(e) => setIncludedDirs(e.target.value)}
                       className={inputCls + ' font-mono resize-y'} data-testid="add-context-included-dirs"
                       placeholder="One name per line" />
              </div>
              <div>
                <label className={labelCls}>Included files</label>
                <textarea rows={2} value={includedFiles} onChange={(e) => setIncludedFiles(e.target.value)}
                       className={inputCls + ' font-mono resize-y'} data-testid="add-context-included-files"
                       placeholder="One name per line" />
              </div>
            </div>
            <div>
              <label htmlFor="add-context-guidance" className={labelCls}>Guidance (optional)</label>
              <textarea
                id="add-context-guidance" data-testid="add-context-guidance"
                rows={3}
                value={guidance} onChange={(e) => setGuidance(e.target.value)}
                className={inputCls + ' font-mono resize-y'}
                placeholder="Steer the docs: what matters in this codebase, what to emphasize…"
              />
            </div>
            {exactExisting && (
              <div
                data-testid="add-context-exact-existing"
                className="rounded-md bg-[color:var(--warning-soft)] px-3 py-2 text-xs text-[color:var(--warning-fg)]"
              >
                A context for <span className="font-mono">{exactExisting.branch}
                {exactExisting.subfolder ? ` · ${exactExisting.subfolder}` : ''}</span> already exists.{' '}
                <button
                  type="button"
                  data-testid="add-context-open-exact"
                  onClick={() => openExisting(exactExisting.branch, exactExisting.subfolder)}
                  className="font-medium underline"
                >
                  Open it
                </button>
                {' '}(regenerate from its Configure Context panel), or change the branch/subfolder.
              </div>
            )}
            {submitError && (
              <div data-testid="add-context-error" className="rounded-md bg-[color:var(--danger-soft)] px-3 py-2 text-xs text-[color:var(--danger-fg)]">
                {submitError}
              </div>
            )}
            <div className="flex justify-between gap-2 pt-1">
              <div className="flex gap-2">
                <button
                  type="button"
                  data-testid="add-context-back"
                  disabled={submitting}
                  onClick={() => { setStage('identity'); setSubmitError(null); setExactExisting(null); }}
                  className="px-4 py-2 text-sm rounded-md border border-[color:var(--border-subtle)] text-[color:var(--text-muted)] hover:text-[color:var(--text-default)] hover:bg-[color:var(--surface-2)] transition-colors disabled:opacity-50"
                >
                  Back
                </button>
                {/* M-008: a way out from stage 2 as well. */}
                <button
                  type="button"
                  data-testid="add-context-cancel-2"
                  disabled={submitting}
                  onClick={cancel}
                  className="px-4 py-2 text-sm rounded-md text-[color:var(--text-muted)] hover:text-[color:var(--text-default)] transition-colors disabled:opacity-50"
                >
                  Cancel
                </button>
              </div>
              <button
                type="button"
                data-testid="add-context-generate"
                disabled={submitting}
                onClick={handleGenerate}
                className="px-4 py-2 text-sm rounded-md bg-[color:var(--accent)] text-[color:var(--on-accent)] hover:bg-[color:var(--accent-hover)] transition-colors disabled:opacity-50"
              >
                {submitting ? 'Starting…' : 'Generate context'}
              </button>
            </div>
          </div>
          </fieldset>
        )}
      </div>
        </>
      )}

      {/* 409 conflict — reuses the standard modal; retry replays the immutable
          request + ephemeral token. */}
      <IdempotencyConflictModal
        conflict={conflict}
        onClose={() => setConflict(null)}
        onCancelAndRetry={async () => {
          // M-006: the PARENT owns modal closure. Clear the current conflict,
          // replay the EXACT snapshot; if the retry hits ANOTHER conflict,
          // submitRequest sets fresh conflict state which must stay visible.
          setConflict(null);
          const sanitized = requestRef.current;
          if (!sanitized || submitLockRef.current) return;
          submitLockRef.current = true;
          setSubmitting(true);
          setSubmitError(null);
          try {
            await submitRequest(sanitized, ephemeralTokenRef.current, abortRef.current?.signal);
          } catch (e) {
            if (aliveRef.current) setSubmitError(e instanceof Error ? e.message : 'Failed to start generation.');
          } finally {
            submitLockRef.current = false;
            if (aliveRef.current) setSubmitting(false);
          }
        }}
      />
    </div>
    </div>
  );
}
