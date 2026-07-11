'use client';

import React, { useEffect, useMemo, useState } from 'react';
import { FaChevronDown, FaClock, FaTimes } from 'react-icons/fa';
import { Job, Schedule } from '@/types/jobs';
import { useJobs } from '@/hooks/useJobs';
import {
  deleteSchedule,
  updateSchedule,
  useSchedules,
} from '@/hooks/useSchedules';
import { CronInput } from './CronInput';
import { RelativeTime } from './RelativeTime';
import { StatusBadge } from './StatusBadge';


export interface AutoUpdateCardProps {
  /** Repo this card is scoped to (e.g. "local__alice__myrepo__en"). */
  repoKey: string;
}


type Cadence = 'off' | 'daily' | 'weekly' | 'custom';


function inferCadence(cron: string): { cadence: Cadence; daily?: string; weekly?: { dow: number; time: string } } {
  const parts = cron.trim().split(/\s+/);
  if (parts.length !== 5) return { cadence: 'custom' };
  const [m, h, dom, mon, dow] = parts;
  if (dom === '*' && mon === '*' && dow === '*' && /^\d+$/.test(m) && /^\d+$/.test(h)) {
    return { cadence: 'daily', daily: `${h.padStart(2, '0')}:${m.padStart(2, '0')}` };
  }
  if (dom === '*' && mon === '*' && /^\d+$/.test(dow) && /^\d+$/.test(m) && /^\d+$/.test(h)) {
    return {
      cadence: 'weekly',
      weekly: { dow: parseInt(dow, 10), time: `${h.padStart(2, '0')}:${m.padStart(2, '0')}` },
    };
  }
  return { cadence: 'custom' };
}


function formatCadence(cron: string): string {
  const inf = inferCadence(cron);
  if (inf.cadence === 'daily' && inf.daily) return `Daily at ${inf.daily}`;
  if (inf.cadence === 'weekly' && inf.weekly) {
    const days = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
    return `Weekly on ${days[inf.weekly.dow]} at ${inf.weekly.time}`;
  }
  return cron;
}


function lastRunSummary(jobs: Job[] | null): React.ReactNode {
  if (!jobs || jobs.length === 0) return null;
  const completed = jobs
    .filter(j => j.job_type === 'STALE_UPDATE' && j.status === 'COMPLETED')
    .sort((a, b) =>
      Date.parse(b.completed_at ?? b.created_at)
      - Date.parse(a.completed_at ?? a.created_at),
    );
  if (completed.length === 0) return null;
  const j = completed[0];
  const ts = j.completed_at ?? j.started_at ?? j.created_at;
  const pages = j.progress.pages_completed;
  const pagesText = pages === 0
    ? 'Up to date — no pages required updating'
    : `Refreshed ${pages} page${pages === 1 ? '' : 's'}`;
  return (
    <span>
      Last run <RelativeTime iso={ts} /> — {pagesText}
    </span>
  );
}


