'use client';

import React, { useState, useEffect, useMemo } from 'react';
import Link from 'next/link';
import { FaTimes, FaTh, FaList, FaGithub, FaGitlab, FaBitbucket, FaFolder } from 'react-icons/fa';
import GitBanner, { GitInfo } from './GitBanner';

interface AutoUpdateStatus {
  enabled: boolean;
  cron?: string;
  next_run_at?: string;
  last_run_at?: string;
  last_run_status?: string;
}

// Interface should match the structure from the API
interface ProcessedProject {
  id: string;
  owner: string;
  repo: string;
  name: string;
  repo_type: string;
  submittedAt: number;
  language: string;
  // Phase 4 E: branch identity carried through the listing so the
  // delete + navigate paths can address the right (repo, branch) wiki.
  branch?: string | null;
  // P5: subfolder scope. null/"" ⇒ whole-repo wiki; a non-empty value is
  // the subfolder this wiki is rooted at. Drives a distinct card, the
  // `?subfolder=` open link, and scoped delete.
  subfolder?: string | null;
  title?: string;
  description?: string;
  git?: GitInfo | null;
  repo_url?: string;
  local_path?: string;
  auto_update?: AutoUpdateStatus | null;
  // Token-expiry design (danger zone D9): additive fields — absent/null
  // for wikis without a stored token, so old payloads render unchanged.
  token_state?: string | null;
  token_days_left?: number | null;
  // Card stat chips (2026-07-10): additive counts from the listing API.
  // Absent/null ⇒ the card omits that stat. `module_count` is null for a
  // single-module/whole-repo wiki (shown only when > 1).
  page_count?: number | null;
  module_count?: number | null;
  faq_count?: number | null;
}

interface ProcessedProjectsProps {
  showHeader?: boolean;
  maxItems?: number;
  className?: string;
  messages?: Record<string, Record<string, string>>; // Translation messages with proper typing
}

// ── Card helpers ────────────────────────────────────────────────────────
/** Relative "time ago" for a card's freshness line (browser clock). */
function timeAgo(iso?: string | null): string | null {
  if (!iso) return null;
  const t = new Date(iso).getTime();
  if (isNaN(t)) return null;
  const h = Math.round((Date.now() - t) / 3_600_000);
  if (h < 1) return 'just now';
  if (h < 24) return `${h}h ago`;
  const d = Math.round(h / 24);
  if (d < 30) return `${d}d ago`;
  const mo = Math.round(d / 30);
  if (mo < 12) return `${mo}mo ago`;
  return `${Math.round(mo / 12)}y ago`;
}

/** Human cadence from a 5-field cron ("daily 14:00", "Mon 09:30"), or the
 *  raw cron when it isn't a simple daily/weekly pattern. */
function formatCadence(cron?: string | null): string | null {
  if (!cron) return null;
  const p = cron.trim().split(/\s+/);
  if (p.length !== 5) return cron;
  const [m, h, dom, mon, dow] = p;
  if (!/^\d+$/.test(m) || !/^\d+$/.test(h)) return cron;
  const hhmm = `${h.padStart(2, '0')}:${m.padStart(2, '0')}`;
  if (dom === '*' && mon === '*' && dow === '*') return `daily ${hhmm}`;
  if (dom === '*' && mon === '*' && /^\d+$/.test(dow)) {
    const days = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
    return `${days[Number(dow)] ?? dow} ${hhmm}`;
  }
  return cron;
}

/** Platform glyph for the type chip. DISPLAY only, derived from the stored
 *  repo_type — never changes identity (existing github-typed wikis keep
 *  their icon; no migration). `web`/unknown render no icon. */
function PlatformIcon({ type }: { type: string }) {
  switch (type.toLowerCase()) {
    case 'github': return <FaGithub className="shrink-0" aria-hidden />;
    case 'gitlab': return <FaGitlab className="shrink-0" aria-hidden />;
    case 'bitbucket': return <FaBitbucket className="shrink-0" aria-hidden />;
    case 'local': return <FaFolder className="shrink-0" aria-hidden />;
    default: return null;
  }
}

