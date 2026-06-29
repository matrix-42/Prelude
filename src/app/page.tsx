'use client';

import React, { useState, useEffect } from 'react';
import { useRouter } from 'next/navigation';
import { FaBookOpen } from 'react-icons/fa';
import ThemeToggle from '@/components/theme-toggle';
import Mermaid from '../components/Mermaid';
import ConfigurationModal from '@/components/ConfigurationModal';
import ProcessedProjects from '@/components/ProcessedProjects';
import { extractUrlPath, extractUrlDomain } from '@/utils/urlDecoder';
import { useProcessedProjects } from '@/hooks/useProcessedProjects';

import { useLanguage } from '@/contexts/LanguageContext';

// Define the demo mermaid charts outside the component
const DEMO_FLOW_CHART = `graph TD
  A[Code Repository] --> B[Prelude]
  B --> C[Architecture Diagrams]
  B --> D[Component Relationships]
  B --> E[Data Flow]
  B --> F[Process Workflows]

  style A fill:#f9d3a9,stroke:#d86c1f
  style B fill:#d4a9f9,stroke:#6c1fd8
  style C fill:#a9f9d3,stroke:#1fd86c
  style D fill:#a9d3f9,stroke:#1f6cd8
  style E fill:#f9a9d3,stroke:#d81f6c
  style F fill:#d3f9a9,stroke:#6cd81f`;

const DEMO_SEQUENCE_CHART = `sequenceDiagram
  participant User
  participant Prelude
  participant GitHub

  User->>Prelude: Enter repository URL
  Prelude->>GitHub: Request repository data
  GitHub-->>Prelude: Return repository data
  Prelude->>Prelude: Process and analyze code
  Prelude-->>User: Display context with diagrams

  %% Add a note to make text more visible
  Note over User,GitHub: Prelude supports sequence diagrams for visualizing interactions`;