export function AutoUpdateCard({ repoKey }: AutoUpdateCardProps) {
  const { data: schedules, refresh: refreshSchedules } = useSchedules();
  const { data: recentJobs, refresh: refreshJobs } = useJobs({
    repo_key: repoKey, job_type: 'STALE_UPDATE', limit: 5,
  });

  const schedule: Schedule | undefined = useMemo(
    () => (schedules ?? []).find(
      s => s.job_type === 'STALE_UPDATE' && s.repo_key === repoKey,
    ),
    [schedules, repoKey],
  );

  const [editing, setEditing] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  // Collapsed by default: the card now lives behind a single trigger
  // button that matches its sidebar siblings; expanding reveals the
  // full status/action panel below.
  const [expanded, setExpanded] = useState(false);

  const isActive = !!schedule && schedule.enabled;

  // A STALE_UPDATE in flight — surfaced in the collapsed trigger so a
  // running update stays visible without expanding the panel.
  const activeJob = (recentJobs ?? []).find(j =>
    ['PENDING', 'RUNNING', 'RATE_LIMITED'].includes(j.status));

  const triggerLabel = isActive
    ? `Auto-update · ${formatCadence(schedule!.cron)}`
    : schedule
      ? 'Auto-update · paused'
      : 'Auto-update · off';

  const panelId = `auto-update-panel-${repoKey}`;

  return (
    <div>
      <button
        type="button"
        data-testid="auto-update-toggle"
        aria-expanded={expanded}
        aria-controls={panelId}
        onClick={() => setExpanded(v => !v)}
        className="flex items-center w-full text-xs px-3 py-2 bg-[var(--background)] text-[var(--foreground)] rounded-md hover:bg-[var(--background)]/80 border border-[var(--border-color)] transition-colors hover:cursor-pointer"
      >
        {/* Leading meaning-icon (scheduled). Status is carried by the
            clock's COLOUR — green when enabled, muted when off/paused —
            so there is no separate status dot cluttering the row. Red is
            deliberately reserved for a real failed run, not for the normal
            "not enabled" state. */}
        <FaClock
          aria-hidden
          className={`shrink-0 ${isActive ? 'text-green-600' : 'text-[var(--muted)]'}`}
        />
        <span className="ml-2 flex-1 min-w-0 truncate text-left">{triggerLabel}</span>
        {activeJob && (
          <span className="ml-2 shrink-0">
            <StatusBadge status={activeJob.status} />
          </span>
        )}
        <FaChevronDown
          className={`ml-2 shrink-0 transition-transform ${expanded ? 'rotate-180' : ''}`}
        />
      </button>

      {expanded && (
        <div
          id={panelId}
          data-testid="auto-update-card"
          data-state={isActive ? 'active' : schedule ? 'paused' : 'off'}
          className="mt-2 rounded border border-gray-200 dark:border-gray-700 p-3 space-y-2"
        >
          {isActive ? (
            <>
              {/* No status line here — the collapsed trigger already shows
                  the cadence + running badge; repeating it in the panel was
                  redundant (user UX feedback 2026-07-10). */}
              <div data-testid="last-run-summary" className="text-xs text-gray-600 dark:text-gray-400">
                {lastRunSummary(recentJobs)}
              </div>

              {/* 2x2 grid so the four actions align in clean columns. "Edit
                  schedule" opens the editor in a MODAL — the narrow sidebar
                  cramped the inline form (user UX feedback 2026-07-10). */}
              <div className="grid grid-cols-2 gap-2">
                <button
                  type="button"
                  data-testid="edit-schedule"
                  onClick={() => setEditing(true)}
                  className="px-3 py-1 text-xs rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-800"
                >
                  Edit schedule
                </button>
                <button
                  type="button"
                  data-testid="run-now"
                  disabled={!!activeJob}
                  onClick={async () => {
                    setActionError(null);
                    const resp = await fetch('/api/jobs/trigger/STALE_UPDATE', {
                      method: 'POST',
                      headers: { 'Content-Type': 'application/json' },
                      body: JSON.stringify({ repo_key: repoKey }),
                    });
                    if (!resp.ok && resp.status !== 200) {
                      const body = await resp.json().catch(() => ({}));
                      setActionError(`run-now failed: ${body?.detail ?? resp.status}`);
                      return;
                    }
                    refreshJobs();
                  }}
                  className="px-3 py-1 text-xs rounded border border-blue-500 text-blue-700 dark:text-blue-300 hover:bg-blue-50 dark:hover:bg-blue-950 disabled:opacity-50"
                >
                  {activeJob ? 'Already running' : 'Run now'}
                </button>
                <button
                  type="button"
                  data-testid="pause-schedule"
                  onClick={async () => {
                    setActionError(null);
                    const result = await updateSchedule('STALE_UPDATE', repoKey, { enabled: false });
                    if (!result.ok) {
                      setActionError(result.error?.message || result.error?.error || 'pause failed');
                      return;
                    }
                    refreshSchedules();
                  }}
                  className="px-3 py-1 text-xs rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-800"
                >
                  Pause
                </button>
                <button
                  type="button"
                  data-testid="delete-schedule"
                  onClick={async () => {
                    setActionError(null);
                    const ok = await deleteSchedule('STALE_UPDATE', repoKey);
                    if (!ok) {
                      setActionError('delete failed');
                      return;
                    }
                    refreshSchedules();
                  }}
                  // Removes THE SCHEDULE ONLY — never the wiki. The old label
                  // "Disable + delete" read as if something bigger got deleted
                  // (user UX feedback 2026-07-10); name the object instead.
                  title="Remove this update schedule. The context itself is not affected."
                  className="px-3 py-1 text-xs rounded border border-red-300 dark:border-red-700 text-red-700 dark:text-red-300 hover:bg-red-50 dark:hover:bg-red-950"
                >
                  Delete schedule
                </button>
              </div>
              {actionError && !editing && (
                <div data-testid="card-error" className="text-xs text-red-600 dark:text-red-400">
                  {actionError}
                </div>
              )}
            </>
          ) : (
            <>
              {/* No duplicate "Auto-update is off" line — the collapsed
                  trigger label already states off/paused (user UX feedback
                  2026-07-10). */}
              <p className="text-xs text-gray-500">
                When on, the wiki refreshes only the pages whose source files
                changed since the last run. Click below to set a cadence.
              </p>
              <button
                type="button"
                data-testid="enable-auto-update"
                onClick={() => setEditing(true)}
                className="px-3 py-1 text-xs rounded border border-blue-500 text-blue-700 dark:text-blue-300 hover:bg-blue-50 dark:hover:bg-blue-950"
              >
                Enable auto-update
              </button>
              {actionError && !editing && (
                <div data-testid="card-error" className="text-xs text-red-600 dark:text-red-400">
                  {actionError}
                </div>
              )}
            </>
          )}
        </div>
      )}

      {/* Schedule editor lives in a modal — the sidebar column is too narrow
          for the cadence form; a dialog gives it room and matches the app's
          other modals (user UX feedback 2026-07-10). */}
      {editing && (
        <ScheduleEditorModal
          initialCron={schedule?.cron ?? '0 2 * * *'}
          // Opening the editor is always to (re)enable: "Edit schedule" on an
          // active one keeps it on, "Enable auto-update" on an off/PAUSED one
          // turns it on. Defaulting to schedule.enabled reopened a paused
          // schedule with the box unchecked, so "Enable" silently saved it
          // still-paused (codex review 2026-07-10). Default on; Pause is the
          // explicit way to disable.
          initialEnabled={true}
          error={actionError}
          onClose={() => { setEditing(false); setActionError(null); }}
          onSave={async (cron, enabled) => {
            setActionError(null);
            const result = await updateSchedule('STALE_UPDATE', repoKey, { cron, enabled });
            if (!result.ok) {
              setActionError(result.error?.message || result.error?.error || 'save failed');
              return;
            }
            setEditing(false);
            refreshSchedules();
          }}
        />
      )}
    </div>
  );
}


