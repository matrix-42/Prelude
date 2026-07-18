'use client';

/**
 * AppSidebar — Prelude's global left sidebar (Phase A, nav parity).
 * Structure per the locked IA: fixed header (wordmark + Add new context +
 * upper navigation), scrollable Contexts middle region, pinned footer
 * (Skills / Settings — wired in Phase A6).
 *
 * Composition pattern adapted from vercel/ai-chatbot components/chat/
 * app-sidebar.tsx (Apache-2.0); content and identity logic are Prelude's.
 */
import { useEffect, useState } from 'react';
import Link from 'next/link';
import { usePathname, useSearchParams } from 'next/navigation';
import {
  FaBitbucket,
  FaBookOpen,
  FaFolder,
  FaGitAlt,
  FaGithub,
  FaGitlab,
} from 'react-icons/fa';
import { LuPlus } from 'react-icons/lu';

import { platformOf } from '@/lib/platform';
import { RelativeTime } from '@/components/jobs/RelativeTime';
import { formatCadence } from '@/components/ProcessedProjects';
import type { ProjectContext } from '@/lib/contexts';

import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarMenuSkeleton,
  SidebarSeparator,
} from '@/components/ui/sidebar';
import { SettingsMenu } from '@/components/SettingsMenu';
import { GenericSkillModal } from '@/components/GenericSkillModal';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { LuDownload } from 'react-icons/lu';
import { useContexts } from '@/components/ContextsProvider';
import { useContextSidebar } from '@/components/sidebar/ContextSidebarProvider';
import ContextSidebarPanel from '@/components/sidebar/ContextSidebarPanel';
import { contextHref, contextKey, deriveUrlContextKey, normalizeSubfolder } from '@/lib/contexts';
import { bootstrapKey, idlePrefetchBootstraps } from '@/lib/wikiBootstrapCache';
import { UPPER_NAV } from '@/lib/routes';

/**
 * B5/B6 coupling gate. The context-mode panel (built + screenshot-verified
 * in B5) duplicates the repo page's action controls (generation-modal-
 * button, auto-update-*, Download Bound Skill) while the page's own second
 * column still exists — two copies break Playwright strict-mode selectors
 * and the count-zero contract. So the panel stays INERT until B6 removes
 * that column and migrates the canonical testids onto the panel. Flip to
 * true as the first step of B6.
 */
const CONTEXT_MODE_ENABLED = true;

/** Old top-nav testid names are kept so golden flows stay green. */
const NAV_TESTID: Record<string, string> = {
  statistics: 'top-nav-stats',
  activity: 'top-nav-activity',
  schedules: 'top-nav-schedules',
};

/** Platform icon, mirroring the old card's chip. */
function PlatformIcon({ repoType }: { repoType: string }) {
  const t = repoType.toLowerCase();
  if (t === 'github') return <FaGithub className="size-3 shrink-0" />;
  if (t === 'gitlab') return <FaGitlab className="size-3 shrink-0" />;
  if (t === 'bitbucket') return <FaBitbucket className="size-3 shrink-0" />;
  if (t === 'local') return <FaFolder className="size-3 shrink-0" />;
  return <FaGitAlt className="size-3 shrink-0" />;
}

/** A12→U16→U20-5: the RICH card is back by user decision ("之前的那个卡片
 *  页里面有什么,那些信息都要放进去"): purple repo name + purple provider
 *  mark, identity scope, commit provenance, stats, auto-update and token
 *  state — the sidebar is the fleet's at-a-glance board again. */
