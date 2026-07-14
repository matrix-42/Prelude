'use client';

import { Suspense, useEffect } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';

/**
 * Jobs moved into the Activity hub (Activity → Jobs tab). This route now
 * redirects there so existing links / bookmarks keep working — and the
 * incoming query parameters (status filters, selected job id, …) ride
 * along instead of being dropped (sidebar-shell Phase A fix).
 */
function JobsRedirectInner() {
  const router = useRouter();
  const searchParams = useSearchParams();
  useEffect(() => {
    const qs = new URLSearchParams(searchParams.toString());
    qs.set('tab', 'jobs');
    router.replace(`/activity?${qs.toString()}`);
  }, [router, searchParams]);
  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="max-w-screen-xl mx-auto px-4 py-6 text-sm text-[color:var(--text-muted)]">
        Redirecting to Activity → Jobs…
      </div>
    </div>
  );
}

export default function JobsRedirect() {
  // useSearchParams requires a Suspense boundary during prerender.
  return (
    <Suspense fallback={null}>
      <JobsRedirectInner />
    </Suspense>
  );
}
