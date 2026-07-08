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
        <div className="rounded border border-red-300 bg-red-50 dark:bg-red-950/30 dark:border-red-700 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          Couldn&apos;t load: {error}. Retrying automatically…
        </div>
      )}

      {rows.length === 0 && !isLoading ? (
        <div className="rounded border border-dashed border-gray-300 dark:border-gray-700 px-6 py-12 text-center text-sm text-gray-500">
          {emptyText}
        </div>
      ) : (
        <div className="overflow-x-auto rounded border border-gray-200 dark:border-gray-700">
          <table className="w-full text-sm">
            <thead className="bg-gray-50 dark:bg-gray-800/50 text-left text-xs uppercase tracking-wider text-gray-600 dark:text-gray-400">
              <tr>
                {columns.map(col => (
                  <th key={col.key} className={`px-3 py-2 font-medium ${col.className ?? ''}`}>
                    {col.header}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100 dark:divide-gray-800">
              {visible.map((row, i) => (
                <tr
                  key={getRowKey(row, i)}
                  onClick={onRowClick ? () => onRowClick(row) : undefined}
                  className={
                    'hover:bg-gray-50 dark:hover:bg-gray-900/40 ' +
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
              className="w-full border-t border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800/50 px-3 py-2 text-xs font-medium text-blue-600 hover:underline dark:text-blue-400"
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
