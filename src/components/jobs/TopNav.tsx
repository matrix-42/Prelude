'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { SettingsMenu } from '@/components/SettingsMenu';


/**
 * Compact nav strip for the durable-job UI surfaces. Renders on
 * every page via the layout. Three slots: Home, Jobs, Schedules.
 *
 * Active route gets an underline. Visible on repo pages too — users
 * mid-wiki need an obvious way to reach /jobs and /schedules without
 * relying on browser-back. The previous "hide on /[owner]/[repo]"
 * rule was the wrong UX call (resolved UI-Q5 in QA_HANDOFF.md).
 */
export function TopNav() {
  const pathname = usePathname() ?? '/';

  // Jobs now lives inside the Activity hub (Activity → Jobs tab), so it's no
  // longer a separate nav item; /jobs redirects to /activity?tab=jobs.
  const items: Array<{ href: string; label: string }> = [
    { href: '/', label: 'Home' },
    { href: '/activity', label: 'Activity' },
    { href: '/schedules', label: 'Schedules' },
    { href: '/stats', label: 'Stats' },
  ];

  return (
    <nav
      data-testid="top-nav"
      className="relative z-20 border-b border-gray-200 dark:border-gray-800 bg-white/80 dark:bg-gray-950/60 backdrop-blur"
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
        <div className="ml-auto">
          <SettingsMenu />
        </div>
      </div>
    </nav>
  );
}
