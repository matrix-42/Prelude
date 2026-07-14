'use client';

/**
 * /contexts — the canonical context-management page (Phase A skeleton).
 * Decided IA (user, 2026-07-12): this NEW route replaces the rich-card
 * home grid and /wiki/projects as the one place to browse and manage
 * onboarded contexts. Dense rows, new tokens only — no washi classes,
 * no raw gray-*. The full management feature set (filters, bulk ops,
 * richer metadata) lands in Phase B.
 */
import Link from 'next/link';
import { useState } from 'react';
import { LuChevronRight, LuTrash2, LuPlus } from 'react-icons/lu';

import { useContexts } from '@/components/ContextsProvider';
import {
  type ProjectContext,
  contextHref,
  contextKey,
  contextScopeLine,
  normalizeSubfolder,
} from '@/lib/contexts';
import { bootstrapKey, evictBootstrap } from '@/lib/wikiBootstrapCache';

/** submittedAt is a millisecond epoch (verified against the live API). */
function timeAgo(ms?: number): string | null {
  if (!ms) return null;
  const h = Math.round((Date.now() - ms) / 3_600_000);
  if (h < 1) return 'just now';
  if (h < 24) return `${h}h ago`;
  const d = Math.round(h / 24);
  if (d < 30) return `${d}d ago`;
  return `${Math.round(d / 30)}mo ago`;
}

