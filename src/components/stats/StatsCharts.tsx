'use client';

/**
 * Lightweight, dependency-free charts for /stats.
 *
 * Div-based (no SVG scaling artifacts, dark-mode friendly via Tailwind):
 *   TimeSeriesChart — grouped vertical bars per time bucket, multi-series
 *   DistBars        — horizontal proportion bars for a categorical breakdown
 */

import React from 'react';

export interface SeriesPoint { bucket: string; count: number }

// Categorical series colors — dataviz-validated CSS tokens (--cat-1..4,
// light+dark steps defined in globals.css). Assigned by fixed index order,
// never cycled by rank.
const PALETTE = [
  { bar: 'bg-[color:var(--cat-1)]', dot: 'bg-[color:var(--cat-1)]' },
  { bar: 'bg-[color:var(--cat-2)]', dot: 'bg-[color:var(--cat-2)]' },
  { bar: 'bg-[color:var(--cat-3)]', dot: 'bg-[color:var(--cat-3)]' },
  { bar: 'bg-[color:var(--cat-4)]', dot: 'bg-[color:var(--cat-4)]' },
];

/** Short label for a bucket key: "2026-07-01" → "7/1", hour → "14:00". */
function bucketLabel(b: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}))?/.exec(b);
  if (!m) return b;
  if (m[4] !== undefined) return `${Number(m[4])}:00`;
  return `${Number(m[2])}/${Number(m[3])}`;
}

export function TimeSeriesChart({ series, labels, testid, height = 160 }: {
  /** metric name → points (buckets may differ per metric; we union them). */
  series: Record<string, SeriesPoint[]>;
  /** metric name → legend label (also fixes display order). */
  labels: Record<string, string>;
  testid?: string;
  height?: number;
}) {
  const names = Object.keys(labels).filter((n) => series[n]);
  const buckets = Array.from(new Set(
    names.flatMap((n) => series[n].map((p) => p.bucket)))).sort();
  const byName: Record<string, Record<string, number>> = {};
  for (const n of names) {
    byName[n] = Object.fromEntries(series[n].map((p) => [p.bucket, p.count]));
  }
  const max = Math.max(1, ...names.flatMap(
    (n) => buckets.map((b) => byName[n][b] ?? 0)));

  if (buckets.length === 0) {
    return (
      <div data-testid={testid}
           className="flex items-center justify-center text-sm text-[color:var(--text-muted)]"
           style={{ height }}>
        No activity in this range.
      </div>
    );
  }

  // At most ~8 x-labels so they never collide.
  const labelEvery = Math.max(1, Math.ceil(buckets.length / 8));

  return (
    <div data-testid={testid}>
      <div className="flex items-end gap-[3px]" style={{ height }}>
        {buckets.map((b) => (
          <div key={b} className="flex-1 flex items-end justify-center gap-[2px] h-full"
               title={`${bucketLabel(b)} — ${names
                 .map((n) => `${labels[n]}: ${byName[n][b] ?? 0}`).join(', ')}`}>
            {names.map((n, i) => {
              const v = byName[n][b] ?? 0;
              return (
                <div key={n}
                     className={`${PALETTE[i % PALETTE.length].bar} rounded-t w-full max-w-[18px] ${v === 0 ? 'opacity-20' : 'opacity-90'}`}
                     style={{ height: `${Math.max(v === 0 ? 1 : 3, Math.round((v / max) * 100))}%` }} />
              );
            })}
          </div>
        ))}
      </div>
      <div className="flex gap-[3px] mt-1 text-xs text-[color:var(--text-muted)]">
        {buckets.map((b, i) => (
          <div key={b} className="flex-1 text-center overflow-hidden whitespace-nowrap">
            {i % labelEvery === 0 ? bucketLabel(b) : ' '}
          </div>
        ))}
      </div>
      <div className="flex flex-wrap gap-4 mt-3 text-sm text-[color:var(--text-muted)]">
        {names.map((n, i) => (
          <span key={n} className="inline-flex items-center gap-1.5">
            <span className={`inline-block w-2.5 h-2.5 rounded-sm ${PALETTE[i % PALETTE.length].dot}`} />
            {labels[n]}
          </span>
        ))}
        <span className="ml-auto tabular-nums">peak {max}</span>
      </div>
    </div>
  );
}

export function DistBars({ data, colorFor, testid }: {
  data: Record<string, number>;
  /** optional per-key bar color class; defaults to a stable palette. */
  colorFor?: (key: string) => string;
  testid?: string;
}) {
  // CR-001 (dataviz non-negotiable): color follows the ENTITY, never its
  // rank. Fix a palette index per key from the data's own key order BEFORE
  // sorting rows for display, so re-ranking never repaints a category.
  const colorIndex = new Map(Object.keys(data).map((k, i) => [k, i]));
  const entries = Object.entries(data).sort((a, b) => b[1] - a[1]);
  const total = entries.reduce((s, [, v]) => s + v, 0);
  if (entries.length === 0 || total === 0) {
    return <p data-testid={testid} className="text-sm text-[color:var(--text-muted)]">Nothing yet.</p>;
  }
  return (
    <div data-testid={testid} className="space-y-2">
      {entries.map(([k, v]) => (
        <div key={k} className="flex items-center gap-2 text-sm">
          <span className="w-36 shrink-0 truncate" title={k}>{k}</span>
          <div className="flex-1 h-4 rounded bg-[color:var(--surface-3)] overflow-hidden">
            <div
              className={`h-full rounded ${colorFor ? colorFor(k) : PALETTE[(colorIndex.get(k) ?? 0) % PALETTE.length].bar} opacity-80`}
              style={{ width: `${Math.max(2, Math.round((v / total) * 100))}%` }} />
          </div>
          <span className="w-14 shrink-0 text-right tabular-nums">
            {v}
            <span className="text-xs text-[color:var(--text-muted)]"> ({Math.round((v / total) * 100)}%)</span>
          </span>
        </div>
      ))}
    </div>
  );
}
