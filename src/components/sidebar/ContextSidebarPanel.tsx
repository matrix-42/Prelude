'use client';

/**
 * ContextSidebarPanel (Phase B5) — the "context mode" content the global
 * sidebar shows when a context is open. Structure per
 * docs/CONTEXT_SIDEBAR_DESIGN.md + user decisions:
 *   back row · identity card (WITH provenance: branch@commit, committed/
 *   generated dates, DIRTY, guidance quote) · generation strip · four
 *   action buttons EACH WITH ITS ICON (Configure=FaSync, Auto-update via
 *   AutoUpdateCard, Export=FaFileExport, Bound Skill=FaDownload) · Index
 *   header · the reskinned WikiTreeView.
 *
 * Purely presentational: every action calls a callback from the repo
 * page's registration (B3), so this component owns no repo/generation
 * state. Existing action test IDs are preserved on the moved controls.
 */
import { useState, type ReactNode } from 'react';
import Link from 'next/link';
import { FaChevronDown, FaChevronLeft, FaDownload, FaFileExport, FaSync, FaWrench } from 'react-icons/fa';

import { RelativeTime } from '@/components/jobs/RelativeTime';
import WikiTreeView from '@/components/WikiTreeView';
import { AutoUpdateCard, useAutoUpdateStatus } from '@/components/jobs/AutoUpdateCard';
import { useContexts } from '@/components/ContextsProvider';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import type { ContextSidebarRegistration } from '@/components/sidebar/ContextSidebarProvider';

// Identity-card shared bits. DIRTY keeps the danger pill it always had,
// kept inline inside the mono COMMIT value.
const dirtyCls =
  'ml-1.5 inline-block rounded-full bg-[color:var(--danger-soft)] px-1.5 align-middle font-sans text-[10px] font-semibold tracking-wide text-[color:var(--danger-fg)]';

/**
 * One key/value line of the identity card, laid out by the parent's
 * two-column grid (a <dt>/<dd> pair, so the card is a real description
 * list). Keys are 10px mono uppercase muted; values 12.5px default ink.
 */
function IdRow({
  label,
  mono,
  clamp,
  title,
  accent,
  children,
}: {
  label: string;
  mono?: boolean;
  clamp?: boolean;
  title?: string;
  accent?: boolean;
  children: ReactNode;
}) {
  return (
    <>
      <dt
        className={
          'font-mono text-[10px] uppercase leading-[1.45] tracking-[0.06em] ' +
          (accent ? 'text-[color:var(--accent-fg)]' : 'text-[color:var(--text-muted)]')
        }
      >
        {label}
      </dt>
      <dd
        title={title}
        className={
          'min-w-0 text-[12.5px] leading-[1.45] ' +
          (accent ? 'text-[color:var(--accent-fg)]' : 'text-[color:var(--text-default)]') +
          (mono ? ' font-mono' : '') +
          (clamp ? ' truncate' : '')
        }
      >
        {children}
      </dd>
    </>
  );
}

