'use client';

import { useEffect, useRef, useState } from 'react';

/**
 * Global Settings dropdown (extensible). For now it holds a single toggle:
 * Auto Correction — the global wiki<->source conflict reconciler. The toggle
 * is backed by the sentinel CONFLICT_RECONCILE schedule's `enabled` flag via
 * /api/settings/auto-correction (GET to read, PUT to set). See
 * docs/CONFLICT_FEEDBACK_DESIGN.md.
 *
 * Calls go through the relative `/api/...` path (proxied by next.config.ts
 * rewrites), NOT cross-origin via backendHttpUrl(). A cross-origin call bakes
 * NEXT_PUBLIC_BACKEND_PORT into the client bundle; if that port is ever stale
 * (e.g. a Playwright stack leaking into the shared .next cache) every call
 * fails with ERR_CONNECTION_REFUSED. Same-origin via the proxy is immune.
 */
export function SettingsMenu() {
  const [open, setOpen] = useState(false);
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [skillServerUrl, setSkillServerUrl] = useState('');
  // Mirrors the server-side validation (api.py _validate_skill_server_url):
  // plain http(s) base URL, no whitespace/quotes/shell metacharacters, max
  // 500 chars — the URL is baked into a bash-sourced config.env.
  const skillUrlValid =
    skillServerUrl.trim().length <= 500 &&
    /^https?:\/\/[A-Za-z0-9._~%\-:/\[\]]+$/.test(skillServerUrl.trim());
  const ref = useRef<HTMLDivElement>(null);

  async function load() {
    setError(null); // clear any prior error so a retry shows the loading state
    try {
      const r = await fetch('/api/settings/auto-correction');
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      setEnabled(!!d.enabled);
    } catch {
      setError('Could not load settings');
    }
  }

  // Load lazily when the menu first opens. The generic-skill server URL
  // defaults to the origin the browser already reached (single-ingress S4:
  // correct by construction, unlike build-time NEXT_PUBLIC_BACKEND_PORT) —
  // prefilled but editable, same pattern as the repo-page skill modal.
  useEffect(() => {
    if (open && enabled === null) load();
    if (open) setSkillServerUrl(prev => prev || window.location.origin);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // Close on outside click.
  useEffect(() => {
    function onDoc(e: MouseEvent) {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    }
    if (open) document.addEventListener('mousedown', onDoc);
    return () => document.removeEventListener('mousedown', onDoc);
  }, [open]);

  async function toggle() {
    if (enabled === null) return;
    const next = !enabled;
    setBusy(true);
    setError(null);
    setEnabled(next); // optimistic
    try {
      const r = await fetch('/api/settings/auto-correction', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: next }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      setEnabled(!!d.enabled);
    } catch {
      setEnabled(!next); // revert
      setError('Update failed');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="relative" ref={ref} data-testid="settings-menu">
      <button
        type="button"
        aria-label="Settings"
        title="Settings"
        onClick={() => setOpen(o => !o)}
        className="text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-100 rounded p-1.5 transition-colors"
      >
        <svg viewBox="0 0 24 24" fill="none" className="w-5 h-5" aria-hidden="true">
          <circle cx="12" cy="12" r="3" stroke="currentColor" strokeWidth="2" />
          <path
            d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </button>

      {open && (
        <div
          data-testid="settings-panel"
          className="absolute right-0 mt-2 w-72 rounded-lg border border-gray-200 dark:border-gray-800 bg-white dark:bg-gray-950 shadow-lg p-3 z-50"
        >
          <div className="text-xs font-semibold uppercase tracking-wide text-gray-500 mb-2">
            Settings
          </div>
          <div className="flex items-start gap-3">
            <button
              type="button"
              role="switch"
              aria-checked={!!enabled}
              aria-label="Auto Correction"
              data-testid="auto-correction-toggle"
              disabled={busy || enabled === null}
              onClick={toggle}
              className={
                'mt-0.5 shrink-0 relative inline-flex h-5 w-9 items-center rounded-full transition-colors disabled:opacity-50 ' +
                (enabled ? 'bg-blue-600' : 'bg-gray-300 dark:bg-gray-700')
              }
            >
              <span
                className={
                  'inline-block h-4 w-4 transform rounded-full bg-white transition-transform ' +
                  (enabled ? 'translate-x-4' : 'translate-x-0.5')
                }
              />
            </button>
            <div>
              <div className="text-sm font-medium text-gray-900 dark:text-gray-100">
                Auto Correction
              </div>
              <div className="text-xs text-gray-500 mt-0.5">
                Automatically review and fix reported wiki/source conflicts each night.
              </div>
              {enabled === null && !error && (
                <div className="text-xs text-gray-400 mt-1">Loading…</div>
              )}
              {error && (
                <div className="text-xs text-red-600 mt-1">
                  {error}{' '}
                  <button
                    type="button"
                    data-testid="settings-retry"
                    onClick={load}
                    className="underline font-medium hover:text-red-700"
                  >
                    Retry
                  </button>
                </div>
              )}
            </div>
          </div>

          {/* Generic skill download — repo-UNBOUND package: the agent resolves
              which wiki to use at runtime (SKILL.md step 0) from the server's
              wiki list. Server URL is prefilled with the current origin but
              editable, mirroring the repo-page Download Skill modal. */}
          <div className="mt-3 pt-3 border-t border-gray-200 dark:border-gray-800">
            <div className="text-sm font-medium text-gray-900 dark:text-gray-100">
              Generic Skill
            </div>
            <div className="text-xs text-gray-500 mt-0.5 mb-2">
              One skill package for all wikis on this server — agents pick the
              matching wiki from your repo, branch, and folder.
            </div>
            <label
              htmlFor="generic-skill-server-url"
              className="block text-[10px] font-semibold uppercase tracking-wide text-gray-500 mb-1"
            >
              Prelude server URL
            </label>
            <input
              id="generic-skill-server-url"
              type="text"
              value={skillServerUrl}
              onChange={e => setSkillServerUrl(e.target.value)}
              data-testid="generic-skill-server-url"
              className="w-full px-2 py-1.5 text-xs font-mono rounded-md border border-gray-200 dark:border-gray-800 bg-transparent text-gray-900 dark:text-gray-100 mb-2"
            />
            <a
              href={`/api/wiki/skill-package-generic?server_url=${encodeURIComponent(skillServerUrl)}`}
              download="prelude-skill-generic.zip"
              data-testid="generic-skill-download"
              aria-disabled={!skillUrlValid}
              onClick={e => {
                // Server also rejects malformed URLs (400) — this just keeps
                // the obviously-broken package (PRELUDE_SOURCE empty/garbage)
                // from being downloadable in the first place.
                if (!skillUrlValid) {
                  e.preventDefault();
                  return;
                }
                setOpen(false);
              }}
              className={
                'inline-flex items-center gap-1.5 text-xs px-3 py-1.5 rounded-md border border-gray-200 dark:border-gray-800 transition-colors ' +
                (skillUrlValid
                  ? 'text-gray-900 dark:text-gray-100 hover:bg-gray-50 dark:hover:bg-gray-900'
                  : 'text-gray-400 dark:text-gray-600 cursor-not-allowed')
              }
            >
              <svg viewBox="0 0 24 24" fill="none" className="w-3.5 h-3.5" aria-hidden="true">
                <path
                  d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
              Download generic skill
            </a>
          </div>
        </div>
      )}
    </div>
  );
}
