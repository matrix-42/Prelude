'use client';

/**
 * / — Home (U16/U17/U21, 2026-07-13). SMALL and POSITIVE-ONLY by explicit
 * user decision. The ALWAYS-OPEN onboarding form is the centered focal
 * point; directly below it a two-column row pairs "Recent contexts" (left)
 * with a "Latest" list of good-news facts (right, non-clickable), and a
 * full-width "Recently-asked questions" block sits underneath. /new is
 * DELETED outright; every entry point goes to /, ?repo=<input> prefills.
 *
 * NO failures, warnings, or attention lists here — ever (user: "首页应该
 * 放正向的、positive 的、好看的东西"). Operational detail lives in
 * /activity, /schedules, /stats; management in /contexts.
 *
 * Data: /api/home/feed (ungated positive projection; fails open to empty)
 * + the shared contexts listing. Facts are never fabricated: unmappable or
 * unphrasable events are dropped, and the inventory truth ("N contexts · M
 * pages ready") always anchors the Latest list as its last row.
 */
import { Suspense, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import {
  FaBitbucket,
  FaBookOpen,
  FaFolder,
  FaGitAlt,
  FaGithub,
  FaGitlab,
} from 'react-icons/fa';

import AddContextForm from '@/components/onboarding/AddContextForm';
import { useContexts } from '@/components/ContextsProvider';
import { contextHref, type ProjectContext } from '@/lib/contexts';
import { platformOf } from '@/lib/platform';
import { RelativeTime } from '@/components/jobs/RelativeTime';

interface FeedItem {
  kind: string;
  repo_key: string | null;
  at: string | null;
  count: number | null;
}
interface FeedQuestion {
  repo_key: string;
  question: string;
  last_asked_at: string;
  page_id: string;
}
interface HomeFeed {
  news: FeedItem[];
  recent_questions: FeedQuestion[];
}

function PlatformIcon({ k }: { k: string }) {
  if (k === 'github') return <FaGithub className="size-3.5 shrink-0" aria-hidden />;
  if (k === 'gitlab') return <FaGitlab className="size-3.5 shrink-0" aria-hidden />;
  if (k === 'bitbucket') return <FaBitbucket className="size-3.5 shrink-0" aria-hidden />;
  if (k === 'local') return <FaFolder className="size-3.5 shrink-0" aria-hidden />;
  return <FaGitAlt className="size-3.5 shrink-0" aria-hidden />;
}

/** One Latest-list line of copy for a positive feed item. Returns null for
 *  items that cannot be phrased truthfully (e.g. an unknown context). */
function newsCopy(n: FeedItem, byKey: Map<string, ProjectContext>): string | null {
  const repo = n.repo_key ? byKey.get(n.repo_key)?.repo : undefined;
  switch (n.kind) {
    case 'context_refreshed':
      if (!repo) return null;
      // count === 0 is the no_change outcome — a check, not an update.
      if (n.count === 0) return `Prelude checked ${repo} · already current`;
      return `Prelude refreshed ${repo}${n.count ? ` · ${n.count} pages updated` : ''}`;
    case 'context_generated':
      if (!repo) return null;
      return `Prelude generated documentation for ${repo}${n.count ? ` · ${n.count} pages` : ''}`;
    case 'commits_incorporated':
      if (!repo) return null;
      return `${repo} incorporated ${n.count ?? 'new'} commit${n.count === 1 ? '' : 's'}`;
    case 'conflict_resolved':
      return repo ? `Prelude fixed a reported issue in ${repo}` : 'Prelude fixed a reported issue';
    case 'skill_downloaded':
      return repo ? `Prelude skill downloaded for ${repo}` : 'Prelude skill downloaded';
    default:
      return null;
  }
}

interface LatestItem { text: string; at: string | null }

/** Importance ranking for the Latest list: the newest event of each kind is
 *  taken first in this order, so every distinct good-news kind is represented
 *  before we backfill remaining slots with additional recent events. */
const LATEST_IMPORTANCE = [
  'conflict_resolved',
  'context_refreshed',
  'context_generated',
  'commits_incorporated',
  'skill_downloaded',
] as const;

/** Build the Latest list (codex spec, U21; U55/U56: no inventory row, cap 4):
 *  rank truthful candidate events by importance class, take the newest of EACH
 *  kind first, backfill remaining slots with the next most-recent events
 *  (deduping identical kind+repo pairs), render newest-first. Returns ≤4. */
function buildLatest(
  news: FeedItem[], byKey: Map<string, ProjectContext>,
): LatestItem[] {
  type Cand = { n: FeedItem; text: string };
  const candidates: Cand[] = news
    .map((n) => ({ n, text: newsCopy(n, byKey) }))
    .filter((c): c is Cand => !!c.text);

  const pairKey = (n: FeedItem) => `${n.kind}::${n.repo_key ?? ''}`;
  const newer = (a: FeedItem, b: FeedItem) => (a.at ?? '') > (b.at ?? '');

  // U55: no inventory anchor row — events only. U56: cap 4.
  const eventCap = 4;

  const picked: Cand[] = [];
  const used = new Set<string>();

  // Phase A — newest event of EACH kind, in importance order.
  for (const kind of LATEST_IMPORTANCE) {
    if (picked.length >= eventCap) break;
    const ofKind = candidates.filter((c) => c.n.kind === kind);
    if (ofKind.length === 0) continue;
    const newest = ofKind.reduce((best, c) => (newer(c.n, best.n) ? c : best));
    picked.push(newest);
    used.add(pairKey(newest.n));
  }

  // Phase B — backfill with the next most-recent events, deduped by kind+repo.
  const rest = candidates
    .filter((c) => !used.has(pairKey(c.n)))
    .sort((a, b) => (newer(a.n, b.n) ? -1 : 1));
  for (const c of rest) {
    if (picked.length >= eventCap) break;
    if (used.has(pairKey(c.n))) continue;
    picked.push(c);
    used.add(pairKey(c.n));
  }

  const items: LatestItem[] = picked
    .sort((a, b) => (newer(a.n, b.n) ? -1 : 1))
    .map((c) => ({ text: c.text, at: c.n.at }));

  return items;
}

/** U20-7: a ROW, not a card — the sidebar already renders cards, so the
 *  home's recent list stays light: identity + one positive activity note. */
function RecentRow({ c, activity }: { c: ProjectContext; activity?: FeedItem }) {
  const sub = (c.subfolder ?? '').trim();
  return (
    <Link
      href={contextHref(c)}
      className="flex min-w-0 items-baseline gap-2 rounded-md px-2 py-1.5 transition-colors hover:bg-[color:var(--surface-hover)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--focus-ring)]/50"
      data-testid="home-recent-context"
    >
      <span className="flex min-w-0 items-center gap-1.5 text-[color:var(--accent-fg)]">
        <PlatformIcon k={platformOf(c.repo_type, c.repo_url).key} />
        <span className="truncate text-sm font-semibold">{c.repo}</span>
        {sub ? (
          <span className="min-w-0 truncate text-sm [font-weight:450] text-[color:var(--accent-fg-soft)]">
            <span className="opacity-60 [font-weight:300]">/</span> {sub}
          </span>
        ) : null}
      </span>
      <span className="truncate text-[12px] text-[color:var(--text-default)]">
        {c.branch ?? ''}
      </span>
      <span className="ml-auto shrink-0 truncate text-[12px] text-[color:var(--success-fg)]">
        {activity && activity.at ? (
          <>
            {activity.kind === 'context_refreshed' && <>Updated <RelativeTime iso={activity.at} /></>}
            {activity.kind === 'context_generated' && <>Generated <RelativeTime iso={activity.at} /></>}
            {activity.kind === 'commits_incorporated' && <>Commits in <RelativeTime iso={activity.at} /></>}
            {activity.kind === 'conflict_resolved' && <>Issue fixed <RelativeTime iso={activity.at} /></>}
            {activity.kind === 'skill_downloaded' && <>Skill synced <RelativeTime iso={activity.at} /></>}
          </>
        ) : c.git?.commit_date ? (
          <span className="text-muted-foreground">committed <RelativeTime iso={c.git.commit_date} /></span>
        ) : (
          <span className="text-muted-foreground">ready</span>
        )}
      </span>
    </Link>
  );
}

function HomeInner() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { contexts } = useContexts();
  const [feed, setFeed] = useState<HomeFeed | null>(null);

  // U17: ONE home state — the onboarding form is ALWAYS open as the focal
  // point (no collapsed row, no ?add= toggle; returning from a context and
  // clicking "Add new context" land on the IDENTICAL page). ?repo= prefills.
  const initialRepo = searchParams.get('repo') ?? '';

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const r = await fetch('/api/home/feed');
        if (r.ok && !cancelled) setFeed(await r.json());
      } catch { /* positive-only page: silence is the failure mode */ }
    })();
    return () => { cancelled = true; };
  }, []);

  const byKey = useMemo(() => {
    const m = new Map<string, ProjectContext>();
    for (const c of contexts) if (c.id) m.set(c.id, c);
    return m;
  }, [contexts]);

  const latest = useMemo(
    () => buildLatest(feed?.news ?? [], byKey),
    [feed, byKey]);

  // Latest positive event per context (feed is newest-first).
  const activityByKey = useMemo(() => {
    const m = new Map<string, FeedItem>();
    for (const n of feed?.news ?? []) {
      if (n.repo_key && !m.has(n.repo_key)) m.set(n.repo_key, n);
    }
    return m;
  }, [feed]);

  const recent = useMemo(() => {
    const ts = (c: ProjectContext) => {
      const ev = c.id ? activityByKey.get(c.id) : undefined;
      return ev?.at ?? (c.submittedAt ? new Date(c.submittedAt).toISOString() : '');
    };
    // U19: TWO cards only — the sidebar already lists every context; more
    // here steals the show ("喧宾夺主").
    return [...contexts].sort((a, b) => (ts(a) < ts(b) ? 1 : -1)).slice(0, 3);
  }, [contexts, activityByKey]);

  // Only questions whose context still exists — a deleted context's (or a
  // stale store row's) question would render unlinked and unattributable.
  const questions = (feed?.recent_questions ?? [])
    .filter((q) => byKey.has(q.repo_key))
    .slice(0, 8);

  const closeAdd = () => router.replace('/');

  return (
    /* The inset pane is overflow-hidden — this route owns its scroll.
       U17: the column is vertically CENTERED when it fits (justify-center +
       min-h-full — "太靠上" fix); it scrolls naturally once content grows. */
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto flex min-h-full w-full max-w-[940px] flex-col justify-center px-6 py-10">

        {/* The focal point: the FULL onboarding form, always open (U17 —
            one identical home whether you land, return, or click Add).
            U18: no card frame around it — the form sits directly on the
            panel; the input pill is its own affordance. */}
        <section className="mb-10">
          <AddContextForm embedded initialRepo={initialRepo} onCancel={closeAdd} />
        </section>

        {/* ROW 1 — Recent contexts (left) paired with the Latest list
            (right): equal-width columns whose labels share one baseline. */}
        {(recent.length > 0 || latest.length > 0) && (
          <div className="mb-8 grid grid-cols-1 gap-11 lg:grid-cols-2">
            {/* Recent contexts. */}
            {recent.length > 0 && (
              <section>
                <div className="mb-3 flex items-baseline justify-between">
                  <h2 className="text-[11px] font-semibold uppercase tracking-wide text-[color:var(--text-muted)]">
                    Recent contexts
                  </h2>
                  <Link
                    href="/contexts"
                    className="text-sm text-[color:var(--accent-fg)] underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--focus-ring)]/50"
                  >
                    View all
                  </Link>
                </div>
                <div className="flex flex-col">
                  {recent.map((c) => (
                    <RecentRow
                      key={c.id || `${c.owner}/${c.repo}/${c.branch}/${c.subfolder}`}
                      c={c}
                      activity={c.id ? activityByKey.get(c.id) : undefined}
                    />
                  ))}
                </div>
              </section>
            )}

            {/* Latest — quiet, non-clickable good news, one fact per line
                (copy left, relative time right-aligned). */}
            {latest.length > 0 && (
              <section data-testid="home-latest">
                <h2 className="mb-3 text-[11px] font-semibold uppercase tracking-wide text-[color:var(--text-muted)]">
                  Latest
                </h2>
                <div className="flex flex-col">
                  {latest.map((l, i) => (
                    <div key={i} className="flex items-baseline gap-3 px-2 py-1.5">
                      <span className="min-w-0 truncate text-[13px] text-[color:var(--text-default)]">
                        {l.text}
                      </span>
                      {l.at && (
                        <span className="ml-auto shrink-0 font-mono text-[11.5px] text-[color:var(--text-muted)]">
                          <RelativeTime iso={l.at} />
                        </span>
                      )}
                    </div>
                  ))}
                </div>
              </section>
            )}
          </div>
        )}

        {/* ROW 2 — Recent questions, full-width: served (published) canonical
            questions across all contexts, genuinely recency-ordered. */}
        {contexts.length > 0 && (
          <section data-testid="home-recent-questions">
            <h2 className="mb-3 text-[11px] font-semibold uppercase tracking-wide text-[color:var(--text-muted)]">
              Recent questions
            </h2>
            {questions.length === 0 ? (
              <p className="text-[13px] text-muted-foreground">
                Published answers will appear here as agents ask questions.
              </p>
            ) : (
              <ul className="flex flex-col">
                {questions.map((q) => {
                  const c = byKey.get(q.repo_key)!; // filtered above
                  const href =
                    `${contextHref(c)}&page=${encodeURIComponent(`prelude-faq__${q.page_id}`)}`;
                  return (
                    <li key={`${q.repo_key}-${q.page_id}`}>
                      <Link
                        href={href}
                        className="block rounded-md px-2 py-1.5 transition-colors hover:bg-[color:var(--surface-hover)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--focus-ring)]/50"
                      >
                        <span className="flex min-w-0 items-baseline justify-between gap-4">
                          <span className="truncate text-sm text-[color:var(--text-default)]">
                            {q.question}
                          </span>
                          <span className="shrink-0 font-mono text-[11px] text-muted-foreground">
                            {c.repo} · <RelativeTime iso={q.last_asked_at} />
                          </span>
                        </span>
                      </Link>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>
        )}

        {/* First-run empty state: the form above is already open; give it a
            welcoming context instead of empty sections. */}
        {contexts.length === 0 && (
          <p className="mt-2 flex items-center gap-2 text-sm text-muted-foreground">
            <FaBookOpen className="text-[color:var(--accent-fg)]" aria-hidden />
            Point Prelude at your first repository — it becomes documentation your AI can trust.
          </p>
        )}
      </div>
    </div>
  );
}

export default function Home() {
  return (
    <Suspense>
      <HomeInner />
    </Suspense>
  );
}
