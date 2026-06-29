'use client';

import { useEffect } from 'react';
import { useRouter } from 'next/navigation';

/**
 * Jobs moved into the Activity hub (Activity → Jobs tab). This route now
 * redirects there so existing links / bookmarks keep working.
 */
export default function JobsRedirect() {
  const router = useRouter();
  useEffect(() => {
    router.replace('/activity?tab=jobs');
  }, [router]);
  return (
    <div className="max-w-screen-xl mx-auto px-4 py-6 text-sm text-gray-500">
      Redirecting to Activity → Jobs…
    </div>
  );
}
