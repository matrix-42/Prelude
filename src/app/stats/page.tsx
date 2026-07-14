'use client';

/**
 * /stats — the Prelude usage-statistics dashboard (docs/STATISTICS_SPEC.md §7).
 *
 * Four tabs over the diag-gated /api/stats/* read layer (proxied with token
 * injection by src/app/api/stats/[...path]/route.ts):
 *   Overview   — 10 headline cards + sync outcomes + attention-needed queue
 *   Adoption   — actors / installations / skill versions / repos
 *   Delivery   — sync + delivery facts, interactions table with chain drawer
 *   Questions  — question demand, statuses, coverage gaps
 *
 * Raw questions/answers appear ONLY in the drawer, never in tables.
 * client_type is intentionally absent everywhere (assume-all-human decision).
 */

import React, { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { ActivityTable, Column } from '@/components/activity/ActivityTable';
import { DetailDrawer, KVGrid, DetailBlock } from '@/components/activity/DetailDrawer';
import { TimeSeriesChart, DistBars, SeriesPoint } from '@/components/stats/StatsCharts';

type Tab = 'overview' | 'adoption' | 'delivery' | 'questions';

const RANGES: Record<string, number> = {
  '24h': 86_400_000,
  '7d': 604_800_000,
  '28d': 2_419_200_000,
  '90d': 7_776_000_000,
};

function fmtTs(ts: string | null | undefined): string {
  if (!ts) return '—';
  const d = new Date(ts);
  return isNaN(d.getTime()) ? ts : d.toLocaleString();
}

// Partial masking for observed git identities (privacy): keep enough to
// recognize a teammate, hide the rest. "Jane Doe" → "Ja••", "jane" → "j••".
function maskName(name: string | null | undefined): string {
  if (!name) return '—';
  return name.trim().split(/\s+/).map(w =>
    w.length <= 1 ? w : w.slice(0, Math.min(2, w.length - 1)) + '••'
  ).join(' ');
}

// "jane.doe@corp.com" → "ja••@corp.com" (local part masked, domain kept).
function maskEmail(email: string | null | undefined): string {
  if (!email) return '—';
  const at = email.indexOf('@');
  if (at < 0) return maskName(email);
  const local = email.slice(0, at), domain = email.slice(at);
  const keep = local.slice(0, Math.min(2, local.length));
  return `${keep}••${domain}`;
}

// "type__owner__repo__b-hex__lang" → "owner/repo"; "__global__" → "global".
function repoLabel(key: string | null | undefined): string {
  if (!key) return '—';
  if (key === '__global__') return 'global';
  const parts = key.split('__');
  return parts.length >= 3 ? `${parts[1]}/${parts[2]}` : key;
}

const JOB_STATUS_PILL: Record<string, string> = {
  RATE_LIMITED: 'bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)]',
  FAILED: 'bg-[color:var(--danger-soft)] text-[color:var(--danger-fg)]',
  CANCELLED: 'bg-[color:var(--surface-3)] text-[color:var(--text-muted)]',
};

function statusPill(status: string) {
  const cls = JOB_STATUS_PILL[status] ?? JOB_STATUS_PILL.CANCELLED;
  return (
    <span className={`inline-block rounded px-1.5 py-0.5 text-[10px] font-semibold tracking-wide ${cls}`}>
      {status}
    </span>
  );
}

interface Headline {
  available_wikis: number;
  active_installations: number;
  active_actors: number;
  skill_interactions: number;
  successful_syncs: number;
  context_assisted_interactions: number;
  questions_captured: number;
  commits_observed: number;
  commits_incorporated: number;
  stale_updates_completed: number;
  conflicts_reported: number;
  conflicts_resolved: number;
}

interface InteractionRow {
  interaction_id: string;
  started_at: string;
  status: string;
  question: string | null;
  repo_key: string | null;
  actor_id: string | null;
  sync_outcome: string | null;
  pages_used_count: number;
  source_checks_count: number;
  conflicts_count: number;
  context_assisted: number;
  final_answer?: string | null;
}

interface ActorRow {
  actor_id: string; git_name: string | null; git_email: string | null;
  interactions: number; repos: number; first_seen: string; last_seen: string;
}
interface InstallRow {
  installation_id: string; skill_version: string | null;
  hostname: string | null; interactions: number; last_seen: string;
}
interface RepoRow {
  repo_key: string; actors: number; interactions: number; last_used: string;
}
interface DeliveryPayload {
  sync_outcomes: Record<string, number>;
  deliveries: Record<string, number>;
  zero_result_searches: number;
  pages_used_total: number;
}
interface QualityPayload {
  interaction_statuses: Record<string, number>;
  coverage_gaps: number;
  recent_questions: InteractionRow[];
}
interface AdoptionPayload {
  actors: ActorRow[]; installations: InstallRow[];
  skill_versions: Array<{ v: string; n: number }>; repos: RepoRow[];
}
type OperationsPayload = Record<string, Record<string, number>>;
interface StatsEvent {
  event_type: string; occurred_at?: string;
  outcome?: string | null; observed_by?: string;
}

const HEADLINE_CARDS: Array<{ key: keyof Headline; label: string; hint?: string }> = [
  { key: 'available_wikis', label: 'Available Contexts', hint: 'current state' },
  { key: 'active_installations', label: 'Active Installations' },
  { key: 'active_actors', label: 'Active Actors', hint: 'observed identities' },
  { key: 'skill_interactions', label: 'Skill Interactions' },
  { key: 'successful_syncs', label: 'Successful Syncs' },
  { key: 'context_assisted_interactions', label: 'Context-Assisted' },
  { key: 'questions_captured', label: 'Questions Captured' },
  { key: 'commits_observed', label: 'Commits Observed' },
  { key: 'commits_incorporated', label: 'Commits Incorporated' },
  { key: 'stale_updates_completed', label: 'Stale Updates Done' },
];

function statusColor(status: string): string {
  switch (status) {
    case 'completed': return 'text-[color:var(--success-fg)]';
    case 'conflict_found': return 'text-[color:var(--warning-fg)]';
    case 'failed': return 'text-[color:var(--danger-fg)]';
    case 'incomplete': return 'text-[color:var(--text-muted)]';
    case 'active': return 'text-[color:var(--info-fg)]';
    default: return 'text-[color:var(--text-default)]';
  }
}

export default function StatsPage() {
  // URL-backed filters via mount-read + history.replaceState — the repo's
  // client-page convention (no useSearchParams → no Suspense boundary needed;
  // see /activity).
  const [tab, setTab] = useState<Tab>('overview');
  const [range, setRange] = useState('28d');
  const [repoFilter, setRepoFilter] = useState('');

  useEffect(() => {
    const sp = new URLSearchParams(window.location.search);
    const t = sp.get('tab');
    if (t === 'overview' || t === 'adoption' || t === 'delivery'
        || t === 'questions') setTab(t);
    const r = sp.get('range');
    if (r && r in RANGES) setRange(r);
    setRepoFilter(sp.get('repo_key') ?? '');
  }, []);

  const setParam = useCallback((k: string, v: string) => {
    if (k === 'tab') setTab((v as Tab) || 'overview');
    else if (k === 'range') setRange(v || '28d');
    else if (k === 'repo_key') setRepoFilter(v);
    try {
      const sp = new URLSearchParams(window.location.search);
      if (v) sp.set(k, v); else sp.delete(k);
      window.history.replaceState(null, '', `/stats?${sp.toString()}`);
    } catch { /* noop */ }
  }, []);

  // Memoized on (range, repoFilter) ONLY — Date.now() in the render body
  // would mint a new query string every render, and the fetch effect keyed
  // on `qs` would refetch in an endless loop (cards flashing "…").
  const qs = React.useMemo(() => {
    const fromIso = new Date(
      Date.now() - (RANGES[range] ?? RANGES['28d'])).toISOString();
    return `from=${encodeURIComponent(fromIso)}` +
      (repoFilter ? `&repo_key=${encodeURIComponent(repoFilter)}` : '');
  }, [range, repoFilter]);

  const [headline, setHeadline] = useState<Headline | null>(null);
  const [delivery, setDelivery] = useState<DeliveryPayload | null>(null);
  const [quality, setQuality] = useState<QualityPayload | null>(null);
  const [adoption, setAdoption] = useState<AdoptionPayload | null>(null);
  const [operations, setOperations] = useState<OperationsPayload | null>(null);
  const [interactions, setInteractions] = useState<InteractionRow[]>([]);
  const [series, setSeries] = useState<Record<string, SeriesPoint[]>>({});
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  // Troubleshooting panel (user request: surface actionable logs in the UI
  // instead of a raw log endpoint): recent non-completed jobs + errors.
  const [problemJobs, setProblemJobs] = useState<Array<{
    job_id: string; job_type: string; repo_key: string; status: string;
    error: string | null; created_at: string | null }>>([]);

  // Drawer: one interaction's projection + ordered event chain.
  const [drawer, setDrawer] = useState<{ interaction: InteractionRow;
    events: StatsEvent[] } | null>(null);

  // Token health (token-expiry design): expiring/expired git tokens +
  // the Claude OAuth token age/validity row. Best-effort — the stats
  // page renders fully without it.
  const [tokenAttention, setTokenAttention] = useState<{
    git_tokens: Array<{ repo_key: string; state: string;
      days_left: number | null; expires_at: string | null }>;
    claude_token: { last_state?: string; last_detail?: string | null;
      age_days?: number } | null;
    warn_days: number } | null>(null);
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const r = await fetch('/api/secrets/attention');
        if (!cancelled && r.ok) setTokenAttention(await r.json());
      } catch { /* best-effort */ }
    })();
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      setLoading(true);
      setError(null);
      try {
        const get = async (p: string) => {
          const r = await fetch(`/api/stats/${p}${p.includes('?') ? '&' : '?'}${qs}`);
          if (!r.ok) throw new Error(`${p}: HTTP ${r.status}`);
          return r.json();
        };
        const [h, d, q, a, o, i, ts] = await Promise.all([
          get('headline'), get('delivery'), get('quality'),
          get('adoption'), get('operations'), get('interactions?limit=100'),
          get('timeseries?metrics=interactions,successful_syncs,conflicts'),
        ]);
        if (cancelled) return;
        setHeadline(h.metrics);
        setDelivery(d);
        setQuality(q);
        setAdoption(a);
        setOperations(o.operations);
        setInteractions(i.interactions);
        setSeries(ts.series ?? {});
        try {
          const jr = await fetch('/api/jobs?limit=50');
          if (jr.ok) {
            const jj = await jr.json();
            const rows = (Array.isArray(jj) ? jj : jj.jobs ?? [])
              .filter((j: { status: string }) =>
                ['FAILED', 'RATE_LIMITED', 'CANCELLED'].includes(j.status))
              .slice(0, 10);
            if (!cancelled) setProblemJobs(rows);
          }
        } catch { /* panel is best-effort */ }
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [qs]);

  const openInteraction = useCallback(async (row: InteractionRow) => {
    try {
      const r = await fetch(`/api/stats/interactions/${row.interaction_id}`);
      if (r.ok) {
        const j = await r.json();
        setDrawer({ interaction: j.interaction, events: j.events });
        return;
      }
    } catch { /* fall through to projection-only */ }
    setDrawer({ interaction: row, events: [] });
  }, []);

  // ---- Attention-needed queue (derived; every row is actionable) ----------
  const attention: Array<{ label: string; value: string }> = [];
  if (headline) {
    const so = delivery?.sync_outcomes ?? {};
    const failedSyncs = (so['failed_no_cache'] ?? 0) + (so['partial'] ?? 0) +
      (so['stale_cache'] ?? 0);
    if (failedSyncs > 0) attention.push({
      label: 'Failed / partial / stale-cache syncs', value: String(failedSyncs) });
    const inc = quality?.interaction_statuses?.incomplete ?? 0;
    if (inc > 0) attention.push({ label: 'Incomplete interactions (no finish)',
      value: String(inc) });
    const gap = headline.commits_observed - headline.commits_incorporated;
    if (gap > 0) attention.push({
      label: 'Commits observed but NOT incorporated', value: String(gap) });
    if ((delivery?.zero_result_searches ?? 0) > 0) attention.push({
      label: 'Zero-result searches (coverage gaps)',
      value: String(delivery?.zero_result_searches) });
    if ((quality?.coverage_gaps ?? 0) > 0) attention.push({
      label: 'Reported coverage gaps', value: String(quality?.coverage_gaps) });
    const failedStale = Object.entries(operations ?? {})
      .filter(([k]) => k === 'stale_update.failed' || k === 'generation.failed')
      .reduce((n, [, v]) => n + Object.values(v as Record<string, number>)
        .reduce((x, y) => x + y, 0), 0);
    if (failedStale > 0) attention.push({
      label: 'Failed generation / stale-update runs', value: String(failedStale) });
    const openConflicts = headline.conflicts_reported - headline.conflicts_resolved;
    if (openConflicts > 0) attention.push({
      label: 'Conflicts reported, not yet resolved', value: String(openConflicts) });
  }
  // Token health rows — independent of the analytics range/headline.
  if (tokenAttention) {
    const expired = tokenAttention.git_tokens.filter((g) => g.state === 'expired');
    const authFailing = tokenAttention.git_tokens.filter((g) => g.state === 'auth_failing');
    const expiring = tokenAttention.git_tokens.filter((g) => g.state === 'expiring');
    if (expired.length > 0) attention.push({
      label: 'Git tokens EXPIRED (updates failing)', value: String(expired.length) });
    if (authFailing.length > 0) attention.push({
      label: 'Git tokens failing authentication (likely revoked/expired)',
      value: String(authFailing.length) });
    if (expiring.length > 0) attention.push({
      label: `Git tokens expiring within ${tokenAttention.warn_days} days`,
      value: String(expiring.length) });
    const ct = tokenAttention.claude_token;
    if (ct?.last_state === 'invalid') attention.push({
      label: 'Claude OAuth token invalid (expired or revoked)', value: '!' });
    // ~1-year lifetime is a CONVENTION, not a documented guarantee — warn
    // from 11 months so there is a month of slack to rotate it.
    else if ((ct?.age_days ?? 0) >= 335) attention.push({
      label: 'Claude OAuth token ~11+ months old (setup tokens last ~1 year by convention)',
      value: `${ct?.age_days}d` });
  }

  const interactionColumns: Column<InteractionRow>[] = [
    { key: 'started_at', header: 'Started',
      render: (r) => <span className="whitespace-nowrap">{fmtTs(r.started_at)}</span> },
    { key: 'status', header: 'Status',
      render: (r) => <span className={statusColor(r.status)}>{r.status}</span> },
    { key: 'repo_key', header: 'Context',
      render: (r) => <span className="font-mono text-xs">{r.repo_key ?? '—'}</span> },
    { key: 'sync_outcome', header: 'Sync', render: (r) => r.sync_outcome ?? '—' },
    { key: 'pages_used_count', header: 'Pages used' },
    { key: 'source_checks_count', header: 'Sources checked' },
    { key: 'conflicts_count', header: 'Conflicts' },
  ];

  const tabBtn = (id: Tab, label: string) => (
    <button
      key={id}
      type="button"
      data-testid={`stats-tab-${id}`}
      onClick={() => setParam('tab', id)}
      className={`px-3 py-1.5 text-base rounded-md border transition-colors ${
        tab === id
          ? 'bg-[color:var(--accent-soft)] text-[color:var(--accent-fg)] border-[color:var(--accent)]/30'
          : 'bg-transparent border-[color:var(--border-default)] hover:bg-[color:var(--surface-hover)]'
      }`}
    >
      {label}
    </button>
  );

  return (
    /* U7 (user, 2026-07-13): unified page shell — LEFT-ALIGNED (no mx-auto:
       centered content shifts when width/scrollbar changes = the tab-switch
       jump), same max-width/padding/title as Activity and Schedules. */
    <div className="min-h-0 flex-1 overflow-y-auto">
    <main className="mx-auto w-full max-w-[1200px] px-6 py-6" data-testid="stats-page">
      <div className="flex flex-wrap items-center gap-3 mb-5">
        <h1 className="text-[22px] font-semibold text-[color:var(--text-strong)] mr-auto">Usage Statistics</h1>
        <select
          data-testid="stats-range"
          value={range}
          onChange={(e) => setParam('range', e.target.value)}
          className="px-2 py-1.5 text-sm rounded-md border border-[color:var(--border-default)] bg-transparent"
        >
          {Object.keys(RANGES).map((r) => (
            <option key={r} value={r}>last {r}</option>
          ))}
        </select>
        {repoFilter && (
          <button
            type="button"
            onClick={() => setParam('repo_key', '')}
            className="px-2 py-1.5 text-xs rounded-md border border-[color:var(--border-default)]"
            title="Clear the repo filter"
          >
            {repoFilter} ✕
          </button>
        )}
      </div>

      <div className="flex gap-2 mb-6">
        {tabBtn('overview', 'Overview')}
        {tabBtn('adoption', 'Adoption')}
        {tabBtn('delivery', 'Delivery & Usage')}
        {tabBtn('questions', 'Questions & Quality')}
      </div>

      {error && (
        <div className="rounded border border-[color:var(--danger)]/30 bg-[color:var(--danger-soft)] px-3 py-2 text-sm text-[color:var(--danger-fg)] mb-4">
          Couldn&apos;t load stats: {error}
        </div>
      )}

      {/* ================= Overview ================= */}
      {tab === 'overview' && (
        <div className="space-y-6">
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3"
               data-testid="headline-cards">
            {HEADLINE_CARDS.map(({ key, label, hint }) => (
              <div key={key}
                   className="rounded-lg border border-[color:var(--border-subtle)] p-3">
                <div className="text-3xl font-semibold tabular-nums">
                  {loading || !headline ? '…' : headline[key]}
                </div>
                <div className="text-sm text-[color:var(--text-muted)] mt-1">{label}</div>
                {hint && <div className="text-xs text-[color:var(--text-disabled)]">{hint}</div>}
              </div>
            ))}
          </div>

          <div className="rounded-lg border border-[color:var(--border-subtle)] p-4">
            <h2 className="text-base font-semibold mb-3">Activity over time</h2>
            <TimeSeriesChart
              testid="activity-chart"
              series={series}
              labels={{ interactions: 'Interactions',
                        successful_syncs: 'Successful syncs',
                        conflicts: 'Conflicts reported' }}
            />
          </div>

          <div className="grid sm:grid-cols-2 gap-4">
            <div className="rounded-lg border border-[color:var(--border-subtle)] p-4">
              <h2 className="text-base font-semibold mb-3">Conflict loop (quality)</h2>
              <KVGrid rows={[
                ['Reported', String(headline?.conflicts_reported ?? '…')],
                ['Resolved', String(headline?.conflicts_resolved ?? '…')],
              ]} />
            </div>
            <div className="rounded-lg border border-[color:var(--border-subtle)] p-4">
              <h2 className="text-base font-semibold mb-3">Sync outcomes</h2>
              <DistBars data={delivery?.sync_outcomes ?? {}}
                colorFor={(k) => k === 'refreshed' || k === 'no_change'
                  ? 'bg-[color:var(--success)]' : 'bg-[color:var(--warning)]'} />
            </div>
          </div>

          <div className="rounded-lg border border-[color:var(--border-subtle)] p-4"
               data-testid="attention-queue">
            <h2 className="text-base font-semibold mb-3">Attention needed</h2>
            {attention.length === 0 ? (
              <p className="text-sm text-[color:var(--text-muted)]">Nothing needs attention. 🎉</p>
            ) : (
              <ul className="space-y-1 text-sm">
                {attention.map((a) => (
                  <li key={a.label} className="flex justify-between gap-4">
                    <span>{a.label}</span>
                    <span className="font-semibold tabular-nums text-[color:var(--warning-fg)]">{a.value}</span>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="rounded-lg border border-[color:var(--border-subtle)] p-4"
               data-testid="troubleshooting-panel">
            <h2 className="text-base font-semibold mb-3">
              Recent job issues
              <Link href="/activity?tab=jobs" className="ml-2 text-xs font-normal text-[color:var(--accent-fg)] hover:underline">
                all jobs →
              </Link>
            </h2>
            {problemJobs.length === 0 ? (
              <p className="text-sm text-[color:var(--text-muted)]">No failed, rate-limited or cancelled jobs in the last 50.</p>
            ) : (
              <ul className="text-sm">
                {problemJobs.map((j) => (
                  <li key={j.job_id}
                      className="border-b border-[color:var(--border-subtle)] py-1.5 first:pt-0 last:border-b-0 last:pb-0">
                    <div className="grid grid-cols-[4.5rem_minmax(0,1fr)_7.5rem_11rem] items-baseline gap-x-3">
                      <span className="font-mono text-xs text-[color:var(--text-muted)]" title={j.job_id}>
                        {j.job_id.slice(0, 8)}
                      </span>
                      <span className="truncate font-medium">{j.job_type}</span>
                      <span>{statusPill(j.status)}</span>
                      <span className="text-right text-xs tabular-nums text-[color:var(--text-muted)]">
                        {fmtTs(j.created_at)}
                      </span>
                    </div>
                    <div className="truncate pl-[5.25rem] text-xs text-[color:var(--text-muted)]" title={j.error ?? ''}>
                      <span className="font-mono">{repoLabel(j.repo_key)}</span>
                      {' — '}
                      {j.error ? j.error.slice(0, 140) : 'no error detail'}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}

      {/* ================= Adoption ================= */}
      {tab === 'adoption' && (
        <div className="space-y-8">
          <section>
            <h2 className="text-base font-semibold mb-2">Actors (observed git identities)</h2>
            <ActivityTable
              testid="actors-table"
              columns={[
                { key: 'git_name', header: 'Name', render: (r) => maskName(r.git_name) },
                { key: 'git_email', header: 'Email', render: (r) => maskEmail(r.git_email) },
                { key: 'interactions', header: 'Interactions' },
                { key: 'repos', header: 'Contexts used' },
                { key: 'last_seen', header: 'Last active',
                  render: (r) => fmtTs(r.last_seen) },
              ] as Column<ActorRow>[]}
              rows={adoption?.actors ?? []}
              getRowKey={(r) => r.actor_id}
              isLoading={loading}
              emptyText="No skill activity in this range."
            />
          </section>
          <section>
            <h2 className="text-base font-semibold mb-2">Installations</h2>
            <ActivityTable
              testid="installations-table"
              columns={[
                { key: 'installation_id', header: 'Installation',
                  render: (r) => <span className="font-mono text-xs">{r.installation_id}</span> },
                { key: 'skill_version', header: 'Skill version' },
                { key: 'hostname', header: 'Host', render: (r) => r.hostname ?? '—' },
                { key: 'interactions', header: 'Interactions' },
                { key: 'last_seen', header: 'Last active',
                  render: (r) => fmtTs(r.last_seen) },
              ] as Column<InstallRow>[]}
              rows={adoption?.installations ?? []}
              getRowKey={(r) => r.installation_id}
              isLoading={loading}
              emptyText="No installations seen in this range."
            />
          </section>
          <section>
            <h2 className="text-base font-semibold mb-2">Contexts by usage</h2>
            <ActivityTable
              testid="repos-table"
              columns={[
                { key: 'repo_key', header: 'Context',
                  render: (r) => <span className="font-mono text-xs">{r.repo_key}</span> },
                { key: 'actors', header: 'Actors' },
                { key: 'interactions', header: 'Interactions' },
                { key: 'last_used', header: 'Last used',
                  render: (r) => fmtTs(r.last_used) },
              ] as Column<RepoRow>[]}
              rows={adoption?.repos ?? []}
              getRowKey={(r) => r.repo_key}
              onRowClick={(r) => setParam('repo_key', r.repo_key)}
              isLoading={loading}
              emptyText="No context usage in this range."
            />
          </section>
        </div>
      )}

      {/* ================= Delivery & Usage ================= */}
      {tab === 'delivery' && (
        <div className="space-y-6">
          <div className="grid sm:grid-cols-3 gap-4">
            <div className="rounded-lg border border-[color:var(--border-subtle)] p-4">
              <h2 className="text-base font-semibold mb-3">Sync outcomes</h2>
              <DistBars data={delivery?.sync_outcomes ?? {}}
                colorFor={(k) => k === 'refreshed' || k === 'no_change'
                  ? 'bg-[color:var(--success)]' : 'bg-[color:var(--warning)]'} />
            </div>
            <div className="rounded-lg border border-[color:var(--border-subtle)] p-4">
              <h2 className="text-base font-semibold mb-3">Server deliveries</h2>
              <DistBars data={Object.fromEntries(
                Object.entries(delivery?.deliveries ?? {}).map(
                  ([k, v]) => [k.replace('wiki.', '').replace('skill.', ''), v]))} />
            </div>
            <div className="rounded-lg border border-[color:var(--border-subtle)] p-4">
              <h2 className="text-base font-semibold mb-3">Actual use</h2>
              <KVGrid rows={[
                ['Pages used', String(delivery?.pages_used_total ?? '…')],
                ['Zero-result searches', String(delivery?.zero_result_searches ?? '…')],
              ]} />
            </div>
          </div>

          <section>
            <h2 className="text-base font-semibold mb-2">Interactions</h2>
            <ActivityTable
              testid="interactions-table"
              columns={interactionColumns}
              rows={interactions}
              getRowKey={(r) => r.interaction_id}
              onRowClick={openInteraction}
              isLoading={loading}
              emptyText="No interactions in this range."
            />
          </section>
        </div>
      )}

      {/* ================= Questions & Quality ================= */}
      {tab === 'questions' && (
        <div className="space-y-6">
          <div className="grid sm:grid-cols-2 gap-4">
            <div className="rounded-lg border border-[color:var(--border-subtle)] p-4">
              <h2 className="text-base font-semibold mb-3">Interaction outcomes</h2>
              <DistBars data={quality?.interaction_statuses ?? {}}
                colorFor={(k) => ({
                  completed: 'bg-[color:var(--success)]',
                  conflict_found: 'bg-[color:var(--warning)]',
                  failed: 'bg-[color:var(--danger)]',
                  incomplete: 'bg-[color:var(--text-disabled)]',
                  active: 'bg-[color:var(--info)]',
                } as Record<string, string>)[k] ?? 'bg-[color:var(--cat-4)]'} />
            </div>
            <div className="rounded-lg border border-[color:var(--border-subtle)] p-4">
              <h2 className="text-base font-semibold mb-3">Demand signals</h2>
              <KVGrid rows={[
                ['Questions captured', String(headline?.questions_captured ?? '…')],
                ['Context-assisted', String(headline?.context_assisted_interactions ?? '…')],
                ['Coverage gaps', String(quality?.coverage_gaps ?? '…')],
                ['Zero-result searches', String(delivery?.zero_result_searches ?? '…')],
              ]} />
            </div>
          </div>

          <section>
            <h2 className="text-base font-semibold mb-2">Recent questions</h2>
            <ActivityTable
              testid="questions-table"
              columns={[
                { key: 'started_at', header: 'Asked',
                  render: (r) => <span className="whitespace-nowrap">{fmtTs(r.started_at)}</span> },
                { key: 'question', header: 'Question',
                  render: (r) => <span className="line-clamp-2">{r.question}</span> },
                { key: 'status', header: 'Outcome',
                  render: (r) => <span className={statusColor(r.status)}>{r.status}</span> },
                { key: 'context_assisted', header: 'Context helped',
                  render: (r) => (r.context_assisted ? 'yes' : 'no') },
              ] as Column<InteractionRow>[]}
              rows={quality?.recent_questions ?? []}
              getRowKey={(r) => r.interaction_id}
              onRowClick={(r) => openInteraction(r)}
              isLoading={loading}
              emptyText="No questions captured in this range."
            />
          </section>
        </div>
      )}

      {/* ================= Interaction drawer ================= */}
      <DetailDrawer
        open={drawer !== null}
        title="Interaction"
        onClose={() => setDrawer(null)}
        testid="interaction-drawer"
      >
        {drawer && (
          <>
            <KVGrid rows={[
              ['ID', <span key="id" className="font-mono text-xs">{drawer.interaction.interaction_id}</span>],
              ['Status', <span key="st" className={statusColor(drawer.interaction.status)}>{drawer.interaction.status}</span>],
              ['Started', fmtTs(drawer.interaction.started_at)],
              ['Context', drawer.interaction.repo_key ?? '—'],
              ['Sync', drawer.interaction.sync_outcome ?? '—'],
              ['Pages used', String(drawer.interaction.pages_used_count)],
              ['Sources checked', String(drawer.interaction.source_checks_count)],
              ['Conflicts', String(drawer.interaction.conflicts_count)],
            ]} />
            {drawer.interaction.question && (
              <DetailBlock label="Question">{drawer.interaction.question}</DetailBlock>
            )}
            {drawer.interaction.final_answer && (
              <DetailBlock label="Answer (capped)">{drawer.interaction.final_answer}</DetailBlock>
            )}
            <DetailBlock label={`Event chain (${drawer.events.length})`}>
              {drawer.events.map((e) =>
                `${(e.occurred_at ?? '').slice(11, 19)}  ${e.event_type}` +
                `${e.outcome ? `  [${e.outcome}]` : ''}` +
                `${e.observed_by === 'server_observed' ? '  (server)' : ''}`
              ).join('\n') || 'No events retained.'}
            </DetailBlock>
          </>
        )}
      </DetailDrawer>
    </main>
    </div>
  );
}