function ScheduleEditorModal({
  initialCron,
  initialEnabled,
  error,
  onSave,
  onClose,
}: {
  initialCron: string;
  initialEnabled: boolean;
  error: string | null;
  onSave: (cron: string, enabled: boolean) => Promise<void>;
  onClose: () => void;
}) {
  // Owns the in-flight save so the modal can't be dismissed mid-save (which
  // would unmount ScheduleEditor while its onSave promise is still pending
  // and hide a save error behind the closed dialog) — codex review 2026-07-10.
  const [saving, setSaving] = useState(false);
  const closeIfIdle = () => { if (!saving) onClose(); };
  const handleSave = async (cron: string, enabled: boolean) => {
    setSaving(true);
    try { await onSave(cron, enabled); } finally { setSaving(false); }
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') closeIfIdle(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  });

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50"
      onClick={closeIfIdle}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Update schedule"
        className="bg-[var(--card-bg)] border border-[var(--border-color)] rounded-lg shadow-xl w-full max-w-md mx-4 p-6"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between mb-4">
          <h3 className="text-base font-semibold text-[var(--foreground)] font-serif">
            Update schedule
          </h3>
          <button
            type="button"
            onClick={closeIfIdle}
            disabled={saving}
            aria-label="Close"
            className="text-[var(--muted)] hover:text-[var(--foreground)] disabled:opacity-50"
          >
            <FaTimes />
          </button>
        </div>
        <ScheduleEditor
          initialCron={initialCron}
          initialEnabled={initialEnabled}
          onSave={handleSave}
          onCancel={closeIfIdle}
        />
        {error && (
          <div
            data-testid="schedule-editor-error"
            className="mt-3 text-xs text-red-600 dark:text-red-400"
          >
            {error}
          </div>
        )}
      </div>
    </div>
  );
}


