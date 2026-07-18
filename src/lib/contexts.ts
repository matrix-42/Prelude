/**
 * Shared context (onboarded wiki) types, identity helpers, and the ONE
 * canonical URL builder. Phase A of the sidebar-shell redesign: the
 * sidebar rows, the management page, deletion, and navigation must all
 * agree on identity — a context is (owner, repo, branch, subfolder),
 * never just owner/repo.
 *
 * The type is the superset previously duplicated between
 * src/hooks/useProcessedProjects.ts and src/components/ProcessedProjects.tsx.
 */
import type { GitInfo } from '@/components/GitBanner';

export interface AutoUpdateStatus {
  enabled: boolean;
  cron?: string;
  next_run_at?: string;
  last_run_at?: string;
  last_run_status?: string;
}

export interface ProjectContext {
  id: string;
  owner: string;
  repo: string;
  name: string;
  repo_type: string;
  submittedAt: number;
  language: string;
  /** Branch identity; required by delete, optional in old payloads. */
  branch?: string | null;
  /** Subfolder scope: null/'' = whole-repo wiki. */
  subfolder?: string | null;
  title?: string;
  description?: string;
  git?: GitInfo | null;
  repo_url?: string;
  local_path?: string;
  auto_update?: AutoUpdateStatus | null;
  token_state?: string | null;
  token_days_left?: number | null;
  page_count?: number | null;
  /** An active GENERATE_WIKI job exists for this wiki (onboarding or
   *  regenerate in flight). Drives the sidebar card's Generating badge. */
  generating?: boolean;
  /** Live pages_completed of that job (may exceed the initial estimate). */
  generating_pages?: number | null;
  /** That job is currently RATE_LIMITED (paused, will auto-resume). */
  generating_paused?: boolean;
  module_count?: number | null;
  faq_count?: number | null;
}

/**
 * Frontend mirror of the backend's canonical subfolder identity
 * (api/job_model.py normalize_subfolder): '\' → '/', drop empty and '.'
 * segments (collapses `./a//b/` → `a/b`), NFC. U14L-003: applied wherever a
 * subfolder enters frontend identity (context keys, hrefs, URL params) so a
 * hand-typed alias URL can never register a second identity for the same
 * wiki. Values the backend REJECTS (absolute paths, '..') are returned
 * as-trimmed — the backend 400s them, so they never persist as identity.
 */
export function normalizeSubfolder(raw: string | null | undefined): string {
  const s = (raw ?? '').trim().normalize('NFC').replace(/\\/g, '/');
  if (!s) return '';
  const stripped = s.replace(/^\/+|\/+$/g, '');
  if (/^[A-Za-z]:/.test(s) || (s.startsWith('/') && stripped)) return s;
  const parts = stripped.split('/').filter((p) => p !== '' && p !== '.');
  if (parts.some((p) => p === '..')) return s;
  return parts.join('/');
}

/**
 * The "open this wiki" URL. Identity params (branch, subfolder) are
 * appended only when present; an empty subfolder adds NOTHING — a
 * whole-repo entry's URL stays byte-identical to the pre-subfolder
 * contract (golden-flow requirement).
 */
export function contextHref(p: ProjectContext): string {
  const sub = normalizeSubfolder(p.subfolder);
  return (
    // U14L-004: local folder names can contain spaces/#/?/Unicode — encode
    // the path segments (matches the onboarding form's destination builder).
    `/${encodeURIComponent(p.owner)}/${encodeURIComponent(p.repo)}?type=${p.repo_type}&language=${p.language}` +
    `${p.branch ? `&branch=${encodeURIComponent(p.branch)}` : ''}` +
    `${sub ? `&subfolder=${encodeURIComponent(sub)}` : ''}` +
    `${p.repo_url ? `&repo_url=${encodeURIComponent(p.repo_url)}` : ''}` +
    `${p.local_path ? `&local_path=${encodeURIComponent(p.local_path)}` : ''}`
  );
}

/**
 * Full persisted identity — the ONLY correct way to compare contexts.
 * CR-202: repo_type and language are identity dimensions on the backend
 * (two contexts may differ only by type or language), so they belong in
 * the key. Prefer the backend `id` as a React list key when present.
 */
export function contextKey(p: {
  owner: string;
  repo: string;
  repo_type?: string;
  language?: string;
  branch?: string | null;
  subfolder?: string | null;
}): string {
  return [
    (p.repo_type ?? '').trim(),
    p.owner,
    p.repo,
    (p.language ?? '').trim(),
    (p.branch ?? '').trim(),
    normalizeSubfolder(p.subfolder),
  ].join('\u0000');
}

/**
 * Derive the full context identity key from a repo-page URL, applying the
 * SAME fallback rules the repo page uses (CR-101): language defaults to
 * 'en'; repo_type defaults from the repo_url hostname (bitbucket/gitlab,
 * else github) when '?type=' is absent. Kept here so AppSidebar's panel
 * gate and the page's registration key can never drift apart.
 */
export function deriveUrlContextKey(
  owner: string,
  repo: string,
  params: URLSearchParams,
): string {
  const language = params.get('language') || 'en';
  const repoUrl = params.get('repo_url')
    ? decodeURIComponent(params.get('repo_url') || '')
    : undefined;
  let host = '';
  if (repoUrl) {
    try {
      host = new URL(repoUrl).hostname.toLowerCase();
    } catch {
      host = '';
    }
  }
  const repoType =
    params.get('type') ||
    (host.includes('bitbucket')
      ? 'bitbucket'
      : host.includes('gitlab')
        ? 'gitlab'
        : 'github');
  return contextKey({
    owner,
    repo,
    repo_type: repoType,
    language,
    branch: (params.get('branch') || '').trim() || null,
    subfolder: normalizeSubfolder(params.get('subfolder')) || null,
  });
}

/** Two-line sidebar identity: line 1 owner/repo, line 2 branch · subfolder. */
export function contextScopeLine(p: ProjectContext): string {
  const parts = [(p.branch ?? '').trim(), normalizeSubfolder(p.subfolder)].filter(
    Boolean,
  );
  return parts.join(' · ');
}
