'use client';

import React, { useEffect, useMemo, useState } from 'react';
import { FaTimes, FaUndo, FaSave, FaSync } from 'react-icons/fa';
import Markdown from './Markdown';

interface GuidanceModalProps {
  isOpen: boolean;
  onClose: () => void;
  guidanceText: string;
  setGuidanceText: (v: string) => void;
  guidanceFileText: string;
  guidanceUsed: string | null;
  guidancePath: string;
  guidanceBusy: boolean;
  regenerating: boolean;
  onSave: () => void | Promise<void>;
  onRegenerate: () => void | Promise<void>;
}

type Tab = 'edit' | 'preview' | 'compare';

type Status = { label: string; tone: 'ok' | 'warn' | 'muted' };

function computeStatus(text: string, fileText: string, used: string | null): Status {
  if (text !== fileText) return { label: 'Unsaved changes', tone: 'warn' };
  if (!text.trim()) return { label: 'Empty', tone: 'muted' };
  if ((used ?? '') === text) return { label: 'In effect', tone: 'ok' };
  return { label: 'Saved — not yet applied', tone: 'warn' };
}

const toneClass: Record<Status['tone'], string> = {
  ok: 'bg-[color:var(--success-soft)] text-[color:var(--success-fg)] border-[color:var(--success)]/30',
  warn: 'bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)] border-[color:var(--warning)]/30',
  muted: 'bg-[color:var(--surface-2)] text-[color:var(--text-muted)] border-[color:var(--border-subtle)]',
};

type DiffMark = 'same' | 'add' | 'del';
interface DiffLine { text: string; mark: DiffMark }

