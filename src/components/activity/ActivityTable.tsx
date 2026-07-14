'use client';

import React from 'react';

export interface Column<T> {
  key: string;
  header: string;
  /** Custom cell renderer; defaults to String(row[key]). */
  render?: (row: T) => React.ReactNode;
  className?: string;
}

interface ActivityTableProps<T> {
  columns: Column<T>[];
  rows: T[];
  getRowKey: (row: T, index: number) => string | number;
  onRowClick?: (row: T) => void;
  isLoading?: boolean;
  error?: string | null;
  emptyText?: string;
  testid?: string;
  /** Collapse to this many rows with a Show-all toggle. Default 10; 0 = no cap. */
  initialLimit?: number;
}

/**
 * Generic, column-driven table shared by the Activity tabs (Actions,
 * Conflicts) and the per-repo Activity panel. Matches the visual idiom of
 * the Jobs/Schedules views.
 */
export function ActivityTable<T>({
  columns, rows, getRowKey, onRowClick, isLoading, error,
  emptyText = 'Nothing yet.', testid, initialLimit = 10,
}: ActivityTableProps<T>) {
  const [expanded, setExpanded] = React.useState(false);
  const capped = initialLimit > 0 && !expanded && rows.length > initialLimit;
  const visible = capped ? rows.slice(0, initialLimit) : rows;
  return (
    <div className="space-y-3" data-testid={testid}>
      {error && (
        <div className="rounded border border-[color:var(--danger)]/30 bg-[color:var(--danger-soft)] px-3 py-2 text-sm text-[color:var(--danger-fg)]">
          Couldn&apos;t load: {error}. Retrying automatically…
        </div>
      )}

      {rows.length === 0 && !isLoading ? (
        <div className="rounded border border-dashed border-[color:var(--border-default)] px-6 py-12 text-center text-sm text-[color:var(--text-muted)]">
          {emptyText}
        </div>
      ) : (
        <div className="overflow-x-auto rounded border border-[color:var(--border-subtle)]">
          <table className="w-full text-sm">
            <thead className="bg-[color:var(--surface-2)] text-left text-xs uppercase tracking-wider text-[color:var(--text-muted)]">
              <tr>
                {columns.map(col => (
                  <th key={col.key} className={`px-3 py-2 font-medium ${col.className ?? ''}`}>
                    {col.header}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-[color:var(--border-subtle)]">
              {visible.map((row, i) => (
                <tr
                  key={getRowKey(row, i)}
                  onClick={onRowClick ? () => onRowClick(row) : undefined}
                  className={
                    'hover:bg-[color:var(--surface-hover)] ' +
                    (onRowClick ? 'cursor-pointer' : '')
                  }
                >
                  {columns.map(col => (
                    <td key={col.key} className={`px-3 py-2 align-top ${col.className ?? ''}`}>
                      {col.render
                        ? col.render(row)
                        : String((row as Record<string, unknown>)[col.key] ?? '')}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
          {(capped || (expanded && rows.length > initialLimit)) && (
            <button
              type="button"
              onClick={() => setExpanded(v => !v)}
              className="w-full border-t border-[color:var(--border-subtle)] bg-[color:var(--surface-2)] px-3 py-2 text-xs font-medium text-[color:var(--accent-fg)] hover:underline"
            >
              {capped
                ? `Show all ${rows.length} ↓  (showing ${initialLimit})`
                : 'Show less ↑'}
            </button>
          )}
        </div>
      )}
    </div>
  );
}
