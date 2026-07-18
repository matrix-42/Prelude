'use client';

import React, { useState } from 'react';
import { Schedule } from '@/types/jobs';
import {
  deleteSchedule,
  updateSchedule,
  useSchedules,
} from '@/hooks/useSchedules';
import { useContextsOptional } from '@/components/ContextsProvider';
import { CronInput } from '@/components/jobs/CronInput';
import { RelativeTime } from '@/components/jobs/RelativeTime';


type EditingState = { id: number; cron: string; valid: boolean } | null;


export default function SchedulesPage() {
  const { data, isLoading, error, refresh } = useSchedules();
  // Sidebar "Auto: ON/OFF" pill reads the contexts listing — nudge it after
  // every schedule mutation so the badge updates immediately (user report
  // 2026-07-18: the green badge never moved without a full reload).
  const refreshContexts = useContextsOptional()?.refresh;
  const [editing, setEditing] = useState<EditingState>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const handleSaveCron = async (s: Schedule, cron: string) => {
    setActionError(null);
    const result = await updateSchedule(s.job_type, s.repo_key, { cron });
    if (!result.ok) {
      setActionError(result.error?.message || result.error?.error || 'save failed');
      return;
    }
    setEditing(null);
    refresh();
    void refreshContexts?.({ silent: true });
  };

  const handleToggleEnabled = async (s: Schedule, next: boolean) => {
    setActionError(null);
    const result = await updateSchedule(s.job_type, s.repo_key, { enabled: next });
    if (!result.ok) {
      setActionError(result.error?.message || result.error?.error || 'toggle failed');
      return;
    }
    refresh();
    void refreshContexts?.({ silent: true });
  };

  const handleDelete = async (s: Schedule) => {
    setActionError(null);
    const ok = await deleteSchedule(s.job_type, s.repo_key);
    if (!ok) {
      setActionError('delete failed');
      return;
    }
    refresh();
    void refreshContexts?.({ silent: true });
  };

  return (
    /* U14d: the inset pane is overflow-hidden — each route owns its scroll. */
    <div className="min-h-0 flex-1 overflow-y-auto">
    <div className="mx-auto w-full max-w-[1200px] px-6 py-6 space-y-4">
      <header className="flex items-baseline justify-between">
        <h1 className="text-[22px] font-semibold text-[color:var(--text-strong)]">
          Schedules
        </h1>
        <span className="text-xs text-[color:var(--text-muted)]">
          {isLoading ? 'Loading...' : data ? `${data.length} schedule${data.length === 1 ? '' : 's'}` : ''}
        </span>
      </header>

      {error && (
        <div data-testid="schedules-error-banner"
             className="rounded border border-[color:var(--danger)]/30 bg-[color:var(--danger-soft)] px-3 py-2 text-sm text-[color:var(--danger-fg)]">
          Couldn&apos;t load schedules: {error}. Retrying automatically…
        </div>
      )}

      {actionError && (
        <div data-testid="schedules-action-error"
             className="rounded border border-[color:var(--danger)]/30 bg-[color:var(--danger-soft)] px-3 py-2 text-sm text-[color:var(--danger-fg)]">
          {actionError}
        </div>
      )}

      {data && data.length === 0 && !isLoading ? (
        <div data-testid="schedules-empty-state"
             className="rounded border border-dashed border-[color:var(--border-default)] px-6 py-12 text-center text-sm text-[color:var(--text-muted)]">
          No schedules. Set up auto-update on a repo&apos;s page.
        </div>
      ) : (
        <div className="overflow-x-auto rounded border border-[color:var(--border-subtle)]">
          <table className="min-w-full divide-y divide-[color:var(--border-subtle)] text-sm">
            <thead className="bg-[color:var(--surface-2)] text-xs uppercase tracking-wider text-[color:var(--text-muted)]">
              <tr>
                <th className="px-3 py-2 text-left">Type</th>
                <th className="px-3 py-2 text-left">Repo</th>
                <th className="px-3 py-2 text-left">Cron</th>
                <th className="px-3 py-2 text-left">Last fired</th>
                <th className="px-3 py-2 text-left">Enabled</th>
                <th className="px-3 py-2"></th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[color:var(--border-subtle)]">
              {(data ?? []).map(s => (
                <tr key={s.id} data-testid="schedule-row"
                    data-job-type={s.job_type}
                    data-repo-key={s.repo_key}>
                  <td className="px-3 py-2 text-xs font-mono">{s.job_type}</td>
                  <td className="px-3 py-2 text-xs font-mono break-all">{s.repo_key}</td>
                  <td className="px-3 py-2">
                    {editing && editing.id === s.id ? (
                      <CronInput
                        value={editing.cron}
                        onChange={cron => setEditing({ ...editing, cron })}
                        onValidityChange={valid => setEditing(e => e ? { ...e, valid } : e)}
                      />
                    ) : (
                      <code data-testid="schedule-cron"
                            className="font-mono text-xs cursor-pointer hover:underline"
                            onClick={() => setEditing({
                              id: s.id, cron: s.cron, valid: true,
                            })}>
                        {s.cron}
                      </code>
                    )}
                  </td>
                  <td className="px-3 py-2 text-xs text-[color:var(--text-muted)]">
                    <RelativeTime iso={s.last_fired} />
                  </td>
                  <td className="px-3 py-2">
                    <input type="checkbox" checked={s.enabled}
                           data-testid="schedule-enabled-toggle"
                           onChange={e => handleToggleEnabled(s, e.target.checked)} />
                  </td>
                  <td className="px-3 py-2 flex flex-wrap gap-1">
                    {editing && editing.id === s.id ? (
                      <>
                        <button type="button"
                                data-testid="schedule-save"
                                disabled={!editing.valid}
                                onClick={() => handleSaveCron(s, editing.cron)}
                                className="px-2 py-0.5 text-xs rounded bg-[color:var(--accent)] text-[color:var(--on-accent)] hover:bg-[color:var(--accent-hover)] disabled:opacity-50">
                          Save
                        </button>
                        <button type="button"
                                data-testid="schedule-cancel-edit"
                                onClick={() => setEditing(null)}
                                className="px-2 py-0.5 text-xs rounded border border-[color:var(--border-default)] hover:bg-[color:var(--surface-hover)]">
                          Cancel
                        </button>
                      </>
                    ) : (
                      <button type="button"
                              data-testid="schedule-delete"
                              onClick={() => {
                                if (confirm(`Delete schedule for ${s.job_type} on ${s.repo_key}?`)) {
                                  handleDelete(s);
                                }
                              }}
                              className="px-2 py-0.5 text-xs rounded border border-[color:var(--danger)]/40 text-[color:var(--danger-fg)] hover:bg-[color:var(--danger-soft)]">
                        Delete
                      </button>
                    )}
                  </td>
                </tr>
              ))}
              {data && data.length === 0 && isLoading && (
                <tr>
                  <td colSpan={6} className="px-3 py-4">
                    <div className="h-4 bg-[color:var(--surface-3)] rounded animate-pulse" />
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
    </div>
  );
}