export default function ContextSidebarPanel({
  reg,
  onBack,
  getPageHref,
}: {
  reg: ContextSidebarRegistration;
  onBack: () => void;
  getPageHref: (pageId: string) => string;
}) {
  const pageCount = reg.wikiStructure?.pages.length ?? 0;

  // The "Update" button toggles an inline schedule drawer directly below the
  // action row (the AutoUpdateCard in its controlled/drawer mode).
  const [updateOpen, setUpdateOpen] = useState(false);

  // Status-coloured Update icon (owner requirement, like the old clock):
  // green = schedule enabled, muted = off/paused, red = last run failed.
  // Only the icon is tinted — the label keeps the normal button ink.
  // '__none__' matches nothing when the context has no repoKey (hooks must
  // run unconditionally); the button doesn't render in that case anyway.
  const updateStatus = useAutoUpdateStatus(reg.repoKey ?? '__none__');

  // Identity-card data. pages come from the registration's wiki structure;
  // module/FAQ counts are NOT on the registration — they live on the
  // onboarded-context listing (useContexts), matched by canonical repo_key.
  // No match (fresh generation before the list refreshes) → those rows omit.
  const { contexts } = useContexts();
  const listedCtx = reg.repoKey
    ? contexts.find((c) => c.id === reg.repoKey)
    : undefined;
  const moduleCount = listedCtx?.module_count ?? null;
  const faqCount = listedCtx?.faq_count ?? null;

  const git = reg.git;
  const commitShort = git?.commit_short ?? git?.commit_sha?.slice(0, 10) ?? null;
  // Identity row prefers reg.branch (it participates in the canonical context
  // key); git.branch is only provenance (codex, 2026-07-14).
  const branchRow = reg.branch?.trim() || git?.branch?.trim() || null;
  const subfolder = (reg.subfolder ?? '').trim();
  // BUILT collapses "<generated> · N pages · M modules" — each segment is
  // dropped when its datum is absent (modules only when there is >1).
  const builtSegs: ReactNode[] = [];
  if (git?.generated_at) builtSegs.push(<RelativeTime iso={git.generated_at} />);
  if (pageCount) builtSegs.push(`${pageCount} pages`);
  if (moduleCount != null && moduleCount > 1) builtSegs.push(`${moduleCount} modules`);

  // Shared look for the four action buttons: 30px tall, 12px/550, 8px radii,
  // equal width in the flex row. No dark outlines — a subtle border only
  // (the primary Skill button drops the border for the accent fill).
  const actionBtn =
    'flex h-[30px] flex-1 items-center justify-center gap-[5px] rounded-lg text-[12px] [font-weight:550] transition-colors';
  const secondaryBtn = `${actionBtn} border border-[color:var(--border-default)] bg-[color:var(--control-secondary-bg)] text-[color:var(--text-default)] hover:bg-[color:var(--control-secondary-bg-hover)]`;
  // U57: Bound Skill primary — the old "Download Skill" FAB's exact hover:
  // accent purple at rest, coral --highlight on hover (user: "一模一样的颜色").
  const primaryBtn = `${actionBtn} bg-[color:var(--accent)] text-[color:var(--on-accent)] hover:bg-[color:var(--highlight)]`;
  // U48 (user): the WHOLE Update button reflects the schedule status —
  // tinted wash + ink like the sidebar cards' pills (icon keeps the ink).
  // Built as a complete class set (never appended over secondaryBtn: the
  // conflicting bg-*/text-* utilities resolve by stylesheet order, which
  // silently drops the tint — measured, not guessed).
  const updateBtn =
    updateStatus === 'failed'
      ? `${actionBtn} border border-[color:var(--danger-soft)] bg-[color:var(--danger-soft)] text-[color:var(--danger-fg)] hover:brightness-[0.97]`
      : updateStatus === 'on'
        ? `${actionBtn} border border-[color:var(--success-soft)] bg-[color:var(--success-soft)] text-[color:var(--success-fg)] hover:brightness-[0.97]`
        : secondaryBtn;

  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="context-panel">
      {/* Back to the full context list — a REAL LINK to the default home
          (U14a, codex: the right pane must reset too; open-in-new-tab works)
          + prominent control styling (user: the 12px muted row was too easy
          to miss). onBack still flips the sidebar to list mode. */}
      <Link
        href="/"
        onClick={(e) => {
          // U14L-007: a modifier/middle click opens Home in ANOTHER tab —
          // the current tab must keep its context-mode sidebar untouched.
          if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
          onBack();
        }}
        data-testid="context-back"
        className="mx-1 mb-2 flex h-12 items-center gap-2.5 rounded-lg px-3 text-[15px] font-semibold text-[color:var(--text-strong)] transition-colors duration-150 ease-[cubic-bezier(.2,0,0,1)] hover:bg-[color:var(--surface-hover)] active:bg-[color:var(--surface-active)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--focus-ring)]/50"
      >
        {/* U37: bigger GHOST control — no frame, no white fill; strong ink
            (owner: that corner already carries enough purple), hover darken. */}
        <FaChevronLeft className="text-[13px]" />
        All contexts
      </Link>

      {/* Identity card (variant C): purple title with the subfolder trailing it
          (slash-separated, muted — U66/A), branch as a frameless BRANCH row in
          the grid below (U66/B1); no white chips. */}
      <div className="mx-2 mb-2 rounded-md border-l-2 border-[color:var(--accent-rail)] bg-[color:var(--surface-active)] px-2.5 py-2">
        {/* Title row. Semantic heading: golden/identity specs locate the wiki
            title by role, so this must stay an <h2> (B6). The subfolder trails
            the title (it scopes which slice of the tree), not the branch. */}
        <div className="flex min-w-0 items-baseline gap-1.5">
          <h2
            className="min-w-0 truncate text-[18px] leading-tight [font-weight:680] text-[color:var(--accent-fg)]"
            title={reg.name}
          >
            {reg.name}
          </h2>
          {subfolder ? (
            <span
              className="min-w-0 truncate text-[18px] leading-tight [font-weight:450] text-[color:var(--accent-fg-soft)]"
              title={`${reg.name} / ${subfolder}`}
            >
              <span className="opacity-60 [font-weight:300]">/</span> {subfolder}
            </span>
          ) : null}
        </div>

        {/* Key/value grid: keys in the auto column, values in the 1fr column.
            Rows whose datum is absent are omitted entirely (no empty cells). */}
        <dl className="mt-2 grid grid-cols-[auto_1fr] items-baseline gap-x-3 gap-y-[3px]">
          {branchRow ? (
            <IdRow label="BRANCH" mono clamp accent title={branchRow}>
              {branchRow}
            </IdRow>
          ) : null}
          <IdRow label="REPO" mono clamp title={`${reg.repoType} · ${reg.owner}/${reg.repo}`}>
            {reg.repoType} · {reg.owner}/{reg.repo}
          </IdRow>
          {git && commitShort ? (
            <IdRow label="COMMIT" mono>
              {commitShort}
              {git.commit_date ? <> · <RelativeTime iso={git.commit_date} /></> : null}
              {git.dirty ? <span className={dirtyCls}>DIRTY</span> : null}
            </IdRow>
          ) : null}
          {git?.commit_subject ? (
            <IdRow label="MESSAGE" clamp title={git.commit_subject}>
              {git.commit_subject}
            </IdRow>
          ) : null}
          {git?.commit_author ? (
            <IdRow label="AUTHOR" clamp title={git.commit_author}>
              {git.commit_author}
            </IdRow>
          ) : null}
          {builtSegs.length ? (
            <IdRow label="BUILT" mono>
              {builtSegs.map((seg, i) => (
                <span key={i}>
                  {i > 0 ? ' · ' : ''}
                  {seg}
                </span>
              ))}
            </IdRow>
          ) : null}
          {faqCount ? (
            <IdRow label="FAQS" mono>
              {faqCount} published
            </IdRow>
          ) : null}
        </dl>

        {reg.guidanceQuote ? (
          <div
            className="mt-1 truncate font-mono text-[11px] italic text-[color:var(--text-muted)]"
            title={reg.guidanceQuote}
          >
            “{reg.guidanceQuote}”
          </div>
        ) : null}
      </div>

      {/* Token-health warning (migrated from the page column, B6). */}
      {reg.tokenWarning ? (
        <div
          data-testid="token-expiry-banner"
          data-tier={reg.tokenWarning.state === 'expiring' ? 'warning' : 'danger'}
          className={
            'mx-2 mb-2 rounded-md px-2.5 py-1.5 text-[11px] ' +
            (reg.tokenWarning.state === 'expiring'
              ? 'bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)]'
              : 'bg-[color:var(--danger-soft)] text-[color:var(--danger-fg)]')
          }
        >
          {/* Wording preserved verbatim from the pre-B6 page banner so the
              token_expiry contracts stay faithful; only the color moved to
              semantic tokens (asserted via data-tier, not a literal class). */}
          <p className="mb-1">
            {reg.tokenWarning.state === 'auth_failing'
              ? 'Git updates are failing with authentication errors — the stored token is likely expired or revoked.'
              : reg.tokenWarning.state === 'expired'
                ? `Git access token expired ${reg.tokenWarning.expiresAt} — updates will fail until it is replaced.`
                : `Git access token expires ${reg.tokenWarning.expiresAt}${
                    reg.tokenWarning.daysLeft != null
                      ? ` (${reg.tokenWarning.daysLeft} day${reg.tokenWarning.daysLeft === 1 ? '' : 's'} left)`
                      : ''
                  }.`}
          </p>
          {reg.onUpdateToken ? (
            <button
              type="button"
              data-testid="token-expiry-banner-update"
              onClick={reg.onUpdateToken}
              className="font-medium underline hover:opacity-80"
            >
              Update token
            </button>
          ) : null}
        </div>
      ) : null}

      {/* Generation strip — only while a job is active or errored. */}
      {reg.generation?.active ? (
        <div
          role="status"
          aria-live="polite"
          className="mx-2 mb-2 rounded-md bg-[color:var(--info-soft)] px-2.5 py-1.5 text-[11px] text-[color:var(--info-fg)]"
        >
          {reg.generation.phase ??
            (reg.generation.pagesTotal
              ? `Generating… ${reg.generation.pagesDone ?? 0}/${reg.generation.pagesTotal} pages`
              : 'Generating…')}
        </div>
      ) : reg.generation?.error ? (
        <div
          role="alert"
          className="mx-2 mb-2 flex items-center justify-between gap-2 rounded-md bg-[color:var(--danger-soft)] px-2.5 py-1.5 text-[11px] text-[color:var(--danger-fg)]"
        >
          <span className="truncate" title={reg.generation.error}>
            {reg.generation.error}
          </span>
          {reg.onRetry ? (
            <button type="button" onClick={reg.onRetry} className="shrink-0 underline">
              Retry
            </button>
          ) : null}
        </div>
      ) : null}

      {/* One compact action row — four equal-width buttons, each with an icon
          + short label and a hover tooltip carrying its full name. Skill is
          the single accent-filled primary (the context's product). The Update
          button toggles the inline schedule drawer rendered directly below. */}
      <div className="mx-2 mb-2">
        <div className="flex gap-1.5">
          {reg.canConfigure && (
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  onClick={reg.onConfigure}
                  data-testid="generation-modal-button"
                  aria-label="Context Configuration"
                  className={secondaryBtn}
                >
                  <FaWrench className="text-[11px]" />
                  Config
                </button>
              </TooltipTrigger>
              <TooltipContent>Context Configuration</TooltipContent>
            </Tooltip>
          )}
          {reg.canAutoUpdate && reg.repoKey && (
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  data-testid="auto-update-toggle"
                  aria-label="Auto-update schedule"
                  aria-expanded={updateOpen}
                  aria-controls={`auto-update-panel-${reg.repoKey}`}
                  onClick={() => setUpdateOpen((v) => !v)}
                  className={updateBtn}
                >
                  <FaSync className="text-[11px]" />
                  Update
                  <FaChevronDown
                    className={`text-[9px] transition-transform ${updateOpen ? 'rotate-180' : ''}`}
                  />
                </button>
              </TooltipTrigger>
              <TooltipContent>Auto-update schedule</TooltipContent>
            </Tooltip>
          )}
          {reg.canExport && reg.exportHref && (
            <Tooltip>
              <TooltipTrigger asChild>
                <a
                  href={reg.exportHref}
                  download
                  aria-label="Export Markdown"
                  className={secondaryBtn}
                >
                  <FaFileExport className="text-[11px]" />
                  Export
                </a>
              </TooltipTrigger>
              <TooltipContent>Export Markdown</TooltipContent>
            </Tooltip>
          )}
          {reg.canDownloadSkill && (
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  onClick={reg.onDownloadSkill}
                  aria-label="Download Bound Skill"
                  className={primaryBtn}
                >
                  {/* U57: match the Generic Skill button's download icon. */}
                  <FaDownload className="text-[11px]" />
                  Skill
                </button>
              </TooltipTrigger>
              <TooltipContent>Download Bound Skill</TooltipContent>
            </Tooltip>
          )}
        </div>

        {/* Inline auto-update drawer — the AutoUpdateCard in controlled mode
            renders its schedule status + actions here when Update is open.
            Step S: mounted whenever auto-update is available (even collapsed)
            so its schedule query stays warm; disabled while a full
            regeneration owns this scope. */}
        {reg.canAutoUpdate && reg.repoKey ? (
          <AutoUpdateCard
            repoKey={reg.repoKey}
            open={updateOpen}
            disabled={!!reg.generation?.active}
          />
        ) : null}
      </div>

      {/* Index + the reskinned tree, owning the remaining height. */}
      <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-2">
        <div className="px-1 pb-1 font-mono text-[10px] uppercase tracking-[0.12em] text-[color:var(--text-muted)]">
          Index{pageCount ? ` · ${pageCount} pages` : ''}
        </div>
        {reg.wikiStructure ? (
          <WikiTreeView
            wikiStructure={reg.wikiStructure}
            currentPageId={reg.currentPageId}
            onPageSelect={reg.onSelectPage}
            getPageHref={getPageHref}
          />
        ) : (
          <div className="px-2 py-1 text-[11px] text-[color:var(--text-muted)]">
            No pages yet — Configure Context to generate.
          </div>
        )}
      </div>
    </div>
  );
}