export default function ContextsPage() {
  const { contexts, isLoading, error, deleteContext } = useContexts();
  const [filter, setFilter] = useState('');
  const [deleteError, setDeleteError] = useState<string | null>(null);

  const visible = filter.trim()
    ? contexts.filter((c) =>
        `${c.owner}/${c.repo} ${c.name} ${contextScopeLine(c)}`
          .toLowerCase()
          .includes(filter.trim().toLowerCase()),
      )
    : contexts;

  async function onDelete(ctx: ProjectContext) {
    // U16 (codex round-1 §4): duplicate repo/branch/subfolder contexts exist —
    // the confirmation must name the FULL identity, not just owner/repo.
    const scopeBits = [ctx.branch, normalizeSubfolder(ctx.subfolder)]
      .filter(Boolean).join(' · ');
    if (!confirm(
      `Delete the context for ${ctx.owner}/${ctx.repo}` +
      `${scopeBits ? ` (${scopeBits})` : ''}?`,
    )) return;
    setDeleteError(null);
    // U20-9 P2: tombstone the deleted context's cached bootstrap snapshot.
    evictBootstrap(bootstrapKey({
      owner: ctx.owner, repo: ctx.repo, repo_type: ctx.repo_type,
      language: ctx.language, branch: ctx.branch,
      subfolder: normalizeSubfolder(ctx.subfolder) || null,
    }));
    const err = await deleteContext(ctx);
    if (err) setDeleteError(err);
  }

  return (
    /* U14d: the inset pane is overflow-hidden — this route owns its scroll;
       min-h-svh removed (codex: it exceeds the inset's height once the 1rem
       vertical margins exist). */
    <div className="min-h-0 flex-1 overflow-y-auto">
    <div
      className="mx-auto w-full max-w-[1200px] px-6 py-6"
      style={{
        background: 'var(--canvas)',
        color: 'var(--text-default)',
        fontFamily: 'var(--font-ui)',
      }}
      data-testid="contexts-page"
    >
      <header className="mb-5 flex items-center gap-3">
        <h1 className="text-[22px] font-semibold" style={{ color: 'var(--text-strong)' }}>
          Contexts
        </h1>
        <span className="text-sm" style={{ color: 'var(--text-muted)' }}>
          {isLoading ? 'loading…' : `${contexts.length} onboarded`}
        </span>
        <span className="flex-1" />
        {/* U17: Home owns onboarding (form always open) — Add goes home. */}
        <Link
          href="/"
          className="inline-flex h-9 items-center gap-1.5 rounded-lg px-3 text-sm font-medium transition-colors hover:bg-[color:var(--accent-hover)]"
          style={{ background: 'var(--accent)', color: 'var(--on-accent)' }}
          data-testid="contexts-add"
        >
          <LuPlus />
          Add new context
        </Link>
      </header>

      <input
        placeholder="Filter by name, owner, branch, subfolder…"
        value={filter}
        onChange={(e) => setFilter(e.target.value)}
        className="mb-4 h-9 w-full max-w-md rounded-lg px-3 text-sm outline-none"
        style={{
          background: 'var(--surface-1)',
          border: '1px solid var(--border-default)',
          color: 'var(--text-default)',
        }}
        data-testid="contexts-filter"
      />

      {error && (
        <div
          className="mb-4 rounded-lg px-3 py-2 text-sm"
          style={{ background: 'var(--danger-soft)', color: 'var(--danger-fg)' }}
        >
          Could not load contexts: {error}
        </div>
      )}
      {deleteError && (
        <div
          className="mb-4 rounded-lg px-3 py-2 text-sm"
          style={{ background: 'var(--danger-soft)', color: 'var(--danger-fg)' }}
          data-testid="contexts-delete-error"
        >
          {deleteError}
        </div>
      )}

      <div
        className="overflow-hidden rounded-lg"
        style={{ background: 'var(--surface-1)', border: '1px solid var(--border-subtle)' }}
      >
        <div
          className="grid grid-cols-[1fr_180px_140px_100px] items-center gap-2 px-4 py-2 text-[11px] tracking-wide"
          style={{
            background: 'var(--surface-2)',
            color: 'var(--text-muted)',
            borderBottom: '1px solid var(--border-subtle)',
          }}
        >
          <span>CONTEXT</span>
          <span>CONTENT</span>
          <span>UPDATED</span>
          <span className="text-right">ACTIONS</span>
        </div>

        {isLoading ? (
          <div className="px-4 py-6 text-sm" style={{ color: 'var(--text-muted)' }}>
            Loading contexts…
          </div>
        ) : visible.length === 0 ? (
          <div className="px-4 py-6 text-sm" style={{ color: 'var(--text-muted)' }}>
            {filter ? 'No contexts match this filter.' : 'No contexts yet — add one to get started.'}
          </div>
        ) : (
          visible.map((c) => {
            const scope = contextScopeLine(c);
            const wiki = [
              c.page_count ? `${c.page_count} pages` : null,
              (c.module_count ?? 0) > 1 ? `${c.module_count} modules` : null,
              c.faq_count ? `${c.faq_count} FAQs` : null,
            ]
              .filter(Boolean)
              .join(' · ');
            return (
              <div
                key={c.id || contextKey(c)}
                /* U9a: hover dynamics like the old cards. */
                className="group grid grid-cols-[1fr_180px_140px_100px] items-center gap-2 px-4 py-2.5 text-sm transition-all duration-200 hover:bg-[color:var(--surface-hover)] hover:shadow-[var(--shadow-raised)]"
                style={{ borderBottom: '1px solid var(--border-subtle)' }}
                data-testid="contexts-row"
              >
                <span className="flex min-w-0 flex-col">
                  <Link
                    href={contextHref(c)}
                    className="truncate font-medium hover:underline"
                    style={{ color: 'var(--text-strong)' }}
                  >
                    {c.owner}/{c.repo}
                  </Link>
                  <span
                    className="truncate text-[11px]"
                    style={{ fontFamily: 'var(--font-code)', color: 'var(--text-muted)' }}
                  >
                    {[c.repo_type, scope].filter(Boolean).join(' · ')}
                  </span>
                </span>
                <span className="truncate text-xs" style={{ color: 'var(--text-muted)' }}>
                  {wiki || '—'}
                </span>
                <span className="text-xs" style={{ color: 'var(--text-muted)' }}>
                  {timeAgo(c.submittedAt) ?? '—'}
                </span>
                <span className="flex items-center justify-end gap-1">
                  {/* U16: open = quiet chevron (external-link icon wrongly
                      suggested leaving the app); delete = hover-revealed so
                      destruction never outshouts navigation. */}
                  <Link
                    href={contextHref(c)}
                    aria-label={`Open ${c.owner}/${c.repo}`}
                    className="rounded-md p-1.5 transition-colors hover:bg-(--surface-hover)"
                    style={{ color: 'var(--accent-fg)' }}
                  >
                    <LuChevronRight className="size-4" />
                  </Link>
                  <button
                    type="button"
                    aria-label={`Delete ${c.owner}/${c.repo}`}
                    onClick={() => onDelete(c)}
                    className="rounded-md p-1.5 opacity-0 transition-[opacity,background-color] duration-150 group-hover:opacity-100 focus-visible:opacity-100 hover:bg-(--danger-soft)"
                    style={{ color: 'var(--danger-fg)' }}
                    data-testid="contexts-delete"
                  >
                    <LuTrash2 className="size-4" />
                  </button>
                </span>
              </div>
            );
          })
        )}
      </div>
    </div>
    </div>
  );
}
