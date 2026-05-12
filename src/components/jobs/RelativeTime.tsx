import React, { useEffect, useState } from 'react';

/**
 * Render a relative time ("3m ago", "in 2h") that ticks every minute.
 * Pass any ISO 8601 string. Empty/null renders an em-dash.
 */
export function RelativeTime({
  iso,
  fallback = '—',
}: {
  iso: string | null | undefined;
  fallback?: string;
}) {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 60_000);
    return () => clearInterval(id);
  }, []);

  if (!iso) return <span>{fallback}</span>;

  let then: number;
  try {
    then = Date.parse(iso);
  } catch {
    return <span title={iso}>{fallback}</span>;
  }
  if (Number.isNaN(then)) return <span title={iso}>{fallback}</span>;

  const deltaMs = then - now;
  const text = formatDelta(deltaMs);
  return <span title={iso}>{text}</span>;
}

function formatDelta(deltaMs: number): string {
  const future = deltaMs > 0;
  const abs = Math.abs(deltaMs);
  const s = Math.round(abs / 1000);
  const min = Math.round(s / 60);
  const hr = Math.round(min / 60);
  const day = Math.round(hr / 24);

  let core: string;
  if (s < 60) core = `${s}s`;
  else if (min < 60) core = `${min}m`;
  else if (hr < 48) core = `${hr}h`;
  else core = `${day}d`;

  return future ? `in ${core}` : `${core} ago`;
}
