'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';


/**
 * Compact nav strip for the durable-job UI surfaces. Renders on every
 * page via the layout. Three slots: Home (logo), Jobs, Schedules.
 *
 * Active route gets an underline. Hidden on /[owner]/[repo]/* deep
 * pages where it would collide with the wiki's existing toolbar —
 * users on those pages can use the back button.
 */
export function TopNav() {
  const pathname = usePathname() ?? '/';

  // Don't render on deep wiki / workshop / slides pages.
  // Top-level routes (/, /jobs, /schedules) get the strip; nested
  // /[owner]/[repo]/... do not.
  if (/^\/[^/]+\/[^/]+(?:\/.*)?$/.test(pathname) && pathname !== '/jobs' && pathname !== '/schedules') {
    return null;
  }

  const items: Array<{ href: string; label: string }> = [
    { href: '/', label: 'Home' },
    { href: '/jobs', label: 'Jobs' },
    { href: '/schedules', label: 'Schedules' },
  ];

  return (
    <nav
      data-testid="top-nav"
      className="border-b border-gray-200 dark:border-gray-800 bg-white/80 dark:bg-gray-950/60 backdrop-blur"
    >
      <div className="max-w-screen-xl mx-auto px-4 py-2 flex items-center gap-4">
        {items.map(item => {
          const active = item.href === '/'
            ? pathname === '/'
            : pathname === item.href || pathname.startsWith(item.href + '/');
          return (
            <Link
              key={item.href}
              href={item.href}
              data-testid={`top-nav-${item.label.toLowerCase()}`}
              data-active={active}
              className={
                'text-sm px-2 py-1 rounded transition-colors ' +
                (active
                  ? 'text-blue-700 dark:text-blue-300 font-semibold underline underline-offset-4'
                  : 'text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-100')
              }
            >
              {item.label}
            </Link>
          );
        })}
      </div>
    </nav>
  );
}
