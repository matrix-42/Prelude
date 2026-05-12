'use client';

import React from 'react';
import { JobEvent } from '@/types/jobs';
import { useJobEvents, parseEventPayload } from '@/hooks/useJobEvents';
import { RelativeTime } from './RelativeTime';


const KIND_CLASSES: Record<JobEvent['kind'], string> = {
  transition: 'bg-blue-50 text-blue-800 dark:bg-blue-900/30 dark:text-blue-300 border-blue-200 dark:border-blue-800',
  progress:   'bg-gray-50 text-gray-700 dark:bg-gray-800/50 dark:text-gray-300 border-gray-200 dark:border-gray-700',
  rollback:   'bg-amber-50 text-amber-800 dark:bg-amber-900/30 dark:text-amber-300 border-amber-200 dark:border-amber-800',
  error:      'bg-red-50 text-red-800 dark:bg-red-900/30 dark:text-red-300 border-red-200 dark:border-red-800',
  step:       'bg-gray-50 text-gray-700 dark:bg-gray-800/50 dark:text-gray-300 border-gray-200 dark:border-gray-700',
};


function summarizeEvent(event: JobEvent): string {
  const payload = parseEventPayload(event);
  if (event.kind === 'transition' && typeof payload === 'object' && payload !== null) {
    const p = payload as { from?: string; to?: string; reason?: string | null };
    const arrow = p.from && p.to ? `${p.from} → ${p.to}` : '(transition)';
    return p.reason ? `${arrow} — ${p.reason}` : arrow;
  }
  if (event.kind === 'progress' && typeof payload === 'object' && payload !== null) {
    const p = payload as { current_step?: string; pages_completed?: number; pages_total?: number };
    const step = p.current_step ?? '(progress)';
    if (typeof p.pages_completed === 'number' && typeof p.pages_total === 'number' && p.pages_total > 0) {
      return `${step} (${p.pages_completed}/${p.pages_total} pages)`;
    }
    return step;
  }
  return event.kind;
}


export interface EventTimelineProps {
  jobId: string | null;
}


export function EventTimeline({ jobId }: EventTimelineProps) {
  const { data, isLoading, error } = useJobEvents(jobId, 200);

  if (!jobId) return null;
  if (isLoading && !data) {
    return (
      <div data-testid="events-loading" className="text-sm text-gray-500">
        Loading events…
      </div>
    );
  }
  if (error) {
    return (
      <div data-testid="events-error" className="text-sm text-red-600 dark:text-red-400">
        Couldn&apos;t load events: {error}
      </div>
    );
  }
  const events = data ?? [];
  if (events.length === 0) {
    return (
      <div data-testid="events-empty" className="text-sm text-gray-500">
        No events recorded yet.
      </div>
    );
  }

  return (
    <ol
      data-testid="event-timeline"
      className="space-y-1.5"
    >
      {events.map(ev => (
        <li
          key={ev.id}
          data-testid="event-row"
          data-kind={ev.kind}
          className={
            'flex items-start gap-2 px-2 py-1 text-xs border-l-2 ' +
            KIND_CLASSES[ev.kind]
          }
        >
          <span className="font-mono text-[10px] uppercase tracking-wider w-20 shrink-0">
            {ev.kind}
          </span>
          <span className="flex-1">{summarizeEvent(ev)}</span>
          <span className="text-gray-500 shrink-0">
            <RelativeTime iso={ev.ts} />
          </span>
        </li>
      ))}
    </ol>
  );
}