// Classic LCS line-diff. Small inputs (guidance files are ~KBs), so O(n*m) is fine.
function diffLines(a: string, b: string): { left: DiffLine[]; right: DiffLine[] } {
  const aLines = a.split('\n');
  const bLines = b.split('\n');
  const n = aLines.length;
  const m = bLines.length;
  const dp: number[][] = Array.from({ length: n + 1 }, () => new Array(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = aLines[i] === bLines[j]
        ? dp[i + 1][j + 1] + 1
        : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const left: DiffLine[] = [];
  const right: DiffLine[] = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (aLines[i] === bLines[j]) {
      left.push({ text: aLines[i], mark: 'same' });
      right.push({ text: bLines[j], mark: 'same' });
      i++; j++;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      left.push({ text: aLines[i], mark: 'del' });
      right.push({ text: '', mark: 'same' });
      i++;
    } else {
      left.push({ text: '', mark: 'same' });
      right.push({ text: bLines[j], mark: 'add' });
      j++;
    }
  }
  while (i < n) { left.push({ text: aLines[i++], mark: 'del' }); right.push({ text: '', mark: 'same' }); }
  while (j < m) { left.push({ text: '', mark: 'same' }); right.push({ text: bLines[j++], mark: 'add' }); }
  return { left, right };
}

const markBg: Record<DiffMark, string> = {
  same: '',
  add: 'bg-[color:var(--success-soft)]',
  del: 'bg-[color:var(--danger-soft)]',
};

const GuidanceModal: React.FC<GuidanceModalProps> = ({
  isOpen,
  onClose,
  guidanceText,
  setGuidanceText,
  guidanceFileText,
  guidanceUsed,
  guidancePath,
  guidanceBusy,
  regenerating,
  onSave,
  onRegenerate,
}) => {
  const [tab, setTab] = useState<Tab>('edit');
  const status = useMemo(
    () => computeStatus(guidanceText, guidanceFileText, guidanceUsed),
    [guidanceText, guidanceFileText, guidanceUsed],
  );
  const dirty = guidanceText !== guidanceFileText;
  const busy = guidanceBusy || regenerating;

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

  const handleRegenerate = () => {
    const msg = dirty
      ? 'This will save your changes, archive the current context, and regenerate from scratch. Continue?'
      : 'This will archive the current context and regenerate from scratch. Continue?';
    if (confirm(msg)) onRegenerate();
  };

  const tabBtn = (id: Tab, label: string) => (
    <button
      type="button"
      onClick={() => setTab(id)}
      className={`px-3 py-1.5 text-xs rounded-md border transition-colors ${
        tab === id
          ? 'bg-[color:var(--accent)]/15 text-[color:var(--accent-fg)] border-[color:var(--accent)]/30'
          : 'bg-[color:var(--surface-2)] text-[color:var(--text-default)] border-[color:var(--border-subtle)] hover:bg-[color:var(--surface-2)]/80'
      }`}
    >
      {label}
    </button>
  );

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 backdrop-blur-sm"
      onClick={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}
    >
      <div className="bg-[color:var(--surface-1)] border border-[color:var(--border-subtle)] rounded-lg shadow-xl w-full max-w-[1100px] max-h-[90vh] flex flex-col">
        <div className="flex items-center justify-between px-5 py-3 border-b border-[color:var(--border-subtle)]">
          <div>
            <h3 className="text-lg font-bold text-[color:var(--text-strong)]">User Guidance</h3>
            <p className="text-xs text-[color:var(--text-muted)] mt-0.5">
              Repository-specific instructions appended to every LLM prompt during context generation.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={busy}
            className="text-[color:var(--text-muted)] hover:text-[color:var(--text-default)] disabled:opacity-40 p-1"
            title="Close"
          >
            <FaTimes />
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-3 px-5 py-2 border-b border-[color:var(--border-subtle)] text-xs">
          <span className={`px-2 py-1 rounded-full border ${toneClass[status.tone]}`}>
            {status.label}
          </span>
          {guidancePath && (
            <span className="text-[color:var(--text-muted)] font-mono truncate" title={guidancePath}>
              {guidancePath}
            </span>
          )}
          <div className="ml-auto flex items-center gap-2">
            {tabBtn('edit', 'Edit')}
            {tabBtn('preview', 'Preview')}
            {tabBtn('compare', 'Compare')}
          </div>
        </div>

        <div className="flex-1 min-h-0 p-5 overflow-y-auto">
          {tab === 'edit' && (
            <textarea
              value={guidanceText}
              onChange={(e) => setGuidanceText(e.target.value)}
              spellCheck={false}
              disabled={busy}
              placeholder="Describe this repo for the LLM: architecture, domain terms, what to emphasize, what to ignore. Markdown supported."
              className="w-full min-h-[55vh] p-4 font-mono text-sm leading-relaxed border border-[color:var(--border-subtle)] rounded-md bg-[color:var(--surface-2)] text-[color:var(--text-default)] focus:outline-none focus:border-[color:var(--accent)] focus:ring-1 focus:ring-[color:var(--focus-ring)] resize-y disabled:opacity-60"
            />
          )}

          {tab === 'preview' && (
            <div className="min-h-[55vh] p-4 border border-[color:var(--border-subtle)] rounded-md bg-[color:var(--surface-2)]">
              {guidanceText.trim() ? (
                <div className="prose prose-sm md:prose-base max-w-none">
                  <Markdown content={guidanceText} />
                </div>
              ) : (
                <p className="text-[color:var(--text-muted)] text-sm italic">Nothing to preview — guidance is empty.</p>
              )}
            </div>
          )}

          {tab === 'compare' && diff && (
            <div>
              <div className="grid grid-cols-2 gap-3 text-xs text-[color:var(--text-muted)] mb-2">
                <div className="flex items-center justify-between">
                  <span>In effect (frozen in current context)</span>
                  <span className="font-mono">{(guidanceUsed ?? '').length} chars</span>
                </div>
                <div className="flex items-center justify-between">
                  <span>Your edit</span>
                  <span className="font-mono">{guidanceText.length} chars</span>
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <pre className="min-h-[55vh] max-h-[70vh] overflow-auto p-3 border border-[color:var(--border-subtle)] rounded-md bg-[color:var(--surface-2)] font-mono text-xs leading-relaxed">
                  {diff.left.map((l, idx) => (
                    <div key={idx} className={`${markBg[l.mark]} whitespace-pre-wrap`}>
                      <span className="inline-block w-4 text-[color:var(--text-muted)] select-none">
                        {l.mark === 'del' ? '−' : ' '}
                      </span>
                      {l.text || '\u00A0'}
                    </div>
                  ))}
                </pre>
                <pre className="min-h-[55vh] max-h-[70vh] overflow-auto p-3 border border-[color:var(--border-subtle)] rounded-md bg-[color:var(--surface-2)] font-mono text-xs leading-relaxed">
                  {diff.right.map((l, idx) => (
                    <div key={idx} className={`${markBg[l.mark]} whitespace-pre-wrap`}>
                      <span className="inline-block w-4 text-[color:var(--text-muted)] select-none">
                        {l.mark === 'add' ? '+' : ' '}
                      </span>
                      {l.text || '\u00A0'}
                    </div>
                  ))}
                </pre>
              </div>
              {guidanceUsed === null && (
                <p className="mt-2 text-xs text-[color:var(--text-muted)] italic">
                  No frozen guidance in the current context yet — everything you see on the right will be new.
                </p>
              )}
            </div>
          )}
        </div>

        <div className="flex flex-wrap gap-2 justify-end px-5 py-3 border-t border-[color:var(--border-subtle)]">
          <button
            type="button"
            onClick={handleRevert}
            disabled={!dirty || busy}
            className="flex items-center gap-2 text-xs px-3 py-2 bg-[color:var(--surface-2)] text-[color:var(--text-default)] rounded-md hover:bg-[color:var(--surface-2)]/80 disabled:opacity-40 disabled:cursor-not-allowed border border-[color:var(--border-subtle)] transition-colors"
          >
            <FaUndo /> Revert
          </button>
          <button
            type="button"
            onClick={onSave}
            disabled={!dirty || busy}
            className="flex items-center gap-2 text-xs px-3 py-2 bg-[color:var(--surface-2)] text-[color:var(--text-default)] rounded-md hover:bg-[color:var(--surface-2)]/80 disabled:opacity-40 disabled:cursor-not-allowed border border-[color:var(--border-subtle)] transition-colors"
          >
            <FaSave /> Save to file
          </button>
          <button
            type="button"
            onClick={handleRegenerate}
            disabled={busy}
            className="flex items-center gap-2 text-xs px-3 py-2 rounded-md bg-[color:var(--accent)] text-[color:var(--on-accent)] hover:bg-[color:var(--accent-hover)] disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
          >
            <FaSync className={regenerating ? 'animate-spin' : ''} />
            {regenerating ? 'Regenerating…' : 'Save & Regenerate'}
          </button>
        </div>
      </div>
    </div>
  );
};

export default GuidanceModal;
