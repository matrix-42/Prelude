'use client';

import React from 'react';
import { JobEvent } from '@/types/jobs';
import { useJobEvents, parseEventPayload } from '@/hooks/useJobEvents';
import { RelativeTime } from './RelativeTime';


const KIND_CLASSES: Record<JobEvent['kind'], string> = {
  transition: 'bg-[color:var(--info-soft)] text-[color:var(--info-fg)] border-[color:var(--info)]',
  progress:   'bg-[color:var(--surface-2)] text-[color:var(--text-default)] border-[color:var(--border-subtle)]',
  rollback:   'bg-[color:var(--warning-soft)] text-[color:var(--warning-fg)] border-[color:var(--warning)]',
  error:      'bg-[color:var(--danger-soft)] text-[color:var(--danger-fg)] border-[color:var(--danger)]',
  step:       'bg-[color:var(--surface-2)] text-[color:var(--text-default)] border-[color:var(--border-subtle)]',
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
      <div data-testid="events-loading" className="text-sm text-[color:var(--text-muted)]">
        Loading events…
      </div>
    );
  }
  if (error) {
    return (
      <div data-testid="events-error" className="text-sm text-[color:var(--danger-fg)]">
        Couldn&apos;t load events: {error}
      </div>
    );
  }
  const events = data ?? [];
  if (events.length === 0) {
    return (
      <div data-testid="events-empty" className="text-sm text-[color:var(--text-muted)]">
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
          <span className="text-[color:var(--text-muted)] shrink-0">
            <RelativeTime iso={ev.ts} />
          </span>
        </li>
      ))}
    </ol>
  );
}
