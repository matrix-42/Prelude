'use client';

import React, { useState } from 'react';
import { ActivityTable, Column } from '@/components/activity/ActivityTable';
import { JobsTable } from '@/components/jobs/JobsTable';
import { useJobs } from '@/hooks/useJobs';
import { useVisiblePolling } from '@/hooks/useVisiblePolling';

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
  last_processed_at: string | null;
  resolution: string | null;
}

function fmtTs(ts: string | null): string {
  if (!ts) return '—';
  const d = new Date(ts);
  return isNaN(d.getTime()) ? ts : d.toLocaleString();
}

// 5-part key is {type}__{owner}__{repo}__b-<hex>__{lang}; show owner/repo.
function repoLabel(k: string | null): string {
  if (!k) return '—';
  const p = k.split('__');
  return p.length >= 3 ? `${p[1]}/${p[2]}` : k;
}

const Badge = ({ children }: { children: React.ReactNode }) => (
  <span className="inline-block rounded bg-gray-100 dark:bg-gray-800 px-1.5 py-0.5 text-xs text-gray-600 dark:text-gray-300">
    {children}
  </span>
);

// ----------------------------------------------------------------- Actions
const ACTION_COLUMNS: Column<AuditEntry>[] = [
  { key: 'ts', header: 'Time', className: 'whitespace-nowrap text-gray-500',
    render: r => fmtTs(r.ts) },
  { key: 'actor', header: 'Actor', render: r => (
      <span className="whitespace-nowrap">
        <Badge>{r.actor_kind}</Badge>
        {r.actor ? <span className="ml-1 text-gray-500">{r.actor}</span> : null}
        {r.via_token ? <span className="ml-1 text-amber-600 dark:text-amber-400">· {r.via_token}</span> : null}
      </span>
    ) },
  { key: 'action', header: 'Action',
    render: r => <code className="text-blue-700 dark:text-blue-300">{r.action}</code> },
  { key: 'repo_key', header: 'Repo', render: r => repoLabel(r.repo_key) },
  { key: 'target', header: 'Target', className: 'max-w-[14rem] truncate',
    render: r => <span title={r.target ?? ''}>{r.target ?? '—'}</span> },
  { key: 'outcome', header: 'Outcome',
    render: r => r.outcome === 'ok'
      ? <span className="text-green-600 dark:text-green-400">ok</span>
      : <span className="text-red-600 dark:text-red-400">{r.outcome}</span> },
  { key: 'detail', header: 'Detail', render: r => {
      const s = JSON.stringify(r.detail);
      return s === '{}' ? '—' : <code className="text-xs text-gray-500">{s}</code>;
    } },
];

function ActionsTab() {
  const { data, isLoading, error } = useVisiblePolling<{ entries: AuditEntry[] }>(
    async (signal) => {
      const r = await fetch('/api/audit?limit=200', { signal });
      if (!r.ok) throw new Error(`/api/audit ${r.status}`);
      return r.json();
    },
    { intervalMs: 10_000 },
  );
  return (
    <ActivityTable
      testid="activity-actions"
      columns={ACTION_COLUMNS}
      rows={data?.entries ?? []}
      getRowKey={r => r.id}
      isLoading={isLoading}
      error={error}
      emptyText="No recorded actions yet."
    />
  );
}

// --------------------------------------------------------------- Conflicts
const CONFLICT_COLUMNS: Column<ConflictRow>[] = [
  { key: 'repo_key', header: 'Repo', render: r => repoLabel(r.repo_key) },
  { key: 'page_id', header: 'Page', className: 'max-w-[14rem] truncate',
    render: r => <span title={r.page_id}>{r.page_id}</span> },
  { key: 'status', header: 'Status', render: r => <Badge>{r.status}</Badge> },
  { key: 'seen_count', header: 'Seen', className: 'text-right',
    render: r => r.seen_count },
  { key: 'last_processed_at', header: 'Last processed',
    className: 'whitespace-nowrap text-gray-500',
    render: r => fmtTs(r.last_processed_at) },
  { key: 'resolution', header: 'Resolution', className: 'max-w-[18rem] truncate',
    render: r => <span title={r.resolution ?? ''} className="text-xs text-gray-500">{r.resolution ?? '—'}</span> },
];

function ConflictsTab() {
  const { data, isLoading, error } = useVisiblePolling<{ conflicts: ConflictRow[] }>(
    async (signal) => {
      const r = await fetch('/api/wiki/conflicts?limit=500', { signal });
      if (!r.ok) throw new Error(`/api/wiki/conflicts ${r.status}`);
      return r.json();
    },
    { intervalMs: 10_000 },
  );
  return (
    <ActivityTable
      testid="activity-conflicts"
      columns={CONFLICT_COLUMNS}
      rows={data?.conflicts ?? []}
      getRowKey={r => r.id}
      isLoading={isLoading}
      error={error}
      emptyText="No conflicts reported — the wiki agrees with the source."
    />
  );
}

// -------------------------------------------------------------------- Jobs
function JobsTab() {
  const { data } = useJobs({ limit: 200 });
  return <JobsTable jobs={data ?? []} />;
}

// ------------------------------------------------------------------- Page
export default function ActivityPage() {
  const [tab, setTab] = useState<Tab>('actions');
  const tabs: { id: Tab; label: string }[] = [
    { id: 'actions', label: 'Actions' },
    { id: 'conflicts', label: 'Conflicts' },
    { id: 'jobs', label: 'Jobs' },
  ];

  return (
    <div className="max-w-screen-xl mx-auto px-4 py-6 space-y-4">
      <header className="flex items-baseline justify-between">
        <h1 className="text-xl font-semibold text-gray-800 dark:text-gray-100">
          Activity
        </h1>
      </header>

      <div className="flex gap-1 border-b border-gray-200 dark:border-gray-800">
        {tabs.map(t => {
          const active = tab === t.id;
          return (
            <button
              key={t.id}
              data-testid={`activity-tab-${t.id}`}
              data-active={active}
              onClick={() => setTab(t.id)}
              className={
                'px-3 py-2 text-sm rounded-t transition-colors -mb-px border-b-2 ' +
                (active
                  ? 'border-blue-600 text-blue-700 dark:text-blue-300 font-semibold'
                  : 'border-transparent text-gray-500 hover:text-gray-800 dark:hover:text-gray-200')
              }
            >
              {t.label}
            </button>
          );
        })}
      </div>

      {tab === 'actions' && <ActionsTab />}
      {tab === 'conflicts' && <ConflictsTab />}
      {tab === 'jobs' && <JobsTab />}
    </div>
  );
}
