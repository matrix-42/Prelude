'use client';

/**
 * Generic (repo-unbound) skill download dialog — THE single entry point
 * (U15-8: the home footer link and the placeholder sidebar row used to
 * coexist on one screen; now the sidebar "Skills" button opens this from
 * any route). Portaled to document.body: the inset panel is transformed +
 * overflow-hidden, so an in-tree fixed overlay could not cover the sidebar.
 * Test ids (generic-skill-server-url / generic-skill-download) are the
 * fast-tier contract — do not rename.
 */
import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { FaDownload, FaTimes } from 'react-icons/fa';

export function GenericSkillModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [serverUrl, setServerUrl] = useState('');

  useEffect(() => {
    if (open) setServerUrl(window.location.origin);
  }, [open]);

  // U14L-006: mirror the backend's whitelist (api.py _SKILL_SERVER_URL_RE):
  // plain http(s), host/port/path chars only, <=500 — new URL() alone accepts
  // schemes/queries the backend always 400s.
  const urlValid =
    serverUrl.trim().length <= 500 &&
    /^https?:\/\/[A-Za-z0-9._~%\-:/\[\]]+$/.test(serverUrl.trim().replace(/\/+$/, ''));

  if (!open || typeof document === 'undefined') return null;
  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-[color:var(--overlay)] p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Download Skill"
        className="mx-4 w-full max-w-md rounded-lg border border-[color:var(--border-subtle)] bg-[color:var(--surface-1)] p-6 shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="mb-4 flex items-center justify-between">
          <h3 className="text-base font-semibold text-[color:var(--text-strong)]">Download Skill</h3>
          <button
            type="button"
            aria-label="Close"
            onClick={onClose}
            className="text-[color:var(--text-muted)] hover:text-[color:var(--text-strong)]"
          >
            <FaTimes />
          </button>
        </div>
        <p className="mb-4 text-xs text-[color:var(--text-muted)]">
          One skill package for every context on this server — your agents
          pick the matching one from the repo, branch, and folder at runtime.
        </p>
        <label
          htmlFor="generic-skill-server-url"
          className="mb-1 block text-[10px] font-semibold uppercase tracking-wide text-[color:var(--text-muted)]"
        >
          Prelude server URL
        </label>
        <input
          id="generic-skill-server-url"
          type="text"
          value={serverUrl}
          onChange={(e) => setServerUrl(e.target.value)}
          data-testid="generic-skill-server-url"
          className="mb-2 block w-full rounded-md border border-[color:var(--border-default)] bg-[color:var(--surface-2)] px-3 py-2 font-mono text-sm text-[color:var(--text-default)] outline-none focus:border-[color:var(--focus-ring)]"
        />
        <p className="mb-4 text-xs text-[color:var(--text-muted)]">
          Edit if agents connect from a different network (VPN, SSH tunnel, etc.)
        </p>
        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md border border-[color:var(--border-subtle)] px-4 py-2 text-sm text-[color:var(--text-muted)] transition-colors hover:bg-[color:var(--surface-2)] hover:text-[color:var(--text-default)]"
          >
            Cancel
          </button>
          <a
            href={`/api/wiki/skill-package-generic?server_url=${encodeURIComponent(serverUrl)}`}
            download="prelude-skill.zip"
            data-testid="generic-skill-download"
            aria-disabled={!urlValid}
            onClick={(e) => {
              if (!urlValid) { e.preventDefault(); return; }
              onClose();
            }}
            className={
              'flex items-center gap-2 rounded-md bg-[color:var(--accent)] px-4 py-2 text-sm text-[color:var(--on-accent)] transition-colors hover:bg-[color:var(--accent-hover)] ' +
              (urlValid ? '' : 'cursor-not-allowed opacity-50')
            }
          >
            <FaDownload />
            Download
          </a>
        </div>
      </div>
    </div>,
    document.body,
  );
}
