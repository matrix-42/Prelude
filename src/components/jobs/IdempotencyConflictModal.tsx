'use client';

import React, { useState } from 'react';
import Link from 'next/link';
import { cancelJob } from '@/utils/jobActions';


export interface IdempotencyConflictModalProps {
  /** When non-null, the modal is open. */
  conflict: {
    existing_job_id: string;
    existing_params: Record<string, unknown>;
    /** The params the user *tried* to submit. Diffed against existing. */
    attempted_params: Record<string, unknown>;
  } | null;
  onClose: () => void;
  /** Called after the existing job is cancelled and the caller should
   *  retry the original POST. */
  onCancelAndRetry: () => Promise<void> | void;
}


/** Show only the keys that differ between two flat objects. Cosmetic — used
 *  to highlight what the user actually changed. Nested objects are
 *  compared by JSON.stringify (good enough for the params shape). */
function diffKeys(
  a: Record<string, unknown>,
  b: Record<string, unknown>,
): string[] {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  const diffs: string[] = [];
  for (const k of keys) {
    if (JSON.stringify(a[k]) !== JSON.stringify(b[k])) diffs.push(k);
  }
  return diffs;
}


function fmt(v: unknown): string {
  if (v === null || v === undefined) return '(not set)';
  if (typeof v === 'string' && v.length > 80) return JSON.stringify(v.slice(0, 77) + '…');
  return JSON.stringify(v);
}


export function IdempotencyConflictModal({
  conflict,
  onClose,
  onCancelAndRetry,
}: IdempotencyConflictModalProps) {
  const [phase, setPhase] = useState<'idle' | 'cancelling' | 'failed'>('idle');
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  if (!conflict) return null;

  const differingKeys = diffKeys(conflict.existing_params, conflict.attempted_params);

  const handleCancelAndRetry = async () => {
    setPhase('cancelling');
    setErrorMessage(null);
    const start = Date.now();
    const result = await cancelJob(conflict.existing_job_id);
    if (!result.ok) {
      setPhase('failed');
      setErrorMessage(result.error ?? 'Couldn\'t cancel the existing job.');
      return;
    }
    // Wait up to 10s for the job to actually reach a terminal state
    // (CANCELLED or otherwise). Per docs/SCHEDULER_UI.md §11, the LLM
    // subprocess termination typically takes <2s.
    while (Date.now() - start < 10_000) {
      const resp = await fetch(`/api/jobs/${encodeURIComponent(conflict.existing_job_id)}`);
      if (resp.status === 404) break;
      if (resp.ok) {
        const j = await resp.json();
        if (['CANCELLED', 'COMPLETED', 'FAILED'].includes(j.status)) break;
      }
      await new Promise(r => setTimeout(r, 500));
    }
    if (Date.now() - start >= 10_000) {
      setPhase('failed');
      setErrorMessage(
        'Existing job did not cancel cleanly within 10 seconds. Try again?',
      );
      return;
    }
    setPhase('idle');
    await onCancelAndRetry();
    onClose();
  };

  return (
    <div
      data-testid="idempotency-modal"
      role="dialog"
      aria-modal="true"
      aria-labelledby="idempotency-modal-title"
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/40"
      onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}
    >
      <div
        className="w-full max-w-lg bg-white dark:bg-gray-900 rounded-lg shadow-xl border border-gray-200 dark:border-gray-700 overflow-hidden"
        onClick={e => e.stopPropagation()}
      >
        <header className="px-4 py-3 border-b border-gray-200 dark:border-gray-700">
          <h2
            id="idempotency-modal-title"
            className="text-base font-semibold text-gray-900 dark:text-gray-100"
          >
            A wiki regeneration is already running for this repo
          </h2>
        </header>

        <div className="px-4 py-4 space-y-3 text-sm text-gray-700 dark:text-gray-300">
          <p>
            The existing job was started with different settings:
          </p>
          {differingKeys.length === 0 ? (
            <div data-testid="modal-no-diff" className="text-gray-500 italic">
              (No semantic differences detected — try View existing job.)
            </div>
          ) : (
            <ul data-testid="modal-diff-list" className="text-xs font-mono space-y-1">
              {differingKeys.map(k => (
                <li key={k} className="rounded bg-gray-50 dark:bg-gray-800/50 px-2 py-1">
                  <span className="font-semibold text-gray-600 dark:text-gray-400">{k}:</span>
                  {' '}<span className="text-gray-500">existing</span>{' '}{fmt(conflict.existing_params[k])}
                  <br />
                  <span className="ml-[5em] text-gray-500">this attempt</span>{' '}{fmt(conflict.attempted_params[k])}
                </li>
              ))}
            </ul>
          )}
        </div>

        {errorMessage && (
          <div
            data-testid="modal-error"
            className="mx-4 mb-3 px-3 py-2 text-xs rounded border border-red-300 bg-red-50 dark:bg-red-950/30 dark:border-red-700 text-red-700 dark:text-red-300"
          >
            {errorMessage}
          </div>
        )}

        <footer className="px-4 py-3 border-t border-gray-200 dark:border-gray-700 flex flex-wrap gap-2 justify-end">
          <Link
            href={`/jobs?selected=${conflict.existing_job_id}`}
            data-testid="modal-view-existing"
            className="px-3 py-1.5 text-sm rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-800"
            onClick={onClose}
          >
            View existing job
          </Link>
          <button
            type="button"
            data-testid="modal-cancel-and-retry"
            disabled={phase === 'cancelling'}
            onClick={handleCancelAndRetry}
            className="px-3 py-1.5 text-sm rounded border border-blue-500 bg-blue-500 text-white hover:bg-blue-600 disabled:opacity-50"
          >
            {phase === 'cancelling' ? 'Cancelling existing job...' : 'Cancel & start fresh'}
          </button>
          <button
            type="button"
            data-testid="modal-dismiss"
            disabled={phase === 'cancelling'}
            onClick={onClose}
            className="px-3 py-1.5 text-sm rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-800 disabled:opacity-50"
          >
            Dismiss
          </button>
        </footer>
      </div>
    </div>
  );
}
