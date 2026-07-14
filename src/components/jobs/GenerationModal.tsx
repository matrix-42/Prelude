'use client';

import React, { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { FaSave, FaTimes, FaUndo } from 'react-icons/fa';
import Markdown from '@/components/Markdown';
import TokenInput from '@/components/TokenInput';

// ─── Guidance helpers (same logic as GuidanceModal) ──────────────────────────

type Tab = 'edit' | 'preview' | 'compare';
type StatusTone = 'ok' | 'warn' | 'muted';
interface Status { label: string; tone: StatusTone }

function computeStatus(text: string, fileText: string, used: string | null): Status {
  if (text !== fileText) return { label: 'Unsaved changes', tone: 'warn' };
  if (!text.trim())      return { label: 'Empty', tone: 'muted' };
  if ((used ?? '') === text) return { label: 'In effect', tone: 'ok' };
  return { label: 'Saved — not yet applied', tone: 'warn' };
}

const toneClass: Record<StatusTone, string> = {
  ok:   'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30',
  warn: 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30',
  muted:'bg-[var(--background)] text-[var(--muted)] border-[var(--border-color)]',
};

type DiffMark = 'same' | 'add' | 'del';
interface DiffLine { text: string; mark: DiffMark }

function diffLines(a: string, b: string): { left: DiffLine[]; right: DiffLine[] } {
  const aL = a.split('\n'), bL = b.split('\n');
  const n = aL.length, m = bL.length;
  const dp: number[][] = Array.from({ length: n + 1 }, () => new Array(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i--)
    for (let j = m - 1; j >= 0; j--)
      dp[i][j] = aL[i] === bL[j] ? dp[i+1][j+1]+1 : Math.max(dp[i+1][j], dp[i][j+1]);
  const left: DiffLine[] = [], right: DiffLine[] = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (aL[i] === bL[j]) {
      left.push({ text: aL[i], mark: 'same' }); right.push({ text: bL[j], mark: 'same' }); i++; j++;
    } else if (dp[i+1][j] >= dp[i][j+1]) {
      left.push({ text: aL[i], mark: 'del' }); right.push({ text: '', mark: 'same' }); i++;
    } else {
      left.push({ text: '', mark: 'same' }); right.push({ text: bL[j], mark: 'add' }); j++;
    }
  }
  while (i < n) { left.push({ text: aL[i++], mark: 'del' }); right.push({ text: '', mark: 'same' }); }
  while (j < m) { left.push({ text: '', mark: 'same' }); right.push({ text: bL[j++], mark: 'add' }); }
  return { left, right };
}

const markBg: Record<DiffMark, string> = {
  same: '',
  add:  'bg-emerald-500/15',
  del:  'bg-rose-500/15',
};

// ─── Props ────────────────────────────────────────────────────────────────────

/** Shape of GET /api/secrets/token — presence + probed expiry state.
 *  The raw token value is never part of any response. */
export interface StoredTokenState {
  stored: boolean;
  expires_at: string | null;
  verified_at: string | null;
  probe_error: string | null;
  days_left: number | null;
  /** Consecutive AUTH pull failures recorded on the stored credential —
   *  drives `auth_failing` (dead token on a provider whose expiry can't
   *  be probed). */
  auth_fail_count?: number;
  state: 'ok' | 'expiring' | 'expired' | 'auth_failing' | 'unknown';
  /** Other wikis of the SAME repo (branch/subfolder scopes) holding their
   *  own token copy — disclosed before an apply-to-siblings save. */
  siblings: string[];
}

interface GenerationModalProps {
  isOpen: boolean;
  onClose: () => void;
  /** true = wiki already exists → "Regenerate" label + "Save to file" button */
  isRegen: boolean;
  // File filters (local copy flushed to parent on confirm)
  excludedDirs: string;    setExcludedDirs: (v: string) => void;
  excludedFiles: string;   setExcludedFiles: (v: string) => void;
  includedDirs: string;    setIncludedDirs: (v: string) => void;
  includedFiles: string;   setIncludedFiles: (v: string) => void;
  // Guidance (controlled by parent, same as GuidanceModal)
  guidanceText: string;    setGuidanceText: (v: string) => void;
  guidanceFileText: string;
  guidanceUsed: string | null;
  guidancePath: string;
  guidanceBusy: boolean;
  onSaveGuidance: () => Promise<void>;
  // Token / auth / branch (non-local repos)
  showTokenInput: boolean;
  /** Phase 2: a token is already stored encrypted server-side for this
   *  repo. Shown to the user as a masked sentinel; leaving the field
   *  blank reuses the stored token. */
  hasStoredToken?: boolean;
  onClearStoredToken?: () => void;
  /** Canonical 5-part repo_key — enables the standalone "Save token"
   *  flow (PUT /api/secrets/token without generating). When absent the
   *  token section renders exactly as before (save UI hidden), which is
   *  also the home onboarding modal's shape (danger zone D5). */
  repoKey?: string;
  /** Latest GET /api/secrets/token state for this repo (expiry display
   *  + sibling disclosure). */
  tokenState?: StoredTokenState | null;
  /** Fired after a successful standalone token save so the parent can
   *  refetch the stored-token state. */
  onTokenStateChange?: () => void;
  repositoryType?: 'github' | 'gitlab' | 'bitbucket';
  branch?: string;
  onBranchChange?: (v: string) => void;
  /** Subfolder scope of this wiki (subfolder-scoped wikis). Mirrors `branch`:
   *  EDITABLE for a fresh onboard, read-only at regen (disabled when isRegen,
   *  since subfolder is fixed identity once generated). Empty ⇒ whole repo
   *  (still rendered, like Branch). The parent passes the live override. */
  subfolder?: string;
  onSubfolderChange?: (v: string) => void;
  authRequired: boolean;
  authCode: string;        setAuthCode: (v: string) => void;
  isAuthLoading: boolean;
  /** Auto-focus one of the modal's inputs when it opens. Set to
   *  'branch' by the home page's "Onboard another branch" collision
   *  fork so the user's cursor lands directly in the branch field. */
  focusOnOpen?: 'branch';
  // Primary action — filter values passed explicitly to avoid React stale-state race
  onGenerate: (token?: string, filters?: {
    excludedDirs: string; excludedFiles: string;
    includedDirs: string; includedFiles: string;
  }) => void;
}

// ─── Component ────────────────────────────────────────────────────────────────

export function GenerationModal({
  isOpen, onClose, isRegen,
  excludedDirs, setExcludedDirs,
  excludedFiles, setExcludedFiles,
  includedDirs, setIncludedDirs,
  includedFiles, setIncludedFiles,
  guidanceText, setGuidanceText,
  guidanceFileText, guidanceUsed, guidancePath,
  guidanceBusy, onSaveGuidance,
  showTokenInput, hasStoredToken = false, onClearStoredToken,
  repoKey, tokenState, onTokenStateChange,
  repositoryType = 'github',
  branch = '', onBranchChange,
  subfolder = '', onSubfolderChange,
  authRequired, authCode, setAuthCode, isAuthLoading,
  focusOnOpen,
  onGenerate,
}: GenerationModalProps) {
  // Ref → branch input. When focusOnOpen='branch', we focus this
  // element on the first frame after isOpen flips true.
  const branchInputRef = useRef<HTMLInputElement | null>(null);
  useEffect(() => {
    if (!isOpen) return;
    if (focusOnOpen !== 'branch') return;
    // Defer to the next tick so the input is mounted in the DOM.
    const id = window.setTimeout(() => {
      branchInputRef.current?.focus();
      branchInputRef.current?.select();
    }, 50);
    return () => window.clearTimeout(id);
  }, [isOpen, focusOnOpen]);
  const [tab, setTab] = useState<Tab>('edit');
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  // Local copies of file filters — flushed to parent on confirm only
  const [localExcludedDirs, setLocalExcludedDirs] = useState(excludedDirs);
  const [localExcludedFiles, setLocalExcludedFiles] = useState(excludedFiles);
  const [localIncludedDirs, setLocalIncludedDirs] = useState(includedDirs);
  const [localIncludedFiles, setLocalIncludedFiles] = useState(includedFiles);
  const [localToken, setLocalToken] = useState('');
  // Raw <input> ref: read the DOM value at submit to capture a Chrome
  // password-manager autofill that never fired onChange (localToken stays '').
  const tokenInputRef = useRef<HTMLInputElement>(null);
  const [localPlatform, setLocalPlatform] = useState<'github'|'gitlab'|'bitbucket'>(repositoryType);
  const [showTokenSection, setShowTokenSection] = useState(showTokenInput);
  // Standalone token save (token-expiry design): update the stored token
  // without generating. Only active when the parent passes `repoKey`.
  const [tokenSaveBusy, setTokenSaveBusy] = useState(false);
  const [tokenSaveMsg, setTokenSaveMsg] = useState<{ text: string; tone: 'ok' | 'err' } | null>(null);
  const [applyToSiblings, setApplyToSiblings] = useState(true);

  // Sync local state when modal opens
  useEffect(() => {
    if (!isOpen) return;
    setLocalExcludedDirs(excludedDirs);
    setLocalExcludedFiles(excludedFiles);
    setLocalIncludedDirs(includedDirs);
    setLocalIncludedFiles(includedFiles);
    setLocalPlatform(repositoryType);
    setLocalToken('');
    setShowTokenSection(showTokenInput);
    setTab('edit');
    setSubmitting(false);
    setSubmitError(null);
    setTokenSaveBusy(false);
    setTokenSaveMsg(null);
    setApplyToSiblings(true);
  }, [isOpen, excludedDirs, excludedFiles, includedDirs, includedFiles, repositoryType, showTokenInput]);

  const busy = guidanceBusy || submitting;

  const status = useMemo(
    () => computeStatus(guidanceText, guidanceFileText, guidanceUsed),
    [guidanceText, guidanceFileText, guidanceUsed],
  );
  const dirty = guidanceText !== guidanceFileText;

  const diff = useMemo(
    () => tab === 'compare' ? diffLines(guidanceUsed ?? '', guidanceText) : null,
    [tab, guidanceUsed, guidanceText],
  );

  useEffect(() => {
    if (!isOpen) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busy) onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [isOpen, busy, onClose]);

  if (!isOpen) return null;

  const handleRevert = () => {
    if (!dirty) return;
    if (confirm('Discard unsaved changes and revert to the file on disk?')) {
      setGuidanceText(guidanceFileText);
    }
  };

  const handleSave = async () => {
    try {
      await onSaveGuidance();
    } catch (e) {
      alert(`Save failed: ${e instanceof Error ? e.message : String(e)}`);
    }
  };

  const handleSaveToken = async () => {
    if (!repoKey) return;
    // Same read order as handleGenerate: the uncontrolled input's DOM value
    // is authoritative (captures password-manager autofill that never fired
    // onChange); `localToken` is the fallback.
    const raw = (tokenInputRef.current?.value ?? localToken).trim();
    if (!raw) {
      setTokenSaveMsg({ text: 'Enter a token to save.', tone: 'err' });
      return;
    }
    setTokenSaveBusy(true);
    setTokenSaveMsg(null);
    try {
      // Undisclosed multi-wiki writes are forbidden (dual-review finding):
      // when the sibling list is unknown (GET failed / not landed yet),
      // save ONLY this wiki — the checkbox the user could have unticked
      // was never shown.
      const applySiblings = tokenState ? applyToSiblings : false;
      const r = await fetch('/api/secrets/token', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          repo_key: repoKey,
          token: raw,
          apply_to_siblings: applySiblings,
        }),
      });
      const j = await r.json().catch(() => null);
      if (!r.ok) {
        throw new Error(j?.detail ? String(j.detail) : `HTTP ${r.status}`);
      }
      // Clear the field so the masked "stored" sentinel takes over.
      if (tokenInputRef.current) tokenInputRef.current.value = '';
      setLocalToken('');
      const rs = j?.recovery_status as string | undefined;
      const text =
        rs === 'created' || rs === 'woken'
          ? 'Token saved — an update job was queued to retry with it.'
          : rs === 'waiting_active'
            ? 'Token saved — an active update job will pick it up.'
            : 'Token saved.';
      setTokenSaveMsg({ text, tone: 'ok' });
      onTokenStateChange?.();
    } catch (e) {
      setTokenSaveMsg({
        text: `Save failed: ${e instanceof Error ? e.message : String(e)}`,
        tone: 'err',
      });
    } finally {
      setTokenSaveBusy(false);
    }
  };

  const handleGenerate = async () => {
    setSubmitting(true);
    setSubmitError(null);
    try {
      // Save guidance to disk whenever the user has entered something,
      // so it persists and shows up pre-filled on the next open. Guard on
      // non-empty: a dirty-but-EMPTY draft must never erase a stored guidance
      // file (documented invariant "empty guidance never erases a stored
      // file"; codex Step-S review BLOCKER — the old `if (dirty)` saved
      // dirty-empty text and wiped the file before the request's guard ran).
      if (dirty && guidanceText.trim()) {
        await onSaveGuidance();
      }
      // Flush file filters to parent state (for UI display after close)
      setExcludedDirs(localExcludedDirs);
      setExcludedFiles(localExcludedFiles);
      setIncludedDirs(localIncludedDirs);
      setIncludedFiles(localIncludedFiles);
      // Effective token: prefer the controlled state, but fall back to the raw
      // input's DOM value so a Chrome-autofilled token (which may never fire
      // onChange, leaving localToken empty) is still submitted. `.trim()` so a
      // stray autofill of whitespace doesn't count as a token.
      const domToken = tokenInputRef.current?.value?.trim() || '';
      const effectiveToken = localToken.trim() || domToken;
      // Pass filter values explicitly — parent cannot read updated state synchronously
      onGenerate(effectiveToken || undefined, {
        excludedDirs: localExcludedDirs,
        excludedFiles: localExcludedFiles,
        includedDirs: localIncludedDirs,
        includedFiles: localIncludedFiles,
      });
    } catch (e) {
      setSubmitError(e instanceof Error ? e.message : 'Failed to save guidance');
      setSubmitting(false);
    }
  };

  const tabBtn = (id: Tab, label: string) => (
    <button
      type="button"
      onClick={() => setTab(id)}
      className={`px-3 py-1.5 text-xs rounded-md border transition-colors ${
        tab === id
          ? 'bg-[var(--accent-primary)]/15 text-[var(--accent-primary)] border-[var(--accent-primary)]/30'
          : 'bg-[var(--background)] text-[var(--foreground)] border-[var(--border-color)] hover:bg-[var(--background)]/80'
      }`}
    >
      {label}
    </button>
  );

  const filterField = (
    id: string,
    label: string,
    value: string,
    onChange: (v: string) => void,
    placeholder: string,
  ) => (
    <div>
      <label htmlFor={id} className="block text-xs font-medium text-[var(--foreground)] mb-1">
        {label}
      </label>
      <textarea
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        rows={2}
        placeholder={placeholder}
        className="input-japanese block w-full px-3 py-2 text-xs rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)] resize-y"
      />
    </div>
  );

  const primaryLabel = submitting
    ? (isRegen ? 'Regenerating…' : 'Generating…')
    : (isRegen ? 'Regenerate' : 'Generate');

  // ── Standalone token save UI (inside the TokenInput box) ──────────────────
  // Rendered ONLY when the parent passes `repoKey` (repo page). The home
  // onboarding modal passes nothing → TokenInput renders as before (D5).
  const expiryLine = (() => {
    if (!tokenState?.stored) return null;
    const { state, expires_at: exp, days_left: days, verified_at, probe_error } = tokenState;
    if (state === 'auth_failing') {
      return (
        <p className="text-xs text-rose-600 dark:text-rose-400" data-testid="token-expiry-line">
          Updates are failing with authentication errors — the stored token is likely expired or revoked.
        </p>
      );
    }
    if (state === 'expired') {
      return (
        <p className="text-xs text-rose-600 dark:text-rose-400" data-testid="token-expiry-line">
          Token expired {exp} — updates will fail until it is replaced.
        </p>
      );
    }
    if (state === 'expiring') {
      return (
        <p className="text-xs text-amber-700 dark:text-amber-300" data-testid="token-expiry-line">
          Token expires {exp}{days !== null ? ` (${days} day${days === 1 ? '' : 's'} left)` : ''} — save a replacement soon.
        </p>
      );
    }
    if (state === 'ok') {
      return (
        <p className="text-xs text-[var(--muted)]" data-testid="token-expiry-line">
          Token expires {exp}{days !== null ? ` (${days} days left)` : ''}
          {verified_at ? ` · verified ${String(verified_at).slice(0, 10)}` : ''}.
        </p>
      );
    }
    return (
      <p className="text-xs text-[var(--muted)]" data-testid="token-expiry-line">
        Token expiry unknown{probe_error ? ` (last check: ${probe_error})` : ' — no expiry information from the provider'}.
      </p>
    );
  })();

  const tokenExtraSection = repoKey ? (
    <div className="mt-3 pt-3 border-t border-[var(--border-color)] space-y-2" data-testid="token-save-section">
      {expiryLine}
      {(tokenState?.siblings?.length ?? 0) > 0 && (
        <label
          className="flex items-center gap-2 text-xs text-[var(--foreground)] cursor-pointer"
          title={tokenState!.siblings.join('\n')}
        >
          <input
            type="checkbox"
            checked={applyToSiblings}
            onChange={(e) => setApplyToSiblings(e.target.checked)}
            className="accent-[var(--accent-primary)]"
          />
          Also update the {tokenState!.siblings.length} other wiki{tokenState!.siblings.length === 1 ? '' : 's'} of this repo storing this token
        </label>
      )}
      <div className="flex items-center gap-3">
        <button
          type="button"
          data-testid="token-save-button"
          onClick={handleSaveToken}
          disabled={busy || tokenSaveBusy}
          className="flex items-center gap-1.5 text-xs px-2.5 py-1 bg-[var(--background)] text-[var(--foreground)] rounded border border-[var(--border-color)] hover:bg-[var(--background)]/80 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
        >
          <FaSave className="text-[10px]" /> {tokenSaveBusy ? 'Saving…' : 'Save token'}
        </button>
        {tokenSaveMsg && (
          <span
            data-testid="token-save-result"
            className={`text-xs ${tokenSaveMsg.tone === 'ok'
              ? 'text-emerald-700 dark:text-emerald-300'
              : 'text-rose-600 dark:text-rose-400'}`}
          >
            {tokenSaveMsg.text}
          </span>
        )}
      </div>
      <p className="text-xs text-[var(--muted)]">
        Saves the token without generating. The next update of this context uses it.
      </p>
    </div>
  ) : undefined;

  if (typeof document === 'undefined') return null;
  return createPortal(
    <div
      data-testid="generation-modal"
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 backdrop-blur-sm"
      onClick={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}
    >
      <div className="bg-[var(--card-bg)] border border-[var(--border-color)] rounded-lg shadow-xl w-full max-w-2xl max-h-[92vh] flex flex-col">

        {/* Header */}
        <div className="flex items-center justify-between px-5 py-3 border-b border-[var(--border-color)] shrink-0">
          <div>
            <h3 className="text-base font-bold text-[var(--foreground)] font-serif">
              {isRegen ? 'Context Configuration' : 'Generate Context'}
            </h3>
            <p className="text-xs text-[var(--muted)] mt-0.5">
              Configure settings before {isRegen ? 'regenerating' : 'generating'} the wiki.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={busy}
            className="text-[var(--muted)] hover:text-[var(--foreground)] disabled:opacity-40 p-1"
            title="Close"
          >
            <FaTimes />
          </button>
        </div>

        {/* Scrollable body */}
        <div className="flex-1 min-h-0 overflow-y-auto">

          {/* ── File Filters ── */}
          <div className="px-5 py-4 border-b border-[var(--border-color)]">
            <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--muted)] mb-3">
              File Filters
            </h4>
            <div className="space-y-3">
              {filterField('gen-excl-dirs', 'Excluded directories', localExcludedDirs, setLocalExcludedDirs, 'One folder NAME per line (not a path), e.g. node_modules, tests')}
              {filterField('gen-excl-files', 'Excluded files', localExcludedFiles, setLocalExcludedFiles, 'One filename or glob per line, e.g. *.test.py, *_secret.py')}
              {filterField('gen-incl-dirs', 'Included directories', localIncludedDirs, setLocalIncludedDirs, 'Folder NAMES, one per line; leave empty to include all')}
              {filterField('gen-incl-files', 'Included files', localIncludedFiles, setLocalIncludedFiles, 'Filenames or globs, one per line; leave empty to include all')}
            </div>
          </div>

          {/* ── User Guidance ── */}
          <div className="px-5 py-4 border-b border-[var(--border-color)]">
            <div className="flex items-center justify-between mb-3">
              <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--muted)]">
                User Guidance
              </h4>
              {isRegen && (
                <button
                  type="button"
                  data-testid="guidance-save-button"
                  onClick={handleSave}
                  disabled={!dirty || busy}
                  className="flex items-center gap-1.5 text-xs px-2.5 py-1 bg-[var(--background)] text-[var(--foreground)] rounded border border-[var(--border-color)] hover:bg-[var(--background)]/80 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
                >
                  <FaSave className="text-[10px]" /> Save to file
                </button>
              )}
            </div>

            {/* Status + path + tabs row */}
            <div className="flex flex-wrap items-center gap-2 mb-3 text-xs">
              <span className={`px-2 py-0.5 rounded-full border ${toneClass[status.tone]}`}>
                {status.label}
              </span>
              {guidancePath && (
                <span className="text-[var(--muted)] font-mono truncate max-w-[200px]" title={guidancePath}>
                  {guidancePath}
                </span>
              )}
              <div className="ml-auto flex items-center gap-1.5">
                {tabBtn('edit', 'Edit')}
                {tabBtn('preview', 'Preview')}
                {tabBtn('compare', 'Compare')}
              </div>
            </div>

            {/* Tab content */}
            {tab === 'edit' && (
              <div className="space-y-1.5">
                <textarea
                  value={guidanceText}
                  onChange={(e) => setGuidanceText(e.target.value)}
                  spellCheck={false}
                  disabled={busy}
                  placeholder="Describe this repo for the LLM: architecture, domain terms, what to emphasize, what to ignore. Markdown supported."
                  className="w-full min-h-[180px] p-3 font-mono text-xs leading-relaxed border border-[var(--border-color)] rounded-md bg-[var(--background)] text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)] focus:ring-1 focus:ring-[var(--accent-primary)] resize-y disabled:opacity-60"
                />
                {dirty && (
                  <button
                    type="button"
                    onClick={handleRevert}
                    disabled={busy}
                    className="flex items-center gap-1.5 text-xs text-[var(--muted)] hover:text-[var(--foreground)] disabled:opacity-40 transition-colors"
                  >
                    <FaUndo className="text-[10px]" /> Revert to saved
                  </button>
                )}
              </div>
            )}

            {tab === 'preview' && (
              <div className="min-h-[180px] p-3 border border-[var(--border-color)] rounded-md bg-[var(--background)]">
                {guidanceText.trim() ? (
                  <div className="prose prose-sm max-w-none">
                    <Markdown content={guidanceText} />
                  </div>
                ) : (
                  <p className="text-[var(--muted)] text-xs italic">Nothing to preview — guidance is empty.</p>
                )}
              </div>
            )}

            {tab === 'compare' && diff && (
              <div>
                <div className="grid grid-cols-2 gap-2 text-xs text-[var(--muted)] mb-1.5">
                  <span>In effect (frozen in current context)</span>
                  <span>Your edit</span>
                </div>
                <div className="grid grid-cols-2 gap-2">
                  {(['left', 'right'] as const).map((side) => (
                    <pre key={side} className="min-h-[180px] max-h-[280px] overflow-auto p-2.5 border border-[var(--border-color)] rounded-md bg-[var(--background)] font-mono text-xs leading-relaxed">
                      {diff[side].map((l, idx) => (
                        <div key={idx} className={`${markBg[l.mark]} whitespace-pre-wrap`}>
                          <span className="inline-block w-4 text-[var(--muted)] select-none">
                            {l.mark === 'del' ? '−' : l.mark === 'add' ? '+' : ' '}
                          </span>
                          {l.text || ' '}
                        </div>
                      ))}
                    </pre>
                  ))}
                </div>
                {guidanceUsed === null && (
                  <p className="mt-2 text-xs text-[var(--muted)] italic">
                    No frozen guidance in the current context yet — everything on the right will be new.
                  </p>
                )}
              </div>
            )}
          </div>

          {/* ── Branch (ALWAYS shown — branch is part of wiki identity) ── */}
          {/* Phase 4: branch input is no longer hidden when no token is
              needed. Each (repo, branch) pair is a distinct wiki, so
              the user must always be able to choose a different branch
              to onboard the same repo on a new branch. */}
          <div className="px-5 py-4 border-b border-[var(--border-color)]">
            <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--muted)] mb-3">
              Branch
            </h4>
            <div className="flex items-center gap-3">
              <label htmlFor="gen-branch" className="text-sm text-[var(--foreground)] whitespace-nowrap">Branch</label>
              <input
                id="gen-branch"
                ref={branchInputRef}
                type="text"
                value={branch}
                onChange={(e) => onBranchChange?.(e.target.value)}
                placeholder="default"
                // Branch & Subfolder are wiki-IDENTITY choices, not saved
                // preferences. Chrome's form-history autofill would re-inject a
                // previously-onboarded value (e.g. an old subfolder) and — because
                // autofill fires onChange — overwrite the field even on a fresh
                // whole-repo onboard, then re-inject it after the Generate
                // navigation. Disable autofill here so these fields start (and
                // stay) exactly what the user set. The Token field keeps autofill
                // on purpose (it IS a saved credential).
                autoComplete="off"
                data-1p-ignore
                data-lpignore="true"
                disabled={busy || isRegen}
                className="input-japanese w-40 px-3 py-1.5 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)] font-mono disabled:opacity-50 disabled:cursor-not-allowed"
              />
              <span className="text-xs text-[var(--muted)]">
                {isRegen
                  ? 'Branch is fixed for this context — create a new context to target a different branch.'
                  : "Leave empty for the repo’s default branch. Different branches = separate contexts."}
              </span>
            </div>

            {/* Subfolder scope — mirrors the Branch field exactly: EDITABLE
                for a fresh onboard, read-only at regen (subfolder is fixed
                identity once a wiki is generated, just like branch). Always
                rendered (empty = whole repo), like Branch. */}
            <div className="flex items-center gap-3 mt-3">
              <label htmlFor="gen-subfolder" className="text-sm text-[var(--foreground)] whitespace-nowrap">Subfolder</label>
              <input
                id="gen-subfolder"
                data-testid="gen-subfolder"
                type="text"
                value={subfolder}
                onChange={(e) => onSubfolderChange?.(e.target.value)}
                placeholder="e.g. services/api — leave blank for the whole repo"
                // See the Branch input above — identity field, autofill OFF so a
                // stale subfolder is never re-injected on a fresh whole-repo onboard.
                autoComplete="off"
                data-1p-ignore
                data-lpignore="true"
                disabled={busy || isRegen}
                className="input-japanese w-72 px-3 py-1.5 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)] font-mono disabled:opacity-50 disabled:cursor-not-allowed"
              />
              <span className="text-xs text-[var(--muted)]">
                {isRegen
                  ? 'Subfolder is fixed for this context — create a new context to scope a different subfolder.'
                  : 'Leave blank for the whole repo. A subfolder builds a separate, scoped wiki.'}
              </span>
            </div>
          </div>

          {/* ── Token / Auth (non-local repos only) ── */}
          {(showTokenInput || authRequired || isAuthLoading) && (
            <div className="px-5 py-4 border-b border-[var(--border-color)]">
              <h4 className="text-xs font-semibold uppercase tracking-wide text-[var(--muted)] mb-3">
                Access
              </h4>
              {showTokenInput && !localToken && (
                <div className="mb-3 px-3 py-2 rounded-md bg-amber-500/10 border border-amber-500/30 text-amber-700 dark:text-amber-300 text-xs">
                  A personal access token is required for private repositories. Enter it below, or leave empty for public repos.
                </div>
              )}
              {showTokenInput && (
                <TokenInput
                  selectedPlatform={localPlatform}
                  setSelectedPlatform={setLocalPlatform}
                  accessToken={localToken}
                  setAccessToken={setLocalToken}
                  showTokenSection={showTokenSection}
                  onToggleTokenSection={() => setShowTokenSection(!showTokenSection)}
                  allowPlatformChange={false}
                  hasStoredToken={hasStoredToken}
                  onClearStoredToken={onClearStoredToken}
                  inputRef={tokenInputRef}
                  extraSection={tokenExtraSection}
                />
              )}
              {isAuthLoading && (
                <p className="text-xs text-[var(--muted)]">Loading authentication status…</p>
              )}
              {!isAuthLoading && authRequired && (
                <div className="mt-3">
                  <label htmlFor="gen-auth-code" className="block text-xs font-medium text-[var(--foreground)] mb-1">
                    Authorization Code
                  </label>
                  <input
                    type="password"
                    id="gen-auth-code"
                    value={authCode}
                    onChange={(e) => setAuthCode(e.target.value)}
                    className="input-japanese block w-full px-3 py-2 text-sm rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)]"
                    placeholder="Enter your authorization code"
                  />
                </div>
              )}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="shrink-0 px-5 py-3 border-t border-[var(--border-color)] flex items-center justify-between gap-3">
          {submitError ? (
            <p className="text-xs text-rose-600 dark:text-rose-400 flex-1">{submitError}</p>
          ) : (
            <span />
          )}
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              disabled={busy}
              className="px-4 py-2 text-sm rounded-md border border-[var(--border-color)]/50 text-[var(--muted)] bg-transparent hover:bg-[var(--background)] hover:text-[var(--foreground)] disabled:opacity-40 transition-colors"
            >
              Cancel
            </button>
            <button
              type="button"
              data-testid="generation-confirm"
              onClick={handleGenerate}
              disabled={busy}
              className="btn-japanese px-4 py-2 text-sm rounded-md disabled:opacity-40 disabled:cursor-not-allowed"
            >
              {primaryLabel}
            </button>
          </div>
        </div>

      </div>
    </div>,
    document.body,
  );
}
