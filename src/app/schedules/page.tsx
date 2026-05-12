'use client';

import React, { useState } from 'react';
import { JobType, Schedule } from '@/types/jobs';
import {
  deleteSchedule,
  updateSchedule,
  useSchedules,
} from '@/hooks/useSchedules';
import { CronInput } from '@/components/jobs/CronInput';
import { RelativeTime } from '@/components/jobs/RelativeTime';


type EditingState = { id: number; cron: string; valid: boolean } | null;


export default function SchedulesPage() {
  const { data, isLoading, error, refresh } = useSchedules();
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
  };

  const handleToggleEnabled = async (s: Schedule, next: boolean) => {
    setActionError(null);
    const result = await updateSchedule(s.job_type, s.repo_key, { enabled: next });
    if (!result.ok) {
      setActionError(result.error?.message || result.error?.error || 'toggle failed');
      return;
    }
    refresh();
  };

  const handleDelete = async (s: Schedule) => {
    setActionError(null);
    const ok = await deleteSchedule(s.job_type, s.repo_key);
    if (!ok) {
      setActionError('delete failed');
      return;
    }
    refresh();
  };

  return (
    <div className="max-w-screen-xl mx-auto px-4 py-6 space-y-4">
      <header className="flex items-baseline justify-between">
        <h1 className="text-xl font-semibold text-gray-800 dark:text-gray-100">
          Schedules
        </h1>
        <span className="text-xs text-gray-500">
          {isLoading ? 'Loading...' : data ? `${data.length} schedule${data.length === 1 ? '' : 's'}` : ''}
        </span>
      </header>

      {error && (
        <div data-testid="schedules-error-banner"
             className="rounded border border-red-300 bg-red-50 dark:bg-red-950/30 dark:border-red-700 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          Couldn&apos;t load schedules: {error}. Retrying automatically…
        </div>
      )}

      {actionError && (
        <div data-testid="schedules-action-error"
             className="rounded border border-red-300 bg-red-50 dark:bg-red-950/30 dark:border-red-700 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          {actionError}
        </div>
      )}

      {data && data.length === 0 && !isLoading ? (
        <div data-testid="schedules-empty-state"
             className="rounded border border-dashed border-gray-300 dark:border-gray-700 px-6 py-12 text-center text-sm text-gray-500">
          No schedules. Set up auto-update on a repo&apos;s page.
        </div>
      ) : (
        <div className="overflow-x-auto rounded border border-gray-200 dark:border-gray-700">
          <table className="min-w-full divide-y divide-gray-200 dark:divide-gray-700 text-sm">
            <thead className="bg-gray-50 dark:bg-gray-800/50 text-xs uppercase tracking-wider text-gray-600 dark:text-gray-400">
              <tr>
                <th className="px-3 py-2 text-left">Type</th>
                <th className="px-3 py-2 text-left">Repo</th>
                <th className="px-3 py-2 text-left">Cron</th>
                <th className="px-3 py-2 text-left">Last fired</th>
                <th className="px-3 py-2 text-left">Enabled</th>
                <th className="px-3 py-2"></th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100 dark:divide-gray-800">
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
                  <td className="px-3 py-2 text-xs text-gray-600 dark:text-gray-400">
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
                                className="px-2 py-0.5 text-xs rounded bg-blue-500 text-white hover:bg-blue-600 disabled:opacity-50">
                          Save
                        </button>
                        <button type="button"
                                data-testid="schedule-cancel-edit"
                                onClick={() => setEditing(null)}
                                className="px-2 py-0.5 text-xs rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-800">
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
                              className="px-2 py-0.5 text-xs rounded border border-red-300 dark:border-red-700 text-red-700 dark:text-red-300 hover:bg-red-50 dark:hover:bg-red-950">
                        Delete
                      </button>
                    )}
                  </td>
                </tr>
              ))}
              {data && data.length === 0 && isLoading && (
                <tr>
                  <td colSpan={6} className="px-3 py-4">
                    <div className="h-4 bg-gray-200 dark:bg-gray-700 rounded animate-pulse" />
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