function ScheduleEditor({
  initialCron,
  initialEnabled,
  onSave,
  onCancel,
}: {
  initialCron: string;
  initialEnabled: boolean;
  onSave: (cron: string, enabled: boolean) => Promise<void>;
  onCancel: () => void;
}) {
  const inferred = inferCadence(initialCron);
  const [cadence, setCadence] = useState<Cadence>(inferred.cadence);
  const [dailyTime, setDailyTime] = useState<string>(
    inferred.cadence === 'daily' ? inferred.daily ?? '02:00' : '02:00',
  );
  const [weeklyDow, setWeeklyDow] = useState<number>(
    inferred.cadence === 'weekly' ? inferred.weekly?.dow ?? 0 : 0,
  );
  const [weeklyTime, setWeeklyTime] = useState<string>(
    inferred.cadence === 'weekly' ? inferred.weekly?.time ?? '01:00' : '01:00',
  );
  const [customCron, setCustomCron] = useState<string>(initialCron);
  const [customValid, setCustomValid] = useState(true);
  const [enabled, setEnabled] = useState(initialEnabled);
  const [pending, setPending] = useState(false);

  function compose(): string {
    if (cadence === 'daily') {
      const [h, m] = dailyTime.split(':');
      return `${parseInt(m, 10)} ${parseInt(h, 10)} * * *`;
    }
    if (cadence === 'weekly') {
      const [h, m] = weeklyTime.split(':');
      return `${parseInt(m, 10)} ${parseInt(h, 10)} * * ${weeklyDow}`;
    }
    return customCron;
  }

  const composed = compose();
  const canSave = (cadence !== 'custom' || customValid) && !pending;

  return (
    <div data-testid="schedule-editor" className="space-y-2 text-sm">
      <fieldset className="space-y-1">
        <legend className="text-xs uppercase tracking-wider text-gray-500">Cadence</legend>
        <label className="flex items-center gap-2">
          <input type="radio" name="cadence" checked={cadence === 'off'}
                 onChange={() => setCadence('off')}
                 data-testid="cadence-off" />
          Off
        </label>
        <label className="flex items-center gap-2">
          <input type="radio" name="cadence" checked={cadence === 'daily'}
                 onChange={() => setCadence('daily')}
                 data-testid="cadence-daily" />
          Daily at
          <input type="time" value={dailyTime}
                 onChange={e => setDailyTime(e.target.value)}
                 onFocus={() => setCadence('daily')}
                 disabled={cadence !== 'daily'}
                 className="px-1 py-0.5 border border-gray-300 dark:border-gray-600 rounded text-xs"
                 data-testid="daily-time" />
          local time
        </label>
        <label className="flex items-center gap-2">
          <input type="radio" name="cadence" checked={cadence === 'weekly'}
                 onChange={() => setCadence('weekly')}
                 data-testid="cadence-weekly" />
          Weekly on
          <select value={weeklyDow}
                  onChange={e => setWeeklyDow(parseInt(e.target.value, 10))}
                  onFocus={() => setCadence('weekly')}
                  disabled={cadence !== 'weekly'}
                  data-testid="weekly-dow"
                  className="px-1 py-0.5 border border-gray-300 dark:border-gray-600 rounded text-xs">
            <option value={0}>Sunday</option>
            <option value={1}>Monday</option>
            <option value={2}>Tuesday</option>
            <option value={3}>Wednesday</option>
            <option value={4}>Thursday</option>
            <option value={5}>Friday</option>
            <option value={6}>Saturday</option>
          </select>
          at
          <input type="time" value={weeklyTime}
                 onChange={e => setWeeklyTime(e.target.value)}
                 onFocus={() => setCadence('weekly')}
                 disabled={cadence !== 'weekly'}
                 data-testid="weekly-time"
                 className="px-1 py-0.5 border border-gray-300 dark:border-gray-600 rounded text-xs" />
          local time
        </label>
        <label className="flex items-start gap-2">
          <input type="radio" name="cadence" checked={cadence === 'custom'}
                 onChange={() => setCadence('custom')}
                 data-testid="cadence-custom" className="mt-1.5" />
          <div className="flex-1">
            <span>Custom:</span>
            <CronInput
              value={customCron}
              onChange={(v) => { setCustomCron(v); setCadence('custom'); }}
              onValidityChange={setCustomValid}
            />
          </div>
        </label>
      </fieldset>

      <p className="text-xs text-gray-500">
        Auto-update reads commits since the last run and refreshes only
        the pages whose source files changed. To rebuild the wiki from
        scratch, click &quot;Regenerate wiki&quot; on the main repo card.
      </p>

      <div className="flex items-center gap-2 pt-1">
        <button
          type="button"
          data-testid="schedule-save"
          disabled={!canSave}
          onClick={async () => {
            setPending(true);
            try {
              await onSave(composed, cadence === 'off' ? false : enabled);
            } finally {
              setPending(false);
            }
          }}
          className="px-3 py-1 text-xs rounded border border-blue-500 bg-blue-500 text-white hover:bg-blue-600 disabled:opacity-50"
        >
          {pending ? 'Saving...' : 'Save'}
        </button>
        <button
          type="button"
          data-testid="schedule-cancel-edit"
          disabled={pending}
          onClick={onCancel}
          className="px-3 py-1 text-xs rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-800 disabled:opacity-50"
        >
          Cancel
        </button>
        <span className="ml-auto text-xs text-gray-500">
          → cron <code className="font-mono">{composed}</code>
        </span>
        <label className="text-xs flex items-center gap-1">
          <input
            type="checkbox"
            checked={enabled}
            onChange={e => setEnabled(e.target.checked)}
            data-testid="schedule-enabled"
          />
          enabled
        </label>
      </div>
    </div>
  );
}
