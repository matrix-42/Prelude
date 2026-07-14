/**
 * Legacy hook, kept for API compatibility with src/app/page.tsx.
 * CR-003 (sidebar-shell A): it now delegates to ContextsProvider instead
 * of running its own /api/wiki/projects fetch — one owner, one cache.
 * The canonical types live in src/lib/contexts.ts.
 */
import { useContexts } from '@/components/ContextsProvider';
import type {
  AutoUpdateStatus,
  ProjectContext,
} from '@/lib/contexts';

export type { AutoUpdateStatus };
export type ProcessedProject = ProjectContext;

export function useProcessedProjects() {
  const { contexts, isLoading, error } = useContexts();
  return { projects: contexts, isLoading, error };
}