function ContextRowBody({ c }: { c: ProjectContext }) {
  const stats = [
    c.page_count
      ? `${c.page_count} ${c.page_count === 1 ? 'page' : 'pages'}`
      : null,
    (c.module_count ?? 0) > 1 ? `${c.module_count} modules` : null,
    c.faq_count ? `${c.faq_count} FAQs` : null,
  ].filter(Boolean);

  const au = c.auto_update;
  const failed = au?.last_run_status === 'failed';
  const on = !!au?.enabled;
  const cad = formatCadence(au?.cron);
  const autoLabel = failed
    ? 'Auto: FAILED'
    : on
      ? `Auto: ON${cad ? ` · ${cad}` : ''}`
      : 'Auto: OFF';
  const tokenBad =
    c.token_state === 'expired' ||
    c.token_state === 'expiring' ||
    c.token_state === 'auth_failing';
  const tokenLabel =
    c.token_state === 'auth_failing'
      ? 'Token auth failing'
      : c.token_state === 'expired'
        ? 'Token expired'
        : c.token_days_left != null
          ? `Token expires in ${c.token_days_left}d`
          : 'Token expiring soon';

  return (
    <span className="flex min-w-0 flex-1 flex-col gap-1">
      {/* U8+U20-5: repo name leads, PURPLE and larger; provider mark purple;
          language chip right-aligned. */}
      {/* U22: no language chip — everything is English; showing "en"
          everywhere was noise. */}
      <span className="flex min-w-0 items-center gap-1.5 text-[color:var(--accent-fg)]">
        <PlatformIcon repoType={platformOf(c.repo_type, c.repo_url).key} />
        <span className="truncate text-[16px] leading-6 font-semibold">
          {c.repo}
        </span>
        {/* U66/U67: subfolder trails the repo NAME as one identity unit — same
            size as the name, softened accent (not muted grey), name leads by weight. */}
        {(c.subfolder ?? '').trim() ? (
          <span className="min-w-0 truncate text-[16px] leading-6 [font-weight:450] text-[color:var(--accent-fg-soft)]">
            <span className="opacity-60 [font-weight:300]">/</span> {(c.subfolder ?? '').trim()}
          </span>
        ) : null}
      </span>
      {/* Scope line — branch alone now distinguishes same-repo contexts. */}
      <span className="flex min-w-0 items-center gap-1.5">
        {c.branch ? (
          <span className="truncate text-[13px] font-medium text-[color:var(--text-default)]">
            {c.branch}
          </span>
        ) : null}
        {/* Generating and DIRTY are INDEPENDENT facts and can coexist
            (branch risk review M2): a dirty checkout that starts a regen
            must not lose its safety warning while the badge shows progress. */}
        {c.generating ? (
          /* Live-generation badge (user request 2026-07-18): a card whose
             wiki is still being generated must say so at a glance. Pulsing
             dot + accent tint while running; warning tint when the job is
             rate-limit paused (it auto-resumes — not an error). */
          <span
            data-testid="card-generating-badge"
            className={`ml-auto flex shrink-0 items-center gap-1 rounded-full px-1.5 text-[10px] font-semibold tracking-wide ${
              c.generating_paused
                ? 'bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)]'
                : 'bg-[color:var(--accent-soft)] text-[color:var(--accent-fg)]'
            }`}
          >
            <span aria-hidden className="h-1.5 w-1.5 animate-pulse rounded-full bg-current" />
            {c.generating_paused
              ? 'Generating · paused (rate limit)'
              : `Generating${c.generating_pages ? ` · ${c.generating_pages} pages` : ''}`}
          </span>
        ) : null}
        {c.git?.dirty ? (
          <span className={`${c.generating ? '' : 'ml-auto '}shrink-0 rounded-full bg-[color:var(--danger-soft)] px-1.5 text-[10px] font-semibold tracking-wide text-[color:var(--danger-fg)]`}>
            DIRTY
          </span>
        ) : null}
      </span>
      {/* Provenance — commit + freshness. */}
      {c.git?.commit_short ? (
        <span className="truncate font-mono text-[12px] text-muted-foreground">
          @ {c.git.commit_short}
          {c.git.commit_date ? <> · <RelativeTime iso={c.git.commit_date} /></> : null}
        </span>
      ) : null}
      {/* U26: page freshness — last generation / stale-scan time. Commit
          subject + author live in the context panel, not the list card. */}
      {c.git?.generated_at ? (
        <span className="truncate font-mono text-[12px] text-muted-foreground">
          generated <RelativeTime iso={c.git.generated_at} />
        </span>
      ) : null}
      {stats.length > 0 && (
        <span className="truncate font-mono text-[12px] text-muted-foreground">
          {stats.join(' · ')}
        </span>
      )}
      {/* U23 "多彩一点": status PILLS like the old design — dot + tinted
          fill; Auto ON glows green, FAILED red, OFF stays quiet. */}
      <span className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px]">
        <span className={`flex w-fit items-center gap-1.5 rounded-full px-2 py-0.5 ${
          failed
            ? 'bg-[color:var(--danger-soft)] text-[color:var(--danger-fg)]'
            : on
              ? 'bg-[color:var(--success-soft)] text-[color:var(--success-fg)]'
              : 'bg-[color:var(--surface-2)] text-[color:var(--text-muted)]'
        }`}>
          <span className={`size-1.5 shrink-0 rounded-full ${
            failed ? 'bg-[color:var(--danger)]' : on ? 'bg-[color:var(--success)]' : 'bg-[color:var(--border-strong)]'
          }`} />
          {autoLabel}
        </span>
        {tokenBad && (
          <span className={`w-fit rounded-full px-2 py-0.5 ${
            c.token_state === 'expiring'
              ? 'bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)]'
              : 'bg-[color:var(--danger-soft)] text-[color:var(--danger-fg)]'
          }`}>
            {tokenLabel}
          </span>
        )}
      </span>
    </span>
  );
}

