'use client';

import React, { useState } from 'react';


export interface FullRegenModalProps {
  /** Set to true to open. */
  open: boolean;
  onClose: () => void;
  repoKey: string;
  /** Called after the trigger POST succeeds, with the new job_id. */
  onTriggered?: (jobId: string) => void;
}


/**
 * Confirmation modal for the "Force full rebuild" button.
 * Triggers GENERATE_WIKI with force_rebuild=true — purges all wiki
 * artifacts and regenerates from scratch. The user must opt in.
 */
export function FullRegenModal({
  open, onClose, repoKey, onTriggered,
}: FullRegenModalProps) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!open) return null;

  const handleConfirm = async () => {
    setPending(true);
    setError(null);
    const resp = await fetch('/api/jobs/trigger/GENERATE_WIKI', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ repo_key: repoKey, params: { force_rebuild: true } }),
    });
    setPending(false);
    if (resp.status === 409) {
      const body = await resp.json().catch(() => ({}));
      setError(
        `An active job already exists for this repo (` +
        `${body?.detail?.existing_job_id?.slice(0, 8) ?? ''}…). ` +
        `Cancel it first or wait for it to finish.`,
      );
      return;
    }
    if (!resp.ok) {
      setError(`Server returned ${resp.status}`);
      return;
    }
    const json = await resp.json();
    onTriggered?.(json.job_id);
    onClose();
  };

  return (
    <div
      data-testid="full-regen-modal"
      role="dialog"
      aria-modal="true"
      aria-labelledby="full-regen-title"
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/40"
      onClick={(e) => { if (e.target === e.currentTarget && !pending) onClose(); }}
    >
      <div className="w-full max-w-lg bg-white dark:bg-gray-900 rounded-lg shadow-xl border border-gray-200 dark:border-gray-700 overflow-hidden"
           onClick={e => e.stopPropagation()}>
        <header className="px-4 py-3 border-b border-gray-200 dark:border-gray-700">
          <h2 id="full-regen-title"
              className="text-base font-semibold text-gray-900 dark:text-gray-100">
            Rebuild the entire wiki from scratch?
          </h2>
        </header>
        <div className="px-4 py-4 space-y-2 text-sm text-gray-700 dark:text-gray-300">
          <p>
            This will <strong>delete every existing page</strong> for{' '}
            <code className="font-mono text-xs">{repoKey}</code>:
          </p>
          <ul className="list-disc pl-5 text-xs text-gray-600 dark:text-gray-400 space-y-0.5">
            <li>generated markdown pages</li>
            <li>manifest + generation cache</li>
            <li>per-page source-file index</li>
          </ul>
          <p className="text-xs">
            A fresh generation will start immediately and typically takes
            several minutes (depending on repo size and Claude availability).
            Auto-update settings are preserved.
          </p>
          <p className="text-xs italic text-gray-500">
            For incremental updates that preserve existing pages, use the
            auto-update toggle on this page instead.
          </p>
        </div>
        {error && (
          <div data-testid="full-regen-modal-error"
               className="mx-4 mb-3 px-3 py-2 text-xs rounded border border-red-300 bg-red-50 dark:bg-red-950/30 dark:border-red-700 text-red-700 dark:text-red-300">
            {error}
          </div>
        )}
        <footer className="px-4 py-3 border-t border-gray-200 dark:border-gray-700 flex justify-end gap-2">
          <button type="button"
                  data-testid="full-regen-cancel"
                  disabled={pending}
                  onClick={onClose}
                  className="px-3 py-1.5 text-sm rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-800 disabled:opacity-50">
            Cancel
          </button>
          <button type="button"
                  data-testid="full-regen-confirm"
                  disabled={pending}
                  onClick={handleConfirm}
                  className="px-3 py-1.5 text-sm rounded border border-red-500 bg-red-500 text-white hover:bg-red-600 disabled:opacity-50">
            {pending ? 'Starting...' : 'Yes, rebuild from scratch'}
          </button>
        </footer>
      </div>
    </div>
  );
}
