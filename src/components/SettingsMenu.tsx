'use client';

import { useEffect, useRef, useState } from 'react';
import { useTheme } from 'next-themes';

/** U63: one shared pill switch so every Settings row uses the SAME control. */
function Switch({
  checked, onClick, disabled, label, testid,
}: {
  checked: boolean;
  onClick: () => void;
  disabled?: boolean;
  label: string;
  testid?: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      data-testid={testid}
      disabled={disabled}
      onClick={onClick}
      className={
        'shrink-0 relative inline-flex h-5 w-9 items-center rounded-full transition-colors disabled:opacity-50 ' +
        (checked ? 'bg-[color:var(--accent)]' : 'bg-[color:var(--surface-2)] border border-[color:var(--border-default)]')
      }
    >
      <span
        className={
          'inline-block h-4 w-4 transform rounded-full bg-white transition-transform ' +
          (checked ? 'translate-x-4' : 'translate-x-0.5')
        }
      />
    </button>
  );
}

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
export function SettingsMenu({
  placement = 'dropdown',
}: {
  /**
   * 'dropdown' — legacy top-right gear, panel drops down (pre-shell).
   * 'sidebar'  — sidebar-footer row, panel pops UP from the bottom-left
   *              (sidebar-shell Phase A6). Test anchors are identical in
   *              both variants (accessible name "Settings",
   *              settings-panel / auto-correction-toggle testids).
   */
  placement?: 'dropdown' | 'sidebar';
}) {
  const [open, setOpen] = useState(false);
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ref = useRef<HTMLDivElement>(null);
  // Theme as a controlled switch (light↔dark). `mounted` guards the initial
  // SSR render where next-themes' value is undefined (avoids a hydration
  // mismatch on the switch's checked state).
  const { resolvedTheme, setTheme } = useTheme();
  const [mounted, setMounted] = useState(false);
  useEffect(() => { setMounted(true); }, []);
  const isDark = mounted && resolvedTheme === 'dark';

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

  // Load lazily when the menu first opens.
  useEffect(() => {
    if (open && enabled === null) load();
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

  const isSidebar = placement === 'sidebar';

  return (
    <div className="relative" ref={ref} data-testid="settings-menu">
      <button
        type="button"
        aria-label="Settings"
        title="Settings"
        onClick={() => setOpen(o => !o)}
        className={
          isSidebar
            ? 'flex h-10 w-full items-center gap-2 rounded-md px-2.5 text-left text-[13px] text-sidebar-foreground/70 transition-colors duration-150 hover:bg-sidebar-accent hover:text-sidebar-accent-foreground group-data-[collapsible=icon]:size-8 group-data-[collapsible=icon]:justify-center group-data-[collapsible=icon]:p-2'
            : 'text-[color:var(--text-muted)] hover:text-[color:var(--text-default)] rounded p-1.5 transition-colors'
        }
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
        {isSidebar && (
          <span className="truncate group-data-[collapsible=icon]:hidden">
            Settings
          </span>
        )}
      </button>

      {open && (
        <div
          data-testid="settings-panel"
          className={
            (isSidebar
              ? 'absolute bottom-full left-0 mb-2 '
              : 'absolute right-0 mt-2 ') +
            'w-72 rounded-lg border border-[color:var(--border-subtle)] bg-[color:var(--surface-1)] shadow-lg p-3 z-50'
          }
        >
          <div className="text-xs font-semibold uppercase tracking-wide text-[color:var(--text-muted)] mb-2">
            Settings
          </div>

          {/* U63 (user): both settings rows share ONE layout — a left text
              block (title + description) with the control on the RIGHT. */}

          {/* Dark mode (moved into this menu 2026-07-10 to end the top-right
              overlap; one settings surface). Titled "Dark mode" — not "Theme" —
              because the control is a binary on/off switch, and a switch labeled
              "Theme" reads as nonsensical (user, 2026-07-14). */}
          <div className="flex items-center justify-between gap-3 py-2.5 border-b border-[color:var(--border-subtle)]">
            <div className="min-w-0">
              <div className="text-sm font-medium text-[color:var(--text-default)]">
                Dark mode
              </div>
              <div className="text-xs text-[color:var(--text-muted)] mt-0.5">
                Use a dark color scheme across the app.
              </div>
            </div>
            <Switch
              checked={isDark}
              onClick={() => setTheme(isDark ? 'light' : 'dark')}
              label="Toggle dark mode"
              testid="theme-switch"
            />
          </div>

          <div className="flex items-center justify-between gap-3 py-2.5">
            <div className="min-w-0">
              <div className="text-sm font-medium text-[color:var(--text-default)]">
                Auto Correction
              </div>
              <div className="text-xs text-[color:var(--text-muted)] mt-0.5">
                Automatically review and fix reported documentation/source conflicts each night.
              </div>
              {enabled === null && !error && (
                <div className="text-xs text-[color:var(--text-muted)] mt-1">Loading…</div>
              )}
              {error && (
                <div className="text-xs text-[color:var(--danger-fg)] mt-1">
                  {error}{' '}
                  <button
                    type="button"
                    data-testid="settings-retry"
                    onClick={load}
                    className="underline font-medium hover:text-[color:var(--danger-fg)]"
                  >
                    Retry
                  </button>
                </div>
              )}
            </div>
            <Switch
              checked={!!enabled}
              onClick={toggle}
              disabled={busy || enabled === null}
              label="Auto Correction"
              testid="auto-correction-toggle"
            />
          </div>
          {/* Generic skill download moved OUT of this hidden menu to a
              prominent home-page button (user decision 2026-07-10) — it's a
              viewer-facing action, not a tucked-away setting. */}
        </div>
      )}
    </div>
  );
}
