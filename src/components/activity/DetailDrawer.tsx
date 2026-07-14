'use client';

import { createPortal } from 'react-dom';

import React, { useEffect } from 'react';

interface DetailDrawerProps {
  open: boolean;
  title: React.ReactNode;
  onClose: () => void;
  children: React.ReactNode;
  testid?: string;
}

/**
 * Generic right-side detail drawer — same shell/behaviour as the Jobs
 * page's JobDetailDrawer (backdrop click-dismiss, Escape to close, sticky
 * header). Content is supplied per-tab by the Activity page.
 */
export function DetailDrawer({ open, title, onClose, children, testid }: DetailDrawerProps) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;

  if (typeof document === 'undefined') return null;
  return createPortal(
    <div data-testid={testid} className="fixed inset-0 z-40 flex pointer-events-none">
      <div
        data-testid="drawer-backdrop"
        onClick={onClose}
        className="flex-1 bg-black/30 pointer-events-auto"
      />
      <aside className="w-[36rem] max-w-full bg-[color:var(--surface-1)] shadow-xl border-l border-[color:var(--border-subtle)] pointer-events-auto overflow-y-auto">
        <header className="sticky top-0 bg-[color:var(--surface-1)] border-b border-[color:var(--border-subtle)] px-4 py-3 flex items-center gap-2">
          <h2 className="text-sm font-semibold text-[color:var(--text-default)] truncate flex-1">
            {title}
          </h2>
          <button
            type="button"
            data-testid="drawer-close"
            onClick={onClose}
            aria-label="Close"
            className="ml-2 px-2 text-[color:var(--text-muted)] hover:text-[color:var(--text-strong)]"
          >
            ×
          </button>
        </header>
        {children}
      </aside>
    </div>,
    document.body,
  );
}

/** Two-column key/value grid matching the Jobs drawer summary section. */
export function KVGrid({ rows }: { rows: Array<[string, React.ReactNode]> }) {
  return (
    <section className="px-4 py-3 border-b border-[color:var(--border-subtle)] grid grid-cols-[7rem_1fr] gap-y-1 gap-x-3 text-xs">
      {rows.map(([k, v], i) => (
        <React.Fragment key={i}>
          <span className="text-[color:var(--text-muted)]">{k}</span>
          <span className="break-all">{v ?? '—'}</span>
        </React.Fragment>
      ))}
    </section>
  );
}

/** Labelled monospace block for longer text / JSON. */
export function DetailBlock({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <section className="px-4 py-3 border-b border-[color:var(--border-subtle)]">
      <h3 className="text-xs uppercase tracking-wider text-[color:var(--text-muted)] mb-2">{label}</h3>
      <pre className="text-xs font-mono p-2 rounded bg-[color:var(--surface-2)] overflow-x-auto whitespace-pre-wrap break-all">
        {children}
      </pre>
    </section>
  );
}
