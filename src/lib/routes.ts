/**
 * Typed global-navigation configuration for the sidebar shell (Phase A).
 * One place decides what the upper navigation contains and how the
 * active route is matched — components render from this, never from
 * hardcoded href lists.
 *
 * Decided IA (user, 2026-07-12): Statistics / Activity / Schedules in
 * the upper section; Jobs lives INSIDE Activity as a tab; no Home row.
 */
import type { IconType } from 'react-icons';
import { LuChartNoAxesColumn, LuListChecks, LuClock } from 'react-icons/lu';

export interface NavDestination {
  key: 'statistics' | 'activity' | 'schedules';
  label: string;
  href: string;
  icon: IconType;
  /** True when this destination owns the given pathname. */
  isActive: (pathname: string) => boolean;
}

export const UPPER_NAV: NavDestination[] = [
  {
    key: 'statistics',
    label: 'Statistics',
    href: '/stats',
    icon: LuChartNoAxesColumn,
    isActive: (p) => p === '/stats' || p.startsWith('/stats/'),
  },
  {
    key: 'activity',
    label: 'Activity',
    href: '/activity',
    icon: LuListChecks,
    // /jobs is a compatibility redirect into Activity's Jobs tab.
    isActive: (p) =>
      p === '/activity' || p.startsWith('/activity/') || p === '/jobs',
  },
  {
    key: 'schedules',
    label: 'Schedules',
    href: '/schedules',
    icon: LuClock,
    isActive: (p) => p === '/schedules' || p.startsWith('/schedules/'),
  },
];

/** Jobs deep links target the Activity tab; params ride along intact. */
export function jobsHref(params?: Record<string, string>): string {
  const qs = new URLSearchParams({ tab: 'jobs', ...(params ?? {}) });
  return `/activity?${qs.toString()}`;
}