export default function ProcessedProjects({ 
  showHeader = true, 
  maxItems, 
  className = "",
  messages 
}: ProcessedProjectsProps) {
  const [projects, setProjects] = useState<ProcessedProject[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [viewMode, setViewMode] = useState<'card' | 'list'>('card');

  // Default messages fallback
  const defaultMessages = {
    title: 'Generated Contexts',
    searchPlaceholder: 'Search projects by name, owner, or repository...',
    noProjects: 'No projects found in the server cache. The cache might be empty or the server encountered an issue.',
    noSearchResults: 'No projects match your search criteria.',
    processedOn: 'Processed on:',
    loadingProjects: 'Loading projects...',
    errorLoading: 'Error loading projects:',
    backToHome: 'Back to Home'
  };

  const t = (key: string) => {
    if (messages?.projects?.[key]) {
      return messages.projects[key];
    }
    return defaultMessages[key as keyof typeof defaultMessages] || key;
  };

  // Build the "open this wiki" URL. Identity params (branch, subfolder) are
  // appended only when present; an empty subfolder adds NOTHING (a
  // whole-repo entry's URL is byte-identical to the pre-feature one).
  const projectHref = (project: ProcessedProject): string => {
    const sub = (project.subfolder ?? '').trim();
    return `/${project.owner}/${project.repo}?type=${project.repo_type}&language=${project.language}`
      + `${project.branch ? `&branch=${encodeURIComponent(project.branch)}` : ''}`
      + `${sub ? `&subfolder=${encodeURIComponent(sub)}` : ''}`
      + `${project.repo_url ? `&repo_url=${encodeURIComponent(project.repo_url)}` : ''}`
      + `${project.local_path ? `&local_path=${encodeURIComponent(project.local_path)}` : ''}`;
  };

  useEffect(() => {
    const fetchProjects = async () => {
      setIsLoading(true);
      setError(null);
      try {
        const response = await fetch('/api/wiki/projects');
        if (!response.ok) {
          throw new Error(`Failed to fetch projects: ${response.statusText}`);
        }
        const data = await response.json();
        if (data.error) {
          throw new Error(data.error);
        }
        setProjects(data as ProcessedProject[]);
      } catch (e: unknown) {
        console.error("Failed to load projects from API:", e);
        const message = e instanceof Error ? e.message : "An unknown error occurred.";
        setError(message);
        setProjects([]);
      } finally {
        setIsLoading(false);
      }
    };

    fetchProjects();
  }, []);

  // Filter projects based on search query
  const filteredProjects = useMemo(() => {
    if (!searchQuery.trim()) {
      return maxItems ? projects.slice(0, maxItems) : projects;
    }

    const query = searchQuery.toLowerCase();
    const filtered = projects.filter(project => 
      project.name.toLowerCase().includes(query) ||
      project.owner.toLowerCase().includes(query) ||
      project.repo.toLowerCase().includes(query) ||
      project.repo_type.toLowerCase().includes(query)
    );

    return maxItems ? filtered.slice(0, maxItems) : filtered;
  }, [projects, searchQuery, maxItems]);

  const clearSearch = () => {
    setSearchQuery('');
  };

  const handleDelete = async (project: ProcessedProject) => {
    if (!confirm(`Are you sure you want to delete project ${project.name}?`)) {
      return;
    }
    // Phase 4 E: branch is REQUIRED by the backend. Every wiki has a
    // human-readable branch in the listing (defaults are populated by
    // the backend); refuse to send the request without one rather than
    // letting it 400.
    const branch = (project.branch ?? '').trim();
    if (!branch) {
      alert(
        `Cannot delete project ${project.name}: the server returned no branch ` +
        `for this entry. Re-onboard the repo so its branch metadata is recorded.`,
      );
      return;
    }
    // P5: scope the delete to the entry's subfolder so deleting a scoped
    // wiki targets the right one and never a sibling (whole-repo or another
    // subfolder). Empty ⇒ omitted (whole-repo delete, byte-identical).
    const sub = (project.subfolder ?? '').trim();
    try {
      const response = await fetch('/api/wiki/projects', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          owner: project.owner,
          repo: project.repo,
          repo_type: project.repo_type,
          language: project.language,
          branch,
          ...(sub ? { subfolder: sub } : {}),
        }),
      });
      if (!response.ok) {
        const errorBody = await response.json().catch(() => ({ error: response.statusText }));
        throw new Error(errorBody.error || response.statusText);
      }
      setProjects(prev => prev.filter(p => p.id !== project.id));
    } catch (e: unknown) {
      console.error('Failed to delete project:', e);
      alert(`Failed to delete project: ${e instanceof Error ? e.message : 'Unknown error'}`);
    }
  };

  return (
    <div className={`${className}`}>
      {showHeader && (
        <header className="mb-6">
          <div className="flex items-center justify-between">
            <h1 className="text-3xl font-bold text-[var(--accent-primary)]">{t('title')}</h1>
            <Link href="/" className="text-[var(--accent-primary)] hover:underline">
              {t('backToHome')}
            </Link>
          </div>
        </header>
      )}

      {/* Search Bar and View Toggle */}
      <div className="mb-6 flex flex-col sm:flex-row gap-4">
        {/* Search Bar */}
        <div className="relative flex-1">
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder={t('searchPlaceholder')}
            className="input-japanese block w-full pl-4 pr-12 py-2.5 border border-[var(--border-color)] rounded-lg bg-[var(--background)] text-[var(--foreground)] placeholder:text-[var(--muted)] focus:outline-none focus:border-[var(--accent-primary)] focus:ring-1 focus:ring-[var(--accent-primary)]"
          />
          {searchQuery && (
            <button
              onClick={clearSearch}
              className="absolute inset-y-0 right-0 flex items-center pr-3 text-[var(--muted)] hover:text-[var(--foreground)] transition-colors"
            >
              <FaTimes className="h-4 w-4" />
            </button>
          )}
        </div>

        {/* View Toggle */}
        <div className="flex items-center bg-[var(--background)] border border-[var(--border-color)] rounded-lg p-1">
          <button
            onClick={() => setViewMode('card')}
            className={`p-2 rounded transition-colors ${
              viewMode === 'card'
                ? 'bg-[var(--accent-primary)] text-white'
                : 'text-[var(--muted)] hover:text-[var(--foreground)] hover:bg-[var(--card-bg)]'
            }`}
            title="Card View"
          >
            <FaTh className="h-4 w-4" />
          </button>
          <button
            onClick={() => setViewMode('list')}
            className={`p-2 rounded transition-colors ${
              viewMode === 'list'
                ? 'bg-[var(--accent-primary)] text-white'
                : 'text-[var(--muted)] hover:text-[var(--foreground)] hover:bg-[var(--card-bg)]'
            }`}
            title="List View"
          >
            <FaList className="h-4 w-4" />
          </button>
        </div>
      </div>

      {isLoading && <p className="text-[var(--muted)]">{t('loadingProjects')}</p>}
      {error && <p className="text-[var(--highlight)]">{t('errorLoading')} {error}</p>}

      {!isLoading && !error && filteredProjects.length > 0 && (
        <div className={viewMode === 'card' ? 'grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4' : 'space-y-2'}>
            {filteredProjects.map((project) => (
            viewMode === 'card' ? (
              <div key={project.id} className="relative p-4 border border-[var(--border-color)] rounded-lg bg-[var(--card-bg)] shadow-sm hover:shadow-md transition-all duration-200 hover:scale-[1.02]">
                <button
                  type="button"
                  onClick={() => handleDelete(project)}
                  className="absolute top-2 right-2 text-[var(--muted)] hover:text-[var(--foreground)]"
                  title="Delete project"
                >
                  <FaTimes className="h-4 w-4" />
                </button>
                <Link
                  href={projectHref(project)}
                  className="block"
                >
                  <h3 className="text-lg font-semibold text-[var(--link-color)] hover:underline mb-2 line-clamp-2">
                    {project.title || project.name}
                    {project.subfolder && (
                      <span className="text-[var(--muted)] font-normal"> &rsaquo; {project.subfolder}</span>
                    )}
                  </h3>
                  <div className="flex flex-wrap gap-2 mb-2">
                    <span className="inline-flex items-center gap-1 px-2 py-1 text-xs bg-[var(--accent-primary)]/10 text-[var(--accent-primary)] rounded-full border border-[var(--accent-primary)]/20">
                      <PlatformIcon type={project.repo_type} />
                      {project.repo_type}
                    </span>
                    <span className="px-2 py-1 text-xs bg-[var(--background)] text-[var(--muted)] rounded-full border border-[var(--border-color)]">
                      {project.language}
                    </span>
                    {/* Subfolder scope chip — makes a subfolder-scoped wiki
                        visually distinct from the whole-repo card (the
                        headline whole-repo vs subfolder case). Absent for
                        whole-repo entries. */}
                    {project.subfolder && (
                      <span
                        data-testid="project-subfolder-chip"
                        className="px-2 py-1 text-xs bg-[var(--accent-primary)]/10 text-[var(--accent-primary)] rounded-full border border-[var(--accent-primary)]/20 font-mono"
                        title={`Scoped to subfolder: ${project.subfolder}`}
                      >
                        📁 {project.subfolder}
                      </span>
                    )}
                  </div>
                  {/* Content stats — pages / modules / FAQs. One muted line
                      (restraint); each stat omitted when absent, and modules
                      only when the wiki actually has more than one. */}
                  {(project.page_count != null || (project.faq_count ?? 0) > 0 || (project.module_count ?? 0) > 1) && (
                    <p className="text-xs text-[var(--muted)] mb-2">
                      {[
                        project.page_count != null
                          ? `${project.page_count} ${project.page_count === 1 ? 'page' : 'pages'}` : null,
                        (project.module_count ?? 0) > 1 ? `${project.module_count} modules` : null,
                        (project.faq_count ?? 0) > 0
                          ? `${project.faq_count} ${project.faq_count === 1 ? 'FAQ' : 'FAQs'}` : null,
                      ].filter(Boolean).join(' · ')}
                    </p>
                  )}

                  {/* Source identity + age: branch @ commit · committed …ago */}
                  {project.git && <GitBanner git={project.git} variant="compact" className="mb-1" />}

                  {/* Wiki freshness: when auto-update last ran (falls back to
                      initial generation). Distinct from the commit date — the
                      gap between them is how far the wiki trails its source. */}
                  {(() => {
                    const ago = timeAgo(project.auto_update?.last_run_at || project.git?.generated_at);
                    return ago
                      ? <p className="text-xs text-[var(--muted)] font-mono mb-2">updated {ago}</p>
                      : null;
                  })()}

                  {/* Auto-update chip — status + cadence (freshness lives in
                      the "updated" line above, so this stays date-free). */}
                  {(() => {
                    const au = project.auto_update;
                    const failed = au?.last_run_status === 'failed';
                    const on = !!au?.enabled;
                    const chipCls = failed
                      ? 'bg-red-500/10 text-red-600 dark:text-red-400 border-red-400/30'
                      : on
                        ? 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 border-emerald-500/30'
                        : 'bg-[var(--background)] text-[var(--muted)] border-[var(--border-color)]';
                    const dotCls = failed ? 'bg-red-500' : on ? 'bg-emerald-500' : 'bg-gray-400';
                    const cad = formatCadence(au?.cron);
                    const label = failed
                      ? 'Auto: FAILED'
                      : on ? `Auto: ON${cad ? ` · ${cad}` : ''}` : 'Auto: OFF';
                    return (
                      <div className={`flex items-center gap-1.5 mb-2 text-xs px-2 py-0.5 rounded-full w-fit border ${chipCls}`}>
                        <span className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${dotCls}`} />
                        {label}
                      </div>
                    );
                  })()}
                  {/* Token badge — only for expiring/expired/auth_failing;
                      ok/unknown/no-token cards render exactly as before. */}
                  {(project.token_state === 'expired' || project.token_state === 'expiring' || project.token_state === 'auth_failing') && (
                    <div
                      data-testid="project-token-badge"
                      className={`flex items-center gap-1.5 mb-2 text-xs px-2 py-0.5 rounded-full w-fit border ${
                        project.token_state === 'expiring'
                          ? 'bg-amber-500/10 text-amber-700 dark:text-amber-300 border-amber-500/30'
                          : 'bg-red-500/10 text-red-600 dark:text-red-400 border-red-400/30'
                      }`}
                    >
                      <span className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${
                        project.token_state === 'expiring' ? 'bg-amber-500' : 'bg-red-500'
                      }`} />
                      {project.token_state === 'auth_failing'
                        ? 'Token auth failing'
                        : project.token_state === 'expired'
                          ? 'Token expired'
                          : project.token_days_left != null
                            ? `Token expires in ${project.token_days_left}d`
                            : 'Token expiring soon'}
                    </div>
                  )}
                </Link>
              </div>
            ) : (
              <div key={project.id} className="relative p-3 border border-[var(--border-color)] rounded-lg bg-[var(--card-bg)] hover:bg-[var(--background)] transition-colors">
                <button
                  type="button"
                  onClick={() => handleDelete(project)}
                  className="absolute top-2 right-2 text-[var(--muted)] hover:text-[var(--foreground)]"
                  title="Delete project"
                >
                  <FaTimes className="h-4 w-4" />
                </button>
                <Link
                  href={projectHref(project)}
                  className="flex items-center justify-between"
                >
                  <div className="flex-1 min-w-0">
                    <h3 className="text-base font-medium text-[var(--link-color)] hover:underline truncate">
                      {project.title || project.name}
                      {project.subfolder && (
                        <span className="text-[var(--muted)] font-normal"> &rsaquo; {project.subfolder}</span>
                      )}
                    </h3>
                    <p className="text-xs text-[var(--muted)] mt-1">
                      {t('processedOn')} {new Date(project.submittedAt).toLocaleDateString()} • {project.repo_type} • {project.language}
                      {project.subfolder && <> • 📁 {project.subfolder}</>}
                      {project.token_state === 'expired' && (
                        <> • <span className="text-red-600 dark:text-red-400">token expired</span></>
                      )}
                      {project.token_state === 'auth_failing' && (
                        <> • <span className="text-red-600 dark:text-red-400">token auth failing</span></>
                      )}
                      {project.token_state === 'expiring' && (
                        <> • <span className="text-amber-700 dark:text-amber-300">
                          {project.token_days_left != null
                            ? `token expires in ${project.token_days_left}d`
                            : 'token expiring soon'}
                        </span></>
                      )}
                    </p>
                  </div>
                  <div className="flex gap-2 ml-4">
                    <span className="px-2 py-1 text-xs bg-[var(--accent-primary)]/10 text-[var(--accent-primary)] rounded border border-[var(--accent-primary)]/20">
                      {project.repo_type}
                    </span>
                  </div>
                </Link>
              </div>
            )
          ))}
        </div>
      )}

      {!isLoading && !error && projects.length > 0 && filteredProjects.length === 0 && searchQuery && (
        <p className="text-[var(--muted)]">{t('noSearchResults')}</p>
      )}

      {!isLoading && !error && projects.length === 0 && (
        <p className="text-[var(--muted)]">{t('noProjects')}</p>
      )}
    </div>
  );
}
