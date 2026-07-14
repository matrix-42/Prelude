'use client';

import React, { Suspense, useEffect, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import { ActivityTable, Column } from '@/components/activity/ActivityTable';
import { DetailDrawer, KVGrid, DetailBlock } from '@/components/activity/DetailDrawer';
import { JobsTable } from '@/components/jobs/JobsTable';
import { JobDetailDrawer } from '@/components/jobs/JobDetailDrawer';
import { useJobs } from '@/hooks/useJobs';
import { useVisiblePolling } from '@/hooks/useVisiblePolling';
import { Job } from '@/types/jobs';
import { RelativeTime } from '@/components/jobs/RelativeTime';
import { repoLabel, distinctRepos } from '@/utils/repoLabel';

type Tab = 'actions' | 'conflicts' | 'jobs';

interface AuditEntry {
  id: number;
  ts: string;
  actor_kind: string;
  actor: string | null;
  via_token: string | null;
  action: string;
  repo_key: string | null;
  target: string | null;
  outcome: string;
  detail: Record<string, unknown>;
  job_id: string | null;
}

interface ConflictRow {
  id: number;
  repo_key: string;
  page_id: string;
  status: string;
  seen_count: number;
  updated_at: string;
  last_seen_at?: string | null;
  last_processed_at: string | null;
  resolution: string | null;
  wiki_claim?: string | null;
  source_truth?: string | null;
  source_ref?: string | null;
  note?: string | null;
  created_at?: string | null;
  first_seen_at?: string | null;
  processing_job_id?: string | null;
}

function fmtTs(ts: string | null | undefined): string {
  if (!ts) return '—';
  const d = new Date(ts);
  return isNaN(d.getTime()) ? ts : d.toLocaleString();
}

// Resolution is a JSON blob ({verdict, action, reason, ...}); show a short gist.
function resolutionSummary(resolution: string | null): string {
  if (!resolution) return '—';
  try {
    const r = JSON.parse(resolution);
    return r.verdict || r.action || resolution;
  } catch { return resolution; }
}

function prettyJsonStr(s: string): string {
  try { return JSON.stringify(JSON.parse(s), null, 2); } catch { return s; }
}

// Restrained action colouring: secret.* (security-sensitive) stands out;
// system.* is muted; everything else is the default action blue.
function actionColor(action: string): string {
  if (action.startsWith('secret.')) return 'text-[color:var(--warning-fg)]';
  if (action.startsWith('system.')) return 'text-[color:var(--text-muted)]';
  return 'text-[color:var(--accent-fg)]';
}

// Time-range options for the audit filter → ?since=ISO.
const RANGE_MS: Record<string, number> = {
  '1h': 3_600_000, '24h': 86_400_000, '7d': 604_800_000,
};

// Clickable short job id that opens the JobDetailDrawer (cross-link to a job).
function JobLink({ jobId, onOpen }: { jobId: string; onOpen: (id: string) => void }) {
  return (
    <button
      type="button"
      onClick={() => onOpen(jobId)}
      className="font-mono text-[color:var(--accent-fg)] hover:underline"
    >
      {jobId.slice(0, 8)}…
    </button>
  );
}

const Badge = ({ children }: { children: React.ReactNode }) => (
  <span className="inline-block rounded bg-[color:var(--surface-3)] px-1.5 py-0.5 text-xs text-[color:var(--text-muted)]">
    {children}
  </span>
);

// --- Filter option lists (stable; mirror the backend vocabularies) --------
const ACTION_OPTIONS = [
  'wiki.generate', 'wiki_cache.delete', 'guidance.save', 'guidance.regenerate',
  'secret.store', 'secret.delete', 'schedule.upsert', 'schedule.delete',
  'auto_correction.toggle', 'job.trigger', 'job.cancel', 'job.resume',
  'conflict.report', 'filters.save', 'stale_update.baseline_advanced',
  'conflict_reconcile.run', 'system.startup', 'system.shutdown',
];

// U58: the two legacy 'wiki*' action keys keep their backend values (filter
// matching) but display in the app's "context" vocabulary — no "wiki" wording
// is shown to the user anywhere.
const ACTION_LABELS: Record<string, string> = {
  'wiki.generate': 'context.generate',
  'wiki_cache.delete': 'context.delete',
};
const actionLabel = (a: string): string => ACTION_LABELS[a] ?? a;
const ACTOR_KINDS = ['api', 'scheduler', 'system'];
// Exact ConflictStatus vocabulary (api/conflict_model.py).
const CONFLICT_STATUSES = [
  'pending', 'processing', 'deferred', 'resolved_fixed',
  'dismissed_already_correct', 'dismissed_false_alarm', 'dismissed_invalid',
];
const OPEN_CONFLICT_STATUSES = ['pending', 'processing', 'deferred'];

// Semantic colours matching the app's coloured-status convention (StatusBadge):
// resolved_fixed=green, pending=amber, processing=blue, deferred=indigo,
// dismissed_*=neutral.
function ConflictStatusBadge({ status }: { status: string }) {
  const cls = status === 'resolved_fixed'
    ? 'bg-[color:var(--success-soft)] text-[color:var(--success-fg)]'
    : status === 'pending'
      ? 'bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)]'
      : status === 'processing'
        ? 'bg-[color:var(--info-soft)] text-[color:var(--info-fg)]'
        : status === 'deferred'
          ? 'bg-[color:var(--info-soft)] text-[color:var(--info-fg)]'
          : 'bg-[color:var(--surface-3)] text-[color:var(--text-muted)]';
  return <span className={`inline-block rounded px-1.5 py-0.5 text-xs ${cls}`}>{status}</span>;
}

function FilterBar({ children, count }: { children: React.ReactNode; count?: number }) {
  return (
    <div className="flex flex-wrap items-center gap-2 mb-3">
      {children}
      {count !== undefined && (
        <span className="ml-auto text-xs text-[color:var(--text-muted)]">{count} row{count === 1 ? '' : 's'}</span>
      )}
    </div>
  );
}

function FilterSelect({
  value, onChange, options, allLabel, testid, labelOf,
}: {
  value: string;
  onChange: (v: string) => void;
  options: readonly string[];
  allLabel: string;
  testid?: string;
  labelOf?: (v: string) => string;
}) {
  return (
    <select
      data-testid={testid}
      value={value}
      onChange={e => onChange(e.target.value)}
      className="px-2 py-1 text-xs border rounded bg-transparent border-[color:var(--border-default)] text-[color:var(--text-default)]"
    >
      <option value="">{allLabel}</option>
      {options.map(o => <option key={o} value={o}>{labelOf ? labelOf(o) : o}</option>)}
    </select>
  );
}


// ----------------------------------------------------------------- Actions
const ACTION_COLUMNS: Column<AuditEntry>[] = [
  { key: 'ts', header: 'Time', className: 'whitespace-nowrap text-[color:var(--text-muted)]',
    render: r => <RelativeTime iso={r.ts} /> },
  { key: 'actor', header: 'Actor', render: r => (
      <span className="whitespace-nowrap">
        <Badge>{r.actor_kind}</Badge>
        {r.actor ? <span className="ml-1 text-[color:var(--text-muted)]">{r.actor}</span> : null}
        {r.via_token ? <span className="ml-1 text-[color:var(--warning-fg)]">· {r.via_token}</span> : null}
      </span>
    ) },
  { key: 'action', header: 'Action',
    render: r => <code className={actionColor(r.action)}>{actionLabel(r.action)}</code> },
  { key: 'repo_key', header: 'Repo', render: r => repoLabel(r.repo_key) },
  { key: 'target', header: 'Target', className: 'max-w-[14rem] truncate',
    render: r => <span title={r.target ?? ''}>{r.target ?? '—'}</span> },
  { key: 'outcome', header: 'Outcome',
    render: r => r.outcome === 'ok'
      ? <span className="text-[color:var(--success-fg)]">ok</span>
      : <span className="text-[color:var(--danger-fg)]">{r.outcome}</span> },
  { key: 'detail', header: 'Detail', render: r => {
      const s = JSON.stringify(r.detail);
      return s === '{}' ? '—' : <code className="text-xs text-[color:var(--text-muted)]">{s}</code>;
    } },
];

function ActionsTab() {
  const [action, setAction] = useState('');
  const [actorKind, setActorKind] = useState('');
  const [repoSel, setRepoSel] = useState('');
  const [range, setRange] = useState('');
  const [sel, setSel] = useState<AuditEntry | null>(null);
  const [selJob, setSelJob] = useState<string | null>(null);
  const { data, isLoading, error } = useVisiblePolling<{ entries: AuditEntry[] }>(
    async (signal) => {
      const qs = new URLSearchParams({ limit: '300' });
      if (action) qs.set('action', action);
      const ms = RANGE_MS[range];
      if (ms) qs.set('since', new Date(Date.now() - ms).toISOString());
      const r = await fetch(`/api/audit?${qs}`, { signal });
      if (!r.ok) throw new Error(`/api/audit ${r.status}`);
      return r.json();
    },
    { intervalMs: 10_000, deps: [action, range] },
  );
  const repoOptions = distinctRepos(data?.entries ?? []);
  let rows = data?.entries ?? [];
  if (actorKind) rows = rows.filter(e => e.actor_kind === actorKind);
  if (repoSel) rows = rows.filter(e => repoLabel(e.repo_key) === repoSel);

  return (
    <>
      <FilterBar count={rows.length}>
        <FilterSelect testid="filter-action" value={action} onChange={setAction}
          options={ACTION_OPTIONS} allLabel="All actions" labelOf={actionLabel} />
        <FilterSelect testid="filter-actor" value={actorKind} onChange={setActorKind}
          options={ACTOR_KINDS} allLabel="All actors" />
        <select
          data-testid="filter-action-range"
          value={range}
          onChange={e => setRange(e.target.value)}
          className="px-2 py-1 text-xs border rounded bg-transparent border-[color:var(--border-default)] text-[color:var(--text-default)]"
        >
          <option value="">All time</option>
          <option value="1h">Last hour</option>
          <option value="24h">Last 24h</option>
          <option value="7d">Last 7 days</option>
        </select>
        <FilterSelect testid="filter-action-repo" value={repoSel} onChange={setRepoSel}
          options={repoOptions} allLabel="All repos" />
      </FilterBar>
      <ActivityTable
        testid="activity-actions"
        columns={ACTION_COLUMNS}
        rows={rows}
        getRowKey={r => r.id}
        onRowClick={setSel}
        isLoading={isLoading}
        error={error}
        emptyText="No recorded actions match."
      />
      <DetailDrawer
        testid="activity-action-detail"
        open={!!sel}
        onClose={() => setSel(null)}
        title={sel ? <>Action <code className="font-mono">{sel.action}</code></> : ''}
      >
        {sel && (
          <>
            <KVGrid rows={[
              ['time', fmtTs(sel.ts)],
              ['action', <code key="a" className={`font-mono ${actionColor(sel.action)}`}>{sel.action}</code>],
              ['actor', <>{sel.actor_kind}{sel.actor ? ` · ${sel.actor}` : ''}</>],
              ['via token', sel.via_token ?? '—'],
              ['repo', sel.repo_key ?? '—'],
              ['target', sel.target ?? '—'],
              ['outcome', sel.outcome],
              ['job', sel.job_id
                ? <JobLink key="j" jobId={sel.job_id} onOpen={setSelJob} />
                : '—'],
            ]} />
            <DetailBlock label="Detail">
              {JSON.stringify(sel.detail ?? {}, null, 2)}
            </DetailBlock>
          </>
        )}
      </DetailDrawer>
      <JobDetailDrawer jobId={selJob} onClose={() => setSelJob(null)} />
    </>
  );
}

// --------------------------------------------------------------- Conflicts
const CONFLICT_COLUMNS: Column<ConflictRow>[] = [
  { key: 'repo_key', header: 'Repo', render: r => repoLabel(r.repo_key) },
  { key: 'page_id', header: 'Page', className: 'max-w-[12rem] truncate',
    render: r => <span title={r.page_id}>{r.page_id}</span> },
  { key: 'status', header: 'Status', render: r => <ConflictStatusBadge status={r.status} /> },
  { key: 'seen_count', header: 'Seen', className: 'text-right',
    render: r => r.seen_count },
  { key: 'last_seen_at', header: 'Last seen',
    className: 'whitespace-nowrap text-[color:var(--text-muted)]',
    render: r => <RelativeTime iso={r.last_seen_at} /> },
  { key: 'last_processed_at', header: 'Processed',
    className: 'whitespace-nowrap text-[color:var(--text-muted)]',
    render: r => <RelativeTime iso={r.last_processed_at} /> },
  { key: 'resolution', header: 'Resolution', className: 'max-w-[16rem] truncate',
    render: r => <span title={r.resolution ?? ''} className="text-xs text-[color:var(--text-muted)]">{resolutionSummary(r.resolution)}</span> },
];

function ConflictsTab() {
  const [status, setStatus] = useState('');
  const [openOnly, setOpenOnly] = useState(false);
  const [repoSel, setRepoSel] = useState('');
  const [sel, setSel] = useState<ConflictRow | null>(null);
  const [selJob, setSelJob] = useState<string | null>(null);

  // status is server-side; "open only" needs all rows (3 statuses) → client-filter.
  const effStatus = openOnly ? '' : status;
  const { data, isLoading, error } = useVisiblePolling<{ conflicts: ConflictRow[] }>(
    async (signal) => {
      const qs = new URLSearchParams({ limit: '500' });
      if (effStatus) qs.set('status', effStatus);
      const r = await fetch(`/api/wiki/conflicts?${qs}`, { signal });
      if (!r.ok) throw new Error(`conflicts request failed (${r.status})`);
      return r.json();
    },
    { intervalMs: 10_000, deps: [effStatus] },
  );
  const summary = useVisiblePolling<{ counts: Record<string, number> }>(
    async (signal) => {
      const r = await fetch('/api/wiki/conflicts/summary', { signal });
      if (!r.ok) throw new Error(`/summary ${r.status}`);
      return r.json();
    },
    { intervalMs: 15_000 },
  );
  const counts = summary.data?.counts ?? {};

  const repoOptions = distinctRepos(data?.conflicts ?? []);
  let rows = data?.conflicts ?? [];
  if (openOnly) rows = rows.filter(c => OPEN_CONFLICT_STATUSES.includes(c.status));
  if (repoSel) rows = rows.filter(c => repoLabel(c.repo_key) === repoSel);

  return (
    <>
      {/* Status summary chips — click to filter. */}
      <div className="flex flex-wrap items-center gap-1.5 mb-3">
        {CONFLICT_STATUSES.filter(s => (counts[s] ?? 0) > 0).map(s => (
          <button
            key={s}
            type="button"
            data-testid={`conflict-summary-${s}`}
            onClick={() => { setOpenOnly(false); setStatus(status === s ? '' : s); }}
            className={
              'flex items-center gap-1 px-1.5 py-0.5 rounded text-xs border ' +
              (status === s && !openOnly
                ? 'border-[color:var(--accent)] bg-[color:var(--accent-soft)]'
                : 'border-[color:var(--border-subtle)] hover:bg-[color:var(--surface-hover)]')
            }
          >
            <ConflictStatusBadge status={s} />
            <span className="text-[color:var(--text-muted)]">{counts[s]}</span>
          </button>
        ))}
        {Object.keys(counts).length === 0 && (
          <span className="text-xs text-[color:var(--text-disabled)]">no conflicts reported</span>
        )}
      </div>

      <FilterBar count={rows.length}>
        <FilterSelect testid="filter-conflict-status" value={openOnly ? '' : status}
          onChange={v => { setOpenOnly(false); setStatus(v); }}
          options={CONFLICT_STATUSES} allLabel="All statuses" />
        <label className="flex items-center gap-1 text-xs text-[color:var(--text-muted)]">
          <input type="checkbox" data-testid="filter-conflict-open" checked={openOnly}
            onChange={e => setOpenOnly(e.target.checked)} />
          Open only
        </label>
        <FilterSelect testid="filter-conflict-repo" value={repoSel} onChange={setRepoSel}
          options={repoOptions} allLabel="All repos" />
      </FilterBar>

      <ActivityTable
        testid="activity-conflicts"
        columns={CONFLICT_COLUMNS}
        rows={rows}
        getRowKey={r => r.id}
        onRowClick={setSel}
        isLoading={isLoading}
        error={error}
        emptyText="No conflicts match — the context agrees with the source."
      />

      <DetailDrawer
        testid="activity-conflict-detail"
        open={!!sel}
        onClose={() => setSel(null)}
        title={sel ? <>Conflict · <span className="font-mono">{sel.page_id}</span></> : ''}
      >
        {sel && (
          <>
            <KVGrid rows={[
              ['repo', repoLabel(sel.repo_key)],
              ['page', sel.page_id],
              ['status', <ConflictStatusBadge key="s" status={sel.status} />],
              ['seen', sel.seen_count],
              ['first seen', <RelativeTime key="f" iso={sel.first_seen_at} />],
              ['last seen', <RelativeTime key="l" iso={sel.last_seen_at} />],
              ['processed', <RelativeTime key="p" iso={sel.last_processed_at} />],
              ...(sel.processing_job_id
                ? [['job', <JobLink key="j" jobId={sel.processing_job_id} onOpen={setSelJob} />]] as Array<[string, React.ReactNode]>
                : []),
            ]} />
            <DetailBlock label="Context claim">{sel.wiki_claim || '—'}</DetailBlock>
            <DetailBlock label="Source truth">{sel.source_truth || '—'}</DetailBlock>
            {sel.source_ref && <DetailBlock label="Source ref">{sel.source_ref}</DetailBlock>}
            {sel.note && <DetailBlock label="Note">{sel.note}</DetailBlock>}
            {sel.resolution && <DetailBlock label="Resolution">{prettyJsonStr(sel.resolution)}</DetailBlock>}
          </>
        )}
      </DetailDrawer>

      <JobDetailDrawer jobId={selJob} onClose={() => setSelJob(null)} />
    </>
  );
}

// -------------------------------------------------------------------- Jobs
// The former /jobs view, moved verbatim into the Activity hub: JobsTable
// (with its OWN built-in status/type/repo filters + Cancel/Resume/Retry via
// the JobDetailDrawer). Nothing from the old view is dropped or duplicated.
function JobsTab() {
  const { data, isLoading, error, refresh } = useJobs({ limit: 200 });
  const [selJob, setSelJob] = useState<string | null>(null);
  const [urlStatus, setUrlStatus] = useState<string | undefined>(undefined);

  // CR-002 (sidebar-shell A): consume the deep-link params that
  // /activity?tab=jobs&selected=…&status=… carries (QuotaBanner,
  // IdempotencyConflictModal, and the /jobs redirect all produce them).
  // useSearchParams (not a one-shot window.location read) so a Link to the
  // same route with new params — e.g. clicking the QuotaBanner while
  // already on /activity — is consumed too.
  const searchParams = useSearchParams();
  useEffect(() => {
    const selected = searchParams.get('selected');
    if (selected) setSelJob(selected);
    const status = searchParams.get('status');
    if (status) setUrlStatus(status);
  }, [searchParams]);

  return (
    <>
      {error && (
        <div
          data-testid="jobs-error-banner"
          className="mb-3 rounded border border-[color:var(--danger)]/30 bg-[color:var(--danger-soft)] px-3 py-2 text-sm text-[color:var(--danger-fg)]"
        >
          Couldn&apos;t load jobs: {error}. Retrying automatically…
        </div>
      )}

      {data && data.length === 0 && !isLoading ? (
        <div
          data-testid="jobs-empty-state"
          className="rounded border border-dashed border-[color:var(--border-default)] px-6 py-12 text-center text-sm text-[color:var(--text-muted)]"
        >
          No jobs yet — generate a context to start.
        </div>
      ) : (
        <JobsTable jobs={data ?? []} onRowClick={(j: Job) => setSelJob(j.job_id)} initialStatus={urlStatus} />
      )}

      <JobDetailDrawer
        jobId={selJob}
        onClose={() => setSelJob(null)}
        onRetried={(id) => { setSelJob(id); refresh(); }}
      />
    </>
  );
}

// ------------------------------------------------------------------- Page
function ActivityPageInner() {
  const [tab, setTab] = useState<Tab>('jobs');

  // Deep-link support: /activity?tab=jobs (also how /jobs redirects in).
  // CR-002 residual: reactive useSearchParams, not a one-shot mount read —
  // a same-route Link (e.g. the QuotaBanner while already on /activity)
  // must switch the tab too. Local tab clicks use history.replaceState,
  // which deliberately does NOT update useSearchParams (no feedback loop).
  const searchParams = useSearchParams();
  useEffect(() => {
    const t = searchParams.get('tab');
    if (t === 'actions' || t === 'conflicts' || t === 'jobs') setTab(t);
  }, [searchParams]);

  const selectTab = (t: Tab) => {
    setTab(t);
    try { window.history.replaceState(null, '', `/activity?tab=${t}`); } catch { /* noop */ }
  };

  const tabs: { id: Tab; label: string }[] = [
    { id: 'jobs', label: 'Jobs' },
    { id: 'actions', label: 'Actions' },
    { id: 'conflicts', label: 'Conflicts' },
  ];

  return (
    /* U14d: the inset pane is overflow-hidden — each route owns its scroll. */
    <div className="min-h-0 flex-1 overflow-y-auto">
    <div className="mx-auto w-full max-w-[1200px] px-6 py-6 space-y-4">
      <header className="flex items-baseline justify-between">
        <h1 className="text-[22px] font-semibold text-[color:var(--text-strong)]">
          Activity
        </h1>
      </header>

      <div className="flex gap-1 border-b border-[color:var(--border-subtle)]">
        {tabs.map(t => {
          const active = tab === t.id;
          return (
            <button
              key={t.id}
              data-testid={`activity-tab-${t.id}`}
              data-active={active}
              onClick={() => selectTab(t.id)}
              className={
                'px-3 py-2 text-sm rounded-t transition-colors -mb-px border-b-2 ' +
                (active
                  ? 'border-[color:var(--accent)] text-[color:var(--accent-fg)] font-semibold'
                  : 'border-transparent text-[color:var(--text-muted)] hover:text-[color:var(--text-strong)]')
              }
            >
              {t.label}
            </button>
          );
        })}
      </div>

      {tab === 'actions' && <ActionsTab />}
      {tab === 'conflicts' && <ConflictsTab />}
      {/* JobsTab reads useSearchParams; prerender needs a boundary. */}
      {tab === 'jobs' && (
        <Suspense fallback={null}>
          <JobsTab />
        </Suspense>
      )}
    </div>
    </div>
  );
}

export default function ActivityPage() {
  // ActivityPageInner reads useSearchParams; prerender needs a boundary.
  return (
    <Suspense fallback={null}>
      <ActivityPageInner />
    </Suspense>
  );
}
