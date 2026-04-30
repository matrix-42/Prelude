'use client';

import React, { useEffect, useState } from 'react';

/**
 * Countdown to a job's `retry_at` (or any future ISO timestamp).
 *
 * Tick cadence:
 * - When > 1 h remaining: tick every minute (cheap, plenty precise).
 * - When ≤ 1 h remaining: tick every second so the user sees the
 *   timer move and the system feel live.
 * - When already due: shows "resuming…" until the parent re-renders
 *   with a fresh status.
 *
 * Format:
 * - >= 1h: "4h 23m"
 * - < 1h:  "12:34" (mm:ss)
 *
 * Pass `prefix` to inline e.g. "resumes in 4h 23m".
 */
export function RateLimitCountdown({
  retryAt,
  prefix = 'resumes in ',
  duePrefix = 'resuming…',
}: {
  retryAt: string | null | undefined;
  prefix?: string;
  duePrefix?: string;
}) {
  const [now, setNow] = useState(() => Date.now());

  // Track remaining so we can switch tick cadence below the 1h boundary.
  const target = parseSafe(retryAt);
  const deltaMs = target == null ? 0 : target - now;

  useEffect(() => {
    if (target == null) return;
    const remaining = target - Date.now();
    // Idle states: due-or-past (no point ticking) and missing target.
    if (remaining <= 0) return;
    // Sub-1h: 1Hz tick. Otherwise: 60Hz / 60 = 1m tick.
    const intervalMs = remaining <= 60 * 60 * 1000 ? 1000 : 60_000;
    const id = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(id);
    // Re-arm when target or last-tick boundary crosses 1h — `deltaMs`
    // closure stays correct on each render via setInterval below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [target, deltaMs <= 60 * 60 * 1000]);

  if (target == null) return null;

  if (deltaMs <= 0) {
    return (
      <span
        data-testid="rate-limit-countdown"
        data-state="due"
        className="font-mono tabular-nums"
        title={retryAt ?? undefined}
      >
        {duePrefix}
      </span>
    );
  }

  return (
    <span
      data-testid="rate-limit-countdown"
      data-state="counting"
      className="font-mono tabular-nums"
      title={retryAt ?? undefined}
    >
      {prefix}
      {formatRemaining(deltaMs)}
    </span>
  );
}

function parseSafe(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  return Number.isNaN(t) ? null : t;
}

function formatRemaining(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const hr  = Math.floor(totalSec / 3600);
  const min = Math.floor((totalSec % 3600) / 60);
  const sec = totalSec % 60;

  // ≥ 1 hour: coarse "Hh Mm" (no seconds — would be jittery and noisy).
  if (hr >= 1) {
    return `${hr}h ${min.toString().padStart(2, '0')}m`;
  }
  // < 1 hour: precise mm:ss.
  return `${min.toString().padStart(2, '0')}:${sec.toString().padStart(2, '0')}`;
}
