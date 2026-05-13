'use client';

import React from 'react';
import Link from 'next/link';
import { useQuota } from '@/hooks/useQuota';
import { RateLimitCountdown } from './RateLimitCountdown';


/**
 * Sticky strip across the top of the layout when at least one provider
 * is rate-limited. Renders nothing when all providers are healthy.
 *
 * Reads `useQuota`, which polls `/api/quota` every 30s while visible
 * and 5min while hidden. The endpoint returns ONLY unavailable
 * providers, so `data.length > 0` is the visibility gate.
 */
export function QuotaBanner() {
  const { data } = useQuota();
  const unavailable = data ?? [];
  if (unavailable.length === 0) return null;

  return (
    <div
      data-testid="quota-banner"
      role="status"
      className="sticky top-0 z-30 px-4 py-2 bg-amber-100 dark:bg-amber-900/40 border-b border-amber-200 dark:border-amber-800 text-amber-900 dark:text-amber-200 text-sm flex items-center gap-3"
    >
      <span aria-hidden>⏳</span>
      <span className="flex-1">
        {unavailable.length === 1 ? (
          <>
            <strong>{unavailable[0].provider}</strong> is rate-limited —{' '}
            pending jobs will retry{' '}
            {unavailable[0].reset_at
              ? <RateLimitCountdown retryAt={unavailable[0].reset_at} prefix="in " />
              : 'soon'}
            {' '}(actual reset time unknown).
          </>
        ) : (
          <>
            <strong>{unavailable.length} providers</strong> are rate-limited:{' '}
            {unavailable.map((q, i) => (
              <span key={q.provider}>
                {i > 0 ? ', ' : ''}
                {q.provider}
                {q.reset_at && (
                  <> (retry <RateLimitCountdown retryAt={q.reset_at} prefix="in " />)</>
                )}
              </span>
            ))}
            {' '}— pending jobs will retry automatically.
          </>
        )}
      </span>
      <Link
        href="/jobs?status=RATE_LIMITED"
        className="text-xs underline whitespace-nowrap hover:text-amber-700 dark:hover:text-amber-100"
      >
        View affected jobs
      </Link>
    </div>
  );
}
