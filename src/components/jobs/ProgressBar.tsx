import React from 'react';

export function ProgressBar({
  pct,
  label,
}: {
  pct: number;
  label?: string;
}) {
  const safe = Math.max(0, Math.min(1, pct || 0));
  const valueNow = Math.round(safe * 100);
  return (
    <div
      role="progressbar"
      aria-valuenow={valueNow}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-label={label ?? 'progress'}
      className="w-full h-1.5 bg-gray-200 dark:bg-gray-700 rounded overflow-hidden"
    >
      <div
        className="h-full bg-blue-500 transition-all duration-300"
        style={{ width: `${valueNow}%` }}
      />
    </div>
  );
}