export default function AppSidebar() {
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const { contexts, isLoading, error } = useContexts();
  const { registration, view, setView } = useContextSidebar();
  const [skillModalOpen, setSkillModalOpen] = useState(false);
  // U20-9 P2 (user: "统一提前 load"): once the context list is known, idle-
  // prefetch the 6 most-recent contexts' bootstrap payloads (20-90KB each,
  // concurrency 2) so the FIRST click into any of them renders instantly.
  useEffect(() => {
    if (!contexts.length) return;
    const recent = [...contexts]
      .sort((a, b) => (b.submittedAt ?? 0) - (a.submittedAt ?? 0))
      .slice(0, 6);
    idlePrefetchBootstraps(recent.map((c) => bootstrapKey({
      owner: c.owner, repo: c.repo, repo_type: c.repo_type,
      language: c.language, branch: c.branch,
      subfolder: normalizeSubfolder(c.subfolder) || null,
    })));
  }, [contexts]);

  // CR-001: the panel must match the URL's FULL identity (repo_type, owner,
  // repo, language, branch, subfolder), not just the owner/repo pathname —
  // otherwise a query-only hop between sibling contexts shows the previous
  // registration until the page effects catch up. Compare the URL-derived
  // contextKey against the registration's own key.
  const urlContextKey =
    registration &&
    (pathname === `/${registration.owner}/${registration.repo}` ||
      pathname.startsWith(`/${registration.owner}/${registration.repo}/`))
      ? deriveUrlContextKey(
          registration.owner,
          registration.repo,
          new URLSearchParams(searchParams?.toString() ?? ''),
        )
      : null;
  const identityMatches =
    !!registration && urlContextKey === registration.contextKey;
  const showContextPanel =
    CONTEXT_MODE_ENABLED && view === 'context' && identityMatches;

  const contextGetPageHref = (pageId: string) => {
    const sp = new URLSearchParams(searchParams?.toString() ?? '');
    sp.set('page', pageId);
    return `${pathname}?${sp.toString()}`;
  };

  // CR-004 + CR-202: a context's identity is (repo_type, owner, repo,
  // language, branch, subfolder) — matching on pathname alone would light
  // up every sibling branch/subfolder/type/language row.
  const urlBranch = (searchParams.get('branch') ?? '').trim();
  // U14L-009: normalize both sides — an alias URL (?subfolder=./x//y/) must
  // still highlight its canonical context card.
  const urlSubfolder = normalizeSubfolder(searchParams.get('subfolder'));
  const urlType = (searchParams.get('type') ?? '').trim();
  const urlLanguage = (searchParams.get('language') ?? '').trim();
  const isActiveContext = (c: ProjectContext): boolean => {
    if (
      pathname !== `/${c.owner}/${c.repo}` &&
      !pathname.startsWith(`/${c.owner}/${c.repo}/`)
    ) {
      return false;
    }
    // Dimensions named in the URL must match; omitted ones stay tolerant
    // (pre-branch canonical URLs remain valid).
    const branchOk = urlBranch ? urlBranch === (c.branch ?? '').trim() : true;
    const subOk = urlSubfolder === normalizeSubfolder(c.subfolder);
    const typeOk = urlType ? urlType === c.repo_type : true;
    const langOk = urlLanguage ? urlLanguage === c.language : true;
    return branchOk && subOk && typeOk && langOk;
  };

  const visible = contexts;

  return (
    /* U2/U3 (user, 2026-07-13): the sidebar is ALWAYS expanded — the collapse
       feature is removed entirely (collapsed rows compressed to broken partial
       letters, and context mode without the Index is useless). */
    <Sidebar collapsible="none" data-testid="app-sidebar">
      <SidebarHeader>
        {/* U20-6: mark + wordmark up ~25% (size-7→size-9 glyph box,
            15px→19px wordmark). White glyph = U15-4 proposal B. */}
        <div className="flex items-center gap-2.5 px-1 py-1">
          <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary">
            <FaBookOpen className="size-5 text-[color:var(--on-accent)]" />
          </span>
          <span className="flex-1 truncate font-mono text-[19px] font-semibold text-[color:var(--accent-fg)]">
            Prelude
          </span>
        </div>
        {/* U1 (user, 2026-07-13): in context mode the WHOLE sidebar belongs to
            the opened context — the Add button and the upper nav are squeezed
            out so the Index gets the space. "< All contexts" restores them. */}
        {!showContextPanel && (
          <>
            <SidebarMenu>
              <SidebarMenuItem>
                {/* U17: Home IS the onboarding surface (its form is always
                    open) — Add simply goes home. /new is deleted, no alias.
                    U37: ghost style — NO white fill ("不喜欢白底"), darkens
                    on hover like the nav rows. */}
                <SidebarMenuButton
                  asChild
                  tooltip="Add new context"
                  className="font-medium text-fg-default hover:bg-[color:var(--surface-hover)]"
                  data-testid="sidebar-add-context"
                >
                  <Link href="/">
                    <LuPlus className="text-[color:var(--accent-fg)]" />
                    <span>Add new context</span>
                  </Link>
                </SidebarMenuButton>
              </SidebarMenuItem>
            </SidebarMenu>
            <SidebarMenu data-testid="top-nav">
              {UPPER_NAV.map((d) => (
                <SidebarMenuItem key={d.key}>
                  <SidebarMenuButton
                    asChild
                    isActive={d.isActive(pathname)}
                    tooltip={d.label}
                    data-testid={NAV_TESTID[d.key]}
                  >
                    <Link href={d.href}>
                      <d.icon />
                      <span>{d.label}</span>
                    </Link>
                  </SidebarMenuButton>
                </SidebarMenuItem>
              ))}
            </SidebarMenu>
          </>
        )}
      </SidebarHeader>

      <SidebarContent>
        {showContextPanel && registration ? (
          /* B5: context mode — the opened context's panel replaces the
             list in the middle region. Hidden in the collapsed rail. */
          <div className="group-data-[collapsible=icon]:hidden flex min-h-0 flex-1 flex-col">
            <ContextSidebarPanel
              reg={registration}
              onBack={() => setView('list')}
              getPageHref={contextGetPageHref}
            />
          </div>
        ) : (
        <SidebarGroup>
          <SidebarGroupLabel className="font-mono">Contexts</SidebarGroupLabel>
          <SidebarGroupContent>
            {/* A11 (user, 2026-07-12): no search box — the contexts region
                is a plain scrolling list, like ChatGPT's history. */}
            <SidebarMenu data-testid="sidebar-context-list" className="gap-2">
              {isLoading ? (
                <>
                  <SidebarMenuSkeleton />
                  <SidebarMenuSkeleton />
                  <SidebarMenuSkeleton />
                </>
              ) : error ? (
                <div className="px-2 py-1 text-xs text-[color:var(--danger-fg)] group-data-[collapsible=icon]:hidden">
                  Could not load contexts. Retry from the page.
                </div>
              ) : visible.length === 0 ? (
                <div className="px-2 py-1 text-xs text-muted-foreground group-data-[collapsible=icon]:hidden">
                  No contexts yet — add one above.
                </div>
              ) : (
                visible.map((c) => {
                  const href = contextHref(c);
                  const active = isActiveContext(c);
                  return (
                    <SidebarMenuItem key={c.id || contextKey(c)}>
                      <SidebarMenuButton
                        asChild
                        isActive={active}
                        tooltip={`${c.owner}/${c.repo}`}
                        className={
                          /* U16→U41: BORDERLESS card (canvas fill, faint
                             shadow); hover = the OLD design's feel — slight
                             scale + deeper shadow (user: "像 3200 上一样").
                             Active = surface-active + 3px accent inset rail. */
                          /* U47 (user pick: 变体二): hover = scale + shadow +
                             FULL-HEIGHT accent rail on the left edge, bg
                             UNCHANGED. Active keeps rail + tinted bg, so the
                             two states stay distinguishable. */
                          'h-auto rounded-lg px-3 py-2 shadow-[var(--shadow-raised)] ' +
                          'transition-all duration-200 ' +
                          'hover:scale-[1.02] ' +
                          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sidebar-ring/50 ' +
                          (active
                            ? 'bg-[color:var(--surface-active)] shadow-[inset_3px_0_0_var(--accent-rail),var(--shadow-raised)]'
                            : 'bg-[color:var(--surface-card)] hover:bg-[color:var(--surface-card-hover)] hover:shadow-[inset_3px_0_0_var(--accent-rail),var(--shadow-card-hover)]')
                        }
                      >
                        <Link
                          href={href}
                          onClick={() => {
                            // Re-entering the active context switches the
                            // middle region back to its context panel.
                            if (active) setView('context');
                          }}
                        >
                          <ContextRowBody c={c} />
                        </Link>
                      </SidebarMenuButton>
                    </SidebarMenuItem>
                  );
                })
              )}
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
        )}
      </SidebarContent>

      {/* U6 (user, 2026-07-13): in context mode the footer goes too — the
          panel already offers "Bound Skill" (a footer Skills row is
          misleading there), and Settings isn't a context-level action. */}
      {!showContextPanel && (
        // U65 (user): pt-2 pb-3 gives the row more breathing room below so it
        // no longer hugs the bottom edge — top/bottom feel even.
        <SidebarFooter className="pt-2 pb-3">
          <SidebarSeparator className="mx-0" />
          {/* U62 (user, claude.ai footer pattern): ONE row — Settings is the
              main (labeled) control; the skill download is demoted to a
              compact icon button pinned to its right. Both are ~40px tall so
              the bottom-edge targets are comfortable to hit (Fitts).
              U65: pr-3 nudges the download in from the right edge (claude.ai
              insets it, rather than hugging the corner). */}
          <div className="flex items-center gap-1 pl-1 pr-3">
            <div className="min-w-0 flex-1">
              <SettingsMenu placement="sidebar" />
            </div>
            {/* U64: thin border (claude.ai footer pattern) + a proper styled
                tooltip (dark bg, white text, points UP with an arrow) instead
                of the tiny native title. */}
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  data-testid="sidebar-skills"
                  aria-label="Download the Prelude skill for your AI agents"
                  onClick={() => setSkillModalOpen(true)}
                  className="flex h-10 w-10 shrink-0 items-center justify-center rounded-md border border-[color:var(--border-default)] text-[color:var(--accent-fg)] transition-colors hover:border-[color:var(--highlight)] hover:bg-[color:var(--highlight)] hover:text-[color:var(--on-accent)]"
                >
                  {/* icon unchanged (LuDownload); same coral --highlight hover
                      as the Bound Skill button (user U57). */}
                  <LuDownload className="size-[18px]" />
                </button>
              </TooltipTrigger>
              <TooltipContent side="top">Download the Prelude skill</TooltipContent>
            </Tooltip>
          </div>
        </SidebarFooter>
      )}
      <GenericSkillModal open={skillModalOpen} onClose={() => setSkillModalOpen(false)} />
    </Sidebar>
  );
}