export default function Home() {
  const router = useRouter();
  const { language, setLanguage, messages, supportedLanguages } = useLanguage();
  const { projects, isLoading: projectsLoading } = useProcessedProjects();

  // Create a simple translation function
  const t = (key: string, params: Record<string, string | number> = {}): string => {
    // Split the key by dots to access nested properties
    const keys = key.split('.');
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    let value: any = messages;

    // Navigate through the nested properties
    for (const k of keys) {
      if (value && typeof value === 'object' && k in value) {
        value = value[k];
      } else {
        // Return the key if the translation is not found
        return key;
      }
    }

    // If the value is a string, replace parameters
    if (typeof value === 'string') {
      return Object.entries(params).reduce((acc: string, [paramKey, paramValue]) => {
        return acc.replace(`{${paramKey}}`, String(paramValue));
      }, value);
    }

    // Return the key if the value is not a string
    return key;
  };

  const [repositoryInput, setRepositoryInput] = useState('');

  // Existing-wiki filter prefill is handled branch-aware by the collision
  // probe effect below (it already fetches /api/wiki_cache?branch=). The old
  // branchless loadFiltersFromBackend path was dead (400) and was removed.
  const handleRepositoryInputChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    setRepositoryInput(e.target.value);
  };

  const [excludedDirs, setExcludedDirs] = useState('');
  const [excludedFiles, setExcludedFiles] = useState('');
  const [includedDirs, setIncludedDirs] = useState('');
  const [includedFiles, setIncludedFiles] = useState('');
  const [guidance, setGuidance] = useState('');
  const [selectedPlatform, setSelectedPlatform] = useState<'github' | 'gitlab' | 'bitbucket'>('github');
  const [branch, setBranch] = useState('');
  // Subfolder is ONBOARD-ONLY and part of wiki identity (subfolder-scoped
  // wikis). Empty = whole repo (the 99% case → byte-identical to the old
  // flow: no `subfolder` param ever appears in a URL or request body). A
  // non-empty value scopes generation + view to that subfolder so the
  // whole-repo wiki and a subfolder wiki of the same repo+branch coexist.
  const [subfolder, setSubfolder] = useState('');
  const [accessToken, setAccessToken] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [selectedLanguage, setSelectedLanguage] = useState<string>(language);
  // Existing-wiki detection: when the user-typed URL resolves to an
  // already-onboarded (repo, default-branch) pair, surface a "fork"
  // affordance with TWO actions: open the existing wiki, OR onboard
  // another branch (navigates with `?intent=generate` so the regen
  // modal opens with focus in the Branch field). Per codex review:
  // collision is a FORK, not a rejection — we don't disable the
  // main Generate button; we just stop auto-navigation and surface
  // the two paths.
  const [existingWiki, setExistingWiki] = useState<{
    owner: string;
    repo: string;
    repoType: string;
    branch: string;
    // The EXACT subfolder identity this collision was probed at ('' =
    // whole repo). Carried so the "open existing wiki" link targets the
    // right scope, and so the notice can name which scope already exists.
    subfolder: string;
    repoUrl: string | null;
    localPath: string | null;
  } | null>(null);
  const existingProbeRef = React.useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    // Debounce so we don't probe on every keystroke.
    if (existingProbeRef.current) clearTimeout(existingProbeRef.current);
    setExistingWiki(null);
    // Cancellation guard: an in-flight probe for an OLD scope (or repo URL,
    // branch, language…) can resolve AFTER a newer probe has started and
    // clobber the newer result with stale data. The cleanup below flips
    // `cancelled` so a superseded probe writes NOTHING.
    let cancelled = false;
    const input = repositoryInput.trim();
    if (!input) return;
    const parsed = parseRepositoryInput(input);
    if (!parsed) return;
    // The EXACT subfolder identity being probed. The collision probe must
    // check (repo, default branch, THIS subfolder) — not the whole repo —
    // so onboarding subfolder "fortincm" when only the whole-repo wiki
    // exists shows NO collision (distinct identity → they coexist), while
    // onboarding "fortincm" when a "fortincm" wiki already exists DOES.
    const probeSubfolder = subfolder.trim() || '';
    existingProbeRef.current = setTimeout(async () => {
      try {
        // Step 1: resolve canonical branch + 5-part repo_key.
        const apiType = (parsed.type === 'local' ? 'local' : selectedPlatform) || 'github';
        const probe = await fetch('/api/branch/canonical', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            repo_type: apiType,
            owner: parsed.owner,
            repo: parsed.repo,
            language: selectedLanguage,
            branch: null,  // probe the DEFAULT only
            // Subfolder folds into the identity hash (empty ⇒ byte-identical
            // to the whole-repo probe). The backend defaults it to "".
            ...(probeSubfolder ? { subfolder: probeSubfolder } : {}),
            repo_url: parsed.localPath ? null : input,
            local_path: parsed.localPath || null,
            token: accessToken || null,
          }),
        });
        if (!probe.ok) return; // private repo / unreachable — no notice
        const { branch: defBranch } = await probe.json();
        if (!defBranch) return;
        // Step 2: does a wiki exist for that EXACT (repo, default branch,
        // subfolder) identity? Scope the cache lookup by subfolder too so a
        // distinct scope never reports a phantom collision.
        const sp = new URLSearchParams({
          owner: parsed.owner, repo: parsed.repo,
          repo_type: apiType, language: selectedLanguage,
          branch: defBranch,
        });
        if (probeSubfolder) sp.set('subfolder', probeSubfolder);
        const cache = await fetch(`/api/wiki_cache?${sp.toString()}`);
        if (!cache.ok) return;
        const body = await cache.json();
        if (body && body.wiki_structure) {
          // Superseded by a newer probe while we awaited → write nothing.
          if (cancelled) return;
          setExistingWiki({
            owner: parsed.owner, repo: parsed.repo, repoType: apiType,
            branch: defBranch,
            subfolder: probeSubfolder,
            repoUrl: parsed.localPath ? null : input,
            localPath: parsed.localPath || null,
          });
          // Prefill the Exclude/Include fields from the existing wiki's saved
          // filters (branch-aware — reuses this probe's cache fetch; the old
          // loadFiltersFromBackend path was dead because /api/wiki_cache now
          // requires a branch).
          const ff = body.file_filters;
          if (ff && !cancelled) {
            setExcludedDirs(ff.excluded_dirs ?? '');
            setExcludedFiles(ff.excluded_files ?? '');
            setIncludedDirs(ff.included_dirs ?? '');
            setIncludedFiles(ff.included_files ?? '');
          }
        }
      } catch { /* network — no notice */ }
    }, 400);
    return () => {
      // Flip the guard FIRST so any in-flight async probe from this effect
      // run aborts before its state writes, then clear the debounce timer.
      cancelled = true;
      if (existingProbeRef.current) clearTimeout(existingProbeRef.current);
    };
    // Inputs that change the (repo, default-branch, subfolder) identity probe.
  }, [repositoryInput, selectedPlatform, selectedLanguage, accessToken, subfolder]);

  /** Build the URL to view the existing wiki (no modal, just open it). */
  const collisionForkHref = (): string => {
    if (!existingWiki) return '/';
    const p = new URLSearchParams({
      type: existingWiki.repoType,
      language: selectedLanguage,
      branch: existingWiki.branch,
    });
    if (existingWiki.repoUrl) p.set('repo_url', encodeURIComponent(existingWiki.repoUrl));
    if (existingWiki.localPath) p.set('local_path', encodeURIComponent(existingWiki.localPath));
    // Carry the subfolder scope so "open existing wiki" opens the SAME
    // scoped wiki the collision was about (not the whole-repo one). Empty
    // ⇒ nothing appended (byte-identical whole-repo URL). Single-encode via
    // URLSearchParams (NOT encodeURIComponent) to match branch's convention
    // and the repo page's single-decode read — double-encoding would corrupt
    // a nested subfolder ("a/b" → "a%252Fb").
    if (existingWiki.subfolder) p.set('subfolder', existingWiki.subfolder);
    return `/${existingWiki.owner}/${existingWiki.repo}?${p.toString()}`;
  };
  // When the user clicks "Onboard another branch", reveal an inline
  // branch input rather than navigating to the existing wiki's page.
  // The new branch is a brand-new wiki, so it should look like fresh
  // onboarding — never surface the existing-branch wiki content.
  const [pivotBranch, setPivotBranch] = useState<string>('');
  const [pivotMode, setPivotMode] = useState<boolean>(false);

  // Authentication state
  const [authRequired, setAuthRequired] = useState<boolean>(false);
  const [authCode, setAuthCode] = useState<string>('');
  const [isAuthLoading, setIsAuthLoading] = useState<boolean>(true);

  // Sync the language context with the selectedLanguage state
  useEffect(() => {
    setLanguage(selectedLanguage);
  }, [selectedLanguage, setLanguage]);

  // Fetch authentication status on component mount
  useEffect(() => {
    const fetchAuthStatus = async () => {
      try {
        setIsAuthLoading(true);
        const response = await fetch('/api/auth/status');
        if (!response.ok) {
          throw new Error(`HTTP error! status: ${response.status}`);
        }
        const data = await response.json();
        setAuthRequired(data.auth_required);
      } catch (err) {
        console.error("Failed to fetch auth status:", err);
        // Assuming auth is required if fetch fails to avoid blocking UI for safety
        setAuthRequired(true);
      } finally {
        setIsAuthLoading(false);
      }
    };

    fetchAuthStatus();
  }, []);

  // Parse repository URL/input and extract owner and repo
  const parseRepositoryInput = (input: string): {
    owner: string,
    repo: string,
    type: string,
    fullPath?: string,
    localPath?: string
  } | null => {
    input = input.trim();

    let owner = '', repo = '', type = 'github', fullPath;
    let localPath: string | undefined;

    // Handle Windows absolute paths (e.g., C:\path\to\folder)
    const windowsPathRegex = /^[a-zA-Z]:\\(?:[^\\/:*?"<>|\r\n]+\\)*[^\\/:*?"<>|\r\n]*$/;
    const customGitRegex = /^(?:https?:\/\/)?([^\/]+)\/(.+?)\/([^\/]+)(?:\.git)?\/?$/;

    if (windowsPathRegex.test(input)) {
      type = 'local';
      localPath = input;
      repo = input.split('\\').pop() || 'local-repo';
      owner = 'local';
    }
    // Handle Unix/Linux absolute paths (e.g., /path/to/folder)
    else if (input.startsWith('/')) {
      type = 'local';
      localPath = input;
      repo = input.split('/').filter(Boolean).pop() || 'local-repo';
      owner = 'local';
    }
    else if (customGitRegex.test(input)) {
      // Detect repository type based on domain
      const domain = extractUrlDomain(input);
      if (domain?.includes('github.com')) {
        type = 'github';
      } else if (domain?.includes('gitlab.com') || domain?.includes('gitlab.')) {
        type = 'gitlab';
      } else if (domain?.includes('bitbucket.org') || domain?.includes('bitbucket.')) {
        type = 'bitbucket';
      } else {
        type = 'web'; // fallback for other git hosting services
      }

      fullPath = extractUrlPath(input)?.replace(/\.git$/, '');
      const parts = fullPath?.split('/') ?? [];
      if (parts.length >= 2) {
        repo = parts[parts.length - 1] || '';
        owner = parts[parts.length - 2] || '';
      }
    }
    // Unsupported URL formats
    else {
      console.error('Unsupported URL format:', input);
      return null;
    }

    if (!owner || !repo) {
      return null;
    }

    // Clean values
    owner = owner.trim();
    repo = repo.trim();

    // Remove .git suffix if present
    if (repo.endsWith('.git')) {
      repo = repo.slice(0, -4);
    }

    return { owner, repo, type, fullPath, localPath };
  };

  // State for configuration modal
  const [isConfigModalOpen, setIsConfigModalOpen] = useState(false);

  const handleFormSubmit = (e: React.FormEvent) => {
    e.preventDefault();

    // The collision fork affordance is rendered inline; we don't need
    // to block submit here. The Generate button stays enabled — if
    // the user wants to bypass the fork buttons and submit, that's
    // valid (e.g., they cleared the URL and re-typed). The
    // handleGenerateWiki body re-checks existence and surfaces the
    // fork again if the new submit hits an existing wiki.

    // Parse repository input to validate
    const parsedRepo = parseRepositoryInput(repositoryInput);

    if (!parsedRepo) {
      setError('Invalid repository format. Use "owner/repo", GitHub/GitLab/BitBucket URL, or a local folder path like "/path/to/folder" or "C:\\path\\to\\folder".');
      return;
    }

    // Navigate directly — GenerationModal on the repo page handles all settings.
    setError(null);
    handleGenerateWiki();
  };

  const validateAuthCode = async () => {
    try {
      if(authRequired) {
        if(!authCode) {
          return false;
        }
        const response = await fetch('/api/auth/validate', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({'code': authCode})
        });
        if (!response.ok) {
          return false;
        }
        const data = await response.json();
        return data.success || false;
      }
    } catch {
      return false;
    }
    return true;
  };

  const handleGenerateWiki = async (branchOverrideArg?: string) => {
    // `branchOverrideArg` lets callers (e.g. the collision-fork's
    // pivot-branch Continue button) pass a freshly-typed branch
    // without waiting for React to flush a setBranch state update.
    const explicitBranch = (branchOverrideArg ?? branch).trim();

    // Check authorization code
    const validation = await validateAuthCode();
    if(!validation) {
      setError(`Failed to validate the authorization code`);
      console.error(`Failed to validate the authorization code`);
      setIsConfigModalOpen(false);
      return;
    }

    // Prevent multiple submissions
    if (isSubmitting) {
      console.log('Form submission already in progress, ignoring duplicate click');
      return;
    }

    setIsSubmitting(true);

    // Parse repository input
    const parsedRepo = parseRepositoryInput(repositoryInput);

    if (!parsedRepo) {
      setError('Invalid repository format. Use "owner/repo", GitHub/GitLab/BitBucket URL, or a local folder path like "/path/to/folder" or "C:\\path\\to\\folder".');
      setIsSubmitting(false);
      return;
    }

    const { owner, repo, type, localPath } = parsedRepo;

    // T1/T3: the access token MUST NOT travel in the URL (URL params leak
    // via history / Referer / server logs) AND MUST NOT be persisted in
    // browser storage (sessionStorage is plaintext-at-rest). Instead, POST
    // it directly to the server-side encrypted secret store BEFORE
    // navigating; the repo page reads /api/secrets/token to learn it's
    // stored and renders a masked sentinel. The browser never holds the
    // raw value beyond this submit.
    //
    // Phase 4 E (no backward compat): both the canonical branch resolution
    // AND the 5-part `repo_key` come from the SERVER via
    // `POST /api/branch/canonical`. The browser never constructs a 4-part
    // legacy `repo_key`. If branch resolution fails (e.g. private remote
    // without a token), surface the error and stop — no silent default.
    const params = new URLSearchParams();
    const apiType = (type === 'local' ? type : selectedPlatform) || 'github';
    // Subfolder identity (onboard-only). Empty ⇒ omitted everywhere below so
    // the whole-repo flow stays byte-identical.
    const subfolderTrim = subfolder.trim();
    let canonicalBranch = '';
    let canonicalRepoKey = '';
    try {
      const r = await fetch('/api/branch/canonical', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          repo_type: apiType,
          owner,
          repo,
          language: selectedLanguage,
          branch: explicitBranch || null,
          // Fold the subfolder into the resolved identity / repo_key so the
          // token store + downstream lookups address the scoped wiki.
          ...(subfolderTrim ? { subfolder: subfolderTrim } : {}),
          repo_url: localPath ? null : repositoryInput,
          local_path: localPath || null,
          token: accessToken || null,
        }),
      });
      if (!r.ok) {
        const j = await r.json().catch(() => ({}));
        setError(
          j?.detail ||
          `Could not resolve the branch for this repository (status ${r.status}).`,
        );
        setIsSubmitting(false);
        return;
      }
      const j = await r.json();
      canonicalBranch = (j?.branch || '').trim();
      canonicalRepoKey = (j?.repo_key || '').trim();
      if (!canonicalBranch || !canonicalRepoKey) {
        setError('Branch resolution returned an incomplete response.');
        setIsSubmitting(false);
        return;
      }
    } catch {
      setError('Could not reach the server to resolve the branch.');
      setIsSubmitting(false);
      return;
    }

    // Hard guard: after canonical resolve, ALWAYS check if a wiki for
    // (repo, canonicalBranch) is already on disk. The debounced
    // typing-time detection effect can silently bail when the
    // canonical probe fails (private repo, no token), so the user
    // might click Generate without seeing the notice. Re-checking
    // here means clicking Generate NEVER navigates to an existing
    // wiki — instead, surface the notice and stop. The user can
    // open the existing wiki via the Projects list and use the regen
    // modal's Branch field to onboard a different branch.
    try {
      const sp = new URLSearchParams({
        owner, repo, repo_type: apiType,
        language: selectedLanguage, branch: canonicalBranch,
      });
      // Scope the existence check by subfolder so a distinct scope (e.g.
      // a fortincm wiki when only the whole-repo wiki exists) does NOT
      // surface a phantom collision — they are separate wikis.
      if (subfolderTrim) sp.set('subfolder', subfolderTrim);
      const cache = await fetch(`/api/wiki_cache?${sp.toString()}`);
      if (cache.ok) {
        const body = await cache.json();
        if (body && body.wiki_structure) {
          // Hydrate the collision-fork affordance with the resolved
          // canonical so the user has the two-action notice
          // regardless of whether the debounced typing-time probe
          // had fired (it bails on private/unreachable remotes).
          setExistingWiki({
            owner, repo, repoType: apiType,
            branch: canonicalBranch,
            subfolder: subfolderTrim,
            repoUrl: localPath ? null : repositoryInput,
            localPath: localPath || null,
          });
          setIsSubmitting(false);
          return;  // STOP — surface the fork, no auto-navigation
        }
      }
    } catch { /* network — let the navigation proceed */ }

    // Carry the canonical branch in the URL so the repo page's branch
    // identity matches the server-side wiki identity from the start.
    params.append('branch', canonicalBranch);
    if (accessToken) {
      try {
        const r = await fetch('/api/secrets/token', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ repo_key: canonicalRepoKey, token: accessToken }),
        });
        if (!r.ok) {
          // Most likely 503: server has no PRELUDE_SECRET_KEY configured.
          const j = await r.json().catch(() => ({}));
          setError(
            j?.detail ||
            'Token storage is disabled on the server. Ask the operator to set PRELUDE_SECRET_KEY at deploy time.',
          );
          setIsSubmitting(false);
          return;
        }
      } catch {
        setError('Could not reach the server to store the access token.');
        setIsSubmitting(false);
        return;
      }
    }
    // Always include the type parameter
    params.append('type', apiType);
    // Add local path if it exists
    if (localPath) {
      params.append('local_path', encodeURIComponent(localPath));
    } else {
      params.append('repo_url', encodeURIComponent(repositoryInput));
    }
    // Add model parameters (hardcoded to claude-code-subscription / sonnet)
    params.append('provider', 'claude-code-subscription');
    params.append('model', 'sonnet');
    // Add file filters configuration
    if (excludedDirs) {
      params.append('excluded_dirs', excludedDirs);
    }
    if (excludedFiles) {
      params.append('excluded_files', excludedFiles);
    }
    if (includedDirs) {
      params.append('included_dirs', includedDirs);
    }
    if (includedFiles) {
      params.append('included_files', includedFiles);
    }

    // Add language parameter
    params.append('language', selectedLanguage);
    // Carry the subfolder scope into the repo-page URL so generation +
    // view are scoped to it. Empty ⇒ append NOTHING (byte-identical URL,
    // the whole-repo flow is unchanged). Single-encode via URLSearchParams
    // (NOT encodeURIComponent) to match branch/language here and the repo
    // page's single-decode read — double-encoding corrupts a nested "a/b".
    if (subfolderTrim) {
      params.append('subfolder', subfolderTrim);
    }
    // No intent=generate flag — the home page's Generate flow always
    // lands on either (a) a fresh-onboard page if no wiki exists for
    // this (repo, branch), or (b) the collision-fork affordance
    // surfaces upstream (typing-time detection / submit-time guard)
    // so the user never auto-navigates onto an existing wiki's view.

    const queryString = params.toString() ? `?${params.toString()}` : '';

    // Stash guidance in sessionStorage so the repo page can send it
    // as custom_guidance on the generate request (URL would be too long).
    if (guidance.trim()) {
      try {
        sessionStorage.setItem(`prelude:pending-guidance:${owner}/${repo}`, guidance);
      } catch {
        /* sessionStorage may be full / disabled — ignore */
      }
    }

    // Navigate to the dynamic route
    router.push(`/${owner}/${repo}${queryString}`);

    // The isSubmitting state will be reset when the component unmounts during navigation
  };

  return (
    <div className="h-screen paper-texture p-4 md:p-8 flex flex-col">
      {/* Paper-lantern theme toggle — floats in the page margin, clear of all content */}
      <div className="fixed top-4 right-4 md:top-6 md:right-6 z-50 group">
        <div className="absolute -inset-1.5 rounded-full bg-[var(--accent-primary)]/25 blur-md opacity-60 group-hover:opacity-90 transition-opacity duration-500" />
        <div className="relative rounded-full bg-[var(--card-bg)]/90 backdrop-blur-sm border border-[var(--border-color)] shadow-custom overflow-hidden transition-transform duration-300 group-hover:rotate-[8deg]">
          <ThemeToggle />
        </div>
      </div>

      <header className="max-w-6xl mx-auto mb-6 h-fit w-full">
        <div
          className="flex flex-col md:flex-row md:items-center md:justify-between gap-4 bg-[var(--card-bg)] rounded-lg shadow-custom border border-[var(--border-color)] p-4">
          <div className="flex items-center">
            <div className="bg-[var(--accent-primary)] p-2 rounded-lg mr-3">
              <FaBookOpen className="text-2xl text-white" />
            </div>
            <div className="mr-6">
              <h1 className="text-xl md:text-2xl font-bold text-[var(--accent-primary)]">{t('common.appName')}</h1>
              {t('common.tagline') && (
                <p className="text-xs text-[var(--muted)] whitespace-nowrap mt-0.5">{t('common.tagline')}</p>
              )}
            </div>
          </div>

          <form onSubmit={handleFormSubmit} className="flex flex-col gap-3 w-full max-w-3xl">
            {/* Repository URL input and submit button */}
            <div className="flex flex-col sm:flex-row gap-2">
              <div className="relative flex-1">
                <input
                  type="text"
                  value={repositoryInput}
                  onChange={handleRepositoryInputChange}
                  placeholder={t('form.repoPlaceholder') || "owner/repo, GitHub/GitLab/BitBucket URL, or local folder path"}
                  className="input-japanese block w-full pl-10 pr-3 py-2.5 border-[var(--border-color)] rounded-lg bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)]"
                />
                {error && (
                  <div className="text-[var(--highlight)] text-xs mt-1">
                    {error}
                  </div>
                )}
              </div>
              <button
                type="submit"
                className="btn-japanese px-6 py-2.5 rounded-lg disabled:opacity-50 disabled:cursor-not-allowed"
                disabled={isSubmitting}
              >
                {isSubmitting ? t('common.processing') : t('common.generateWiki')}
              </button>
            </div>
            {/* Subfolder (optional) — onboard-only, part of wiki identity.
                Leave blank to build the whole repo (the default). A value
                like "fortincm" builds a SEPARATE wiki rooted at that
                subfolder, coexisting with the whole-repo wiki of the same
                repo + branch. */}
            <div className="flex flex-col gap-1">
              <input
                id="onboard-subfolder"
                type="text"
                value={subfolder}
                onChange={(e) => setSubfolder(e.target.value)}
                placeholder="Subfolder (optional) — e.g. fortincm; leave blank for the whole repo"
                aria-label="Subfolder (optional)"
                className="input-japanese block w-full px-3 py-2 text-sm border-[var(--border-color)] rounded-lg bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)] font-mono"
              />
            </div>
            {/* Collision fork — when the typed URL resolves to a
                (repo, canonical-branch) pair that's already onboarded,
                surface BOTH paths the user might want: view the
                existing wiki, OR onboard a different branch (which
                opens the regen modal with the Branch field focused).
                Branches are independent wikis, so this is a fork in
                the flow, not a rejection (per codex review). */}
            {existingWiki && !error && (
              <div className="rounded-lg border border-[var(--accent-primary)]/30 bg-[var(--accent-primary)]/5 px-4 py-3 mt-1">
                <div className="text-sm text-[var(--foreground)] mb-2">
                  <span className="font-semibold">{existingWiki.owner}/{existingWiki.repo}</span>
                  {' '}on branch <span className="font-mono">&ldquo;{existingWiki.branch}&rdquo;</span>
                  {existingWiki.subfolder
                    ? <> · subfolder <span className="font-mono">&ldquo;{existingWiki.subfolder}&rdquo;</span></>
                    : <> (whole repo)</>}
                  {' '}is already onboarded.
                  <span className="text-[var(--muted)]">
                    {existingWiki.subfolder
                      ? ' Each subfolder is a separate wiki.'
                      : ' Branches and subfolders are separate wikis.'}
                  </span>
                </div>
                {!pivotMode ? (
                  <div className="flex flex-col sm:flex-row gap-2">
                    <button
                      type="button"
                      onClick={() => router.push(collisionForkHref())}
                      className="btn-japanese-secondary px-3 py-1.5 text-sm rounded-md"
                    >
                      Open existing wiki
                    </button>
                    <button
                      type="button"
                      onClick={() => setPivotMode(true)}
                      className="btn-japanese px-3 py-1.5 text-sm rounded-md"
                    >
                      Onboard another branch
                    </button>
                  </div>
                ) : (
                  /* Pivot mode: inline branch input. On submit we
                     navigate to /owner/repo?branch=<new> WITHOUT
                     intent=generate so the repo page treats it as a
                     fresh onboarding for a brand-new (repo, branch).
                     The existing branch's wiki is never surfaced. */
                  <div className="flex flex-col sm:flex-row gap-2 items-stretch sm:items-center">
                    <label htmlFor="home-pivot-branch" className="text-xs text-[var(--muted)] whitespace-nowrap">
                      New branch name:
                    </label>
                    <input
                      id="home-pivot-branch"
                      type="text"
                      autoFocus
                      value={pivotBranch}
                      onChange={(e) => setPivotBranch(e.target.value)}
                      placeholder="e.g. develop, release/7.6"
                      className="input-japanese flex-1 px-3 py-1.5 text-sm border-[var(--border-color)] rounded-md bg-transparent text-[var(--foreground)] focus:outline-none focus:border-[var(--accent-primary)] font-mono"
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && pivotBranch.trim()) {
                          e.preventDefault();
                          // Pass the typed branch explicitly so the
                          // canonical resolve hits THIS branch, not
                          // the stale `branch` state. The existing-
                          // wiki re-check inside handleGenerateWiki
                          // will not match (different branch_id →
                          // no wiki), so navigation proceeds with
                          // the new branch and the repo page handles
                          // it as a fresh onboard.
                          handleGenerateWiki(pivotBranch.trim());
                        }
                      }}
                    />
                    <button
                      type="button"
                      disabled={!pivotBranch.trim() || isSubmitting}
                      onClick={() => handleGenerateWiki(pivotBranch.trim())}
                      className="btn-japanese px-3 py-1.5 text-sm rounded-md disabled:opacity-50 disabled:cursor-not-allowed"
                    >
                      {isSubmitting ? t('common.processing') : 'Generate'}
                    </button>
                    <button
                      type="button"
                      onClick={() => { setPivotMode(false); setPivotBranch(''); }}
                      className="text-xs text-[var(--muted)] hover:text-[var(--foreground)] px-2"
                    >
                      Cancel
                    </button>
                  </div>
                )}
              </div>
            )}
          </form>

          {/* Configuration Modal */}
          <ConfigurationModal
            isOpen={isConfigModalOpen}
            onClose={() => setIsConfigModalOpen(false)}
            repositoryInput={repositoryInput}
            selectedLanguage={selectedLanguage}
            setSelectedLanguage={setSelectedLanguage}
            supportedLanguages={supportedLanguages}
            selectedPlatform={selectedPlatform}
            setSelectedPlatform={setSelectedPlatform}
            branch={branch}
            setBranch={setBranch}
            subfolder={subfolder}
            accessToken={accessToken}
            setAccessToken={setAccessToken}
            excludedDirs={excludedDirs}
            setExcludedDirs={setExcludedDirs}
            excludedFiles={excludedFiles}
            setExcludedFiles={setExcludedFiles}
            includedDirs={includedDirs}
            setIncludedDirs={setIncludedDirs}
            includedFiles={includedFiles}
            setIncludedFiles={setIncludedFiles}
            guidance={guidance}
            setGuidance={setGuidance}
            onSubmit={handleGenerateWiki}
            isSubmitting={isSubmitting}
            authRequired={authRequired}
            authCode={authCode}
            setAuthCode={setAuthCode}
            isAuthLoading={isAuthLoading}
          />

        </div>
      </header>

      <main className="flex-1 max-w-6xl mx-auto w-full overflow-y-auto">
        <div
          className="min-h-full flex flex-col items-center p-8 pt-10 bg-[var(--card-bg)] rounded-lg shadow-custom card-japanese">

          {/* Conditionally show processed projects or welcome content */}
          {!projectsLoading && projects.length > 0 ? (
            <div className="w-full">
              {/* Header section for existing projects */}
              <div className="flex flex-col items-center w-full max-w-2xl mb-8 mx-auto">
                <div className="flex flex-col sm:flex-row items-center mb-6 gap-4">
                  <div className="relative">
                    <div className="absolute -inset-1 bg-[var(--accent-primary)]/20 rounded-full blur-md"></div>
                    <FaBookOpen className="text-5xl text-[var(--accent-primary)] relative z-10" />
                  </div>
                  <div className="text-center sm:text-left">
                    <h2 className="text-2xl font-bold text-[var(--foreground)] font-serif mb-1">{t('projects.existingProjects')}</h2>
                    <p className="text-[var(--accent-primary)] text-sm max-w-md">{t('projects.browseExisting')}</p>
                  </div>
                </div>
              </div>

              {/* Show processed projects */}
              <ProcessedProjects
                showHeader={false}
                maxItems={6}
                messages={messages}
                className="w-full"
              />
            </div>
          ) : (
            <>
              {/* Header section */}
              <div className="flex flex-col items-center w-full max-w-2xl mb-8">
                <div className="flex flex-col sm:flex-row items-center mb-6 gap-4">
                  <div className="relative">
                    <div className="absolute -inset-1 bg-[var(--accent-primary)]/20 rounded-full blur-md"></div>
                    <FaBookOpen className="text-5xl text-[var(--accent-primary)] relative z-10" />
                  </div>
                  <div className="text-center sm:text-left">
                    <h2 className="text-2xl font-bold text-[var(--foreground)] font-serif mb-1">{t('home.welcome')}</h2>
                    {t('home.welcomeTagline') && (
                      <p className="text-[var(--accent-primary)] text-sm max-w-md">{t('home.welcomeTagline')}</p>
                    )}
                  </div>
                </div>

                <p className="text-[var(--foreground)] text-center mb-8 text-lg leading-relaxed">
                  {t('home.description')}
                </p>
              </div>

          {/* Quick Start section - redesigned for better spacing */}
          <div
            className="w-full max-w-2xl mb-10 bg-[var(--accent-primary)]/5 border border-[var(--accent-primary)]/20 rounded-lg p-5">
            <h3 className="text-sm font-semibold text-[var(--accent-primary)] mb-3 flex items-center">
              <svg xmlns="http://www.w3.org/2000/svg" className="h-4 w-4 mr-2" fill="none" viewBox="0 0 24 24"
                stroke="currentColor">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2}
                  d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
              </svg>
              {t('home.quickStart')}
            </h3>
            <p className="text-sm text-[var(--foreground)] mb-3">{t('home.enterRepoUrl')}</p>
            <div className="grid grid-cols-1 gap-3 text-xs text-[var(--muted)]">
              <div
                className="bg-[var(--background)]/70 p-3 rounded border border-[var(--border-color)] font-mono overflow-x-hidden whitespace-nowrap"
              >/path/to/local/repo
              </div>
              <div
                className="bg-[var(--background)]/70 p-3 rounded border border-[var(--border-color)] font-mono overflow-x-hidden whitespace-nowrap"
              >https://gitlab.your-company.com/group/project
              </div>
              <div
                className="bg-[var(--background)]/70 p-3 rounded border border-[var(--border-color)] font-mono overflow-x-hidden whitespace-nowrap"
              >owner/repo
              </div>
              <div
                className="bg-[var(--background)]/70 p-3 rounded border border-[var(--border-color)] font-mono overflow-x-hidden whitespace-nowrap"
              >https://github.com/owner/repo
              </div>
            </div>
          </div>

          {/* Visualization section - improved for better visibility */}
          <div
            className="w-full max-w-2xl mb-8 bg-[var(--background)]/70 rounded-lg p-6 border border-[var(--border-color)]">
            <div className="flex flex-col sm:flex-row items-start sm:items-center gap-2 mb-4">
              <svg xmlns="http://www.w3.org/2000/svg"
                className="h-5 w-5 text-[var(--accent-primary)] flex-shrink-0 mt-0.5 sm:mt-0" fill="none"
                viewBox="0 0 24 24" stroke="currentColor">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2}
                  d="M9 12l2 2 4-4m5.618-4.016A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z" />
              </svg>
              <h3 className="text-base font-semibold text-[var(--foreground)] font-serif">{t('home.advancedVisualization')}</h3>
            </div>
            <p className="text-sm text-[var(--foreground)] mb-5 leading-relaxed">
              {t('home.diagramDescription')}
            </p>

            {/* Diagrams with improved layout */}
            <div className="grid grid-cols-1 gap-6">
              <div className="bg-[var(--card-bg)] p-4 rounded-lg border border-[var(--border-color)] shadow-custom">
                <h4 className="text-sm font-medium text-[var(--foreground)] mb-3 font-serif">{t('home.flowDiagram')}</h4>
                <Mermaid chart={DEMO_FLOW_CHART} />
              </div>

              <div className="bg-[var(--card-bg)] p-4 rounded-lg border border-[var(--border-color)] shadow-custom">
                <h4 className="text-sm font-medium text-[var(--foreground)] mb-3 font-serif">{t('home.sequenceDiagram')}</h4>
                <Mermaid chart={DEMO_SEQUENCE_CHART} />
              </div>
            </div>
          </div>
            </>
          )}
        </div>
      </main>
    </div>
  );
}