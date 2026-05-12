/* eslint-disable @typescript-eslint/no-unused-vars */
'use client';

import Markdown from '@/components/Markdown';
import ModelSelectionModal from '@/components/ModelSelectionModal';
import ThemeToggle from '@/components/theme-toggle';
import GitBanner from '@/components/GitBanner';
import WikiTreeView from '@/components/WikiTreeView';
import GuidanceModal from '@/components/GuidanceModal';
import { useLanguage } from '@/contexts/LanguageContext';
import { RepoInfo } from '@/types/repoinfo';
import getRepoUrl from '@/utils/getRepoUrl';
import { extractUrlDomain, extractUrlPath } from '@/utils/urlDecoder';
import Link from 'next/link';
import { useParams, useSearchParams } from 'next/navigation';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { FaBitbucket, FaBookOpen, FaComments, FaDownload, FaExclamationTriangle, FaFileExport, FaFolder, FaGithub, FaGitlab, FaHome, FaSync, FaTimes, FaTrashAlt } from 'react-icons/fa';
import { FullRegenModal } from '@/components/jobs/FullRegenModal';
import { IdempotencyConflictModal } from '@/components/jobs/IdempotencyConflictModal';
import { AutoUpdateCard } from '@/components/jobs/AutoUpdateCard';
// Define the WikiSection and WikiStructure types directly in this file
// since the imported types don't have the sections and rootSections properties
interface WikiSection {
  id: string;
  title: string;
  pages: string[];
  subsections?: string[];
}

interface WikiPage {
  id: string;
  title: string;
  content: string;
  filePaths: string[];
  importance: 'high' | 'medium' | 'low';
  relatedPages: string[];
  parentId?: string;
  isSection?: boolean;
  children?: string[];
}

interface WikiStructure {
  id: string;
  title: string;
  description: string;
  pages: WikiPage[];
  sections: WikiSection[];
  rootSections: string[];
}

// Add CSS styles for wiki with Japanese aesthetic
const wikiStyles = `
  .prose code {
    @apply bg-[var(--background)]/70 px-1.5 py-0.5 rounded font-mono text-xs border border-[var(--border-color)];
  }

  .prose pre {
    @apply bg-[var(--background)]/80 text-[var(--foreground)] rounded-md p-4 overflow-x-auto border border-[var(--border-color)] shadow-sm;
  }

  .prose h1, .prose h2, .prose h3, .prose h4 {
    @apply font-serif text-[var(--foreground)];
  }

  .prose p {
    @apply text-[var(--foreground)] leading-relaxed;
  }

  .prose a {
    @apply text-[var(--accent-primary)] hover:text-[var(--highlight)] transition-colors no-underline border-b border-[var(--border-color)] hover:border-[var(--accent-primary)];
  }

  .prose blockquote {
    @apply border-l-4 border-[var(--accent-primary)]/30 bg-[var(--background)]/30 pl-4 py-1 italic;
  }

  .prose ul, .prose ol {
    @apply text-[var(--foreground)];
  }

  .prose table {
    @apply border-collapse border border-[var(--border-color)];
  }

  .prose th {
    @apply bg-[var(--background)]/70 text-[var(--foreground)] p-2 border border-[var(--border-color)];
  }

  .prose td {
    @apply p-2 border border-[var(--border-color)];
  }
`;

// Helper function to generate cache key for localStorage
const getCacheKey = (owner: string, repo: string, repoType: string, language: string): string => {
  return `prelude_cache_${repoType}_${owner}_${repo}_${language}`;
};

// Resolve a relative .md href to a page ID in generatedPages.
// Handles: ./page-1.md, ./arch.md (same-module), ./modules/webservice/pages/page-1.md (cross-module)
function resolveWikiHref(
  href: string,
  currentPageId: string | undefined,
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  generatedPages: Record<string, any>,
): string | undefined {
  if (!href) return undefined;
  const stem = href.split('/').pop()?.replace(/\.md$/, '');
  if (!stem) return undefined;

  // Cross-module: ./modules/{mod}/pages/{stem}.md
  const modMatch = href.match(/\/modules\/([^/]+)\/pages\/([^/]+)\.md$/i);
  if (modMatch) {
    const mod = modMatch[1].toLowerCase();
    const s = modMatch[2];
    if (generatedPages[`${mod}__${s}`]) return `${mod}__${s}`;
    // index.md removed from UI — fall back to first page of that module
    if (s === 'index') {
      const firstPage = Object.keys(generatedPages).find(id => id.startsWith(`${mod}__`));
      if (firstPage) return firstPage;
    }
  }

  // Same-module: if current page is namespaced, try same prefix
  if (currentPageId?.includes('__')) {
    const prefix = currentPageId.split('__')[0];
    if (generatedPages[`${prefix}__${stem}`]) return `${prefix}__${stem}`;
  }

  // Single-module: stem is the page ID
  if (generatedPages[stem]) return stem;
  return undefined;
}

// Helper function to add tokens and other parameters to request body
const addTokensToRequestBody = (
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  requestBody: Record<string, any>,
  token: string,
  repoType: string,
  provider: string = '',
  model: string = '',
  isCustomModel: boolean = false,
  customModel: string = '',
  language: string = 'en',
  excludedDirs?: string,
  excludedFiles?: string,
  includedDirs?: string,
  includedFiles?: string
): void => {
  if (token !== '') {
    requestBody.token = token;
  }

  // Add provider-based model selection parameters
  requestBody.provider = provider;
  requestBody.model = model;
  if (isCustomModel && customModel) {
    requestBody.custom_model = customModel;
  }

  requestBody.language = language;

  // Add file filter parameters if provided
  if (excludedDirs) {
    requestBody.excluded_dirs = excludedDirs;
  }
  if (excludedFiles) {
    requestBody.excluded_files = excludedFiles;
  }
  if (includedDirs) {
    requestBody.included_dirs = includedDirs;
  }
  if (includedFiles) {
    requestBody.included_files = includedFiles;
  }

};

const createGithubHeaders = (githubToken: string): HeadersInit => {
  const headers: HeadersInit = {
    'Accept': 'application/vnd.github.v3+json'
  };

  if (githubToken) {
    headers['Authorization'] = `Bearer ${githubToken}`;
  }

  return headers;
};

const createGitlabHeaders = (gitlabToken: string): HeadersInit => {
  const headers: HeadersInit = {
    'Content-Type': 'application/json',
  };

  if (gitlabToken) {
    headers['PRIVATE-TOKEN'] = gitlabToken;
  }

  return headers;
};

const createBitbucketHeaders = (bitbucketToken: string): HeadersInit => {
  const headers: HeadersInit = {
    'Content-Type': 'application/json',
  };

  if (bitbucketToken) {
    headers['Authorization'] = `Bearer ${bitbucketToken}`;
  }

  return headers;
};


export default function RepoWikiPage() {
  // Get route parameters and search params
  const params = useParams();
  const searchParams = useSearchParams();

  // Extract owner and repo from route params
  const owner = params.owner as string;
  const repo = params.repo as string;

  // Extract tokens from search params
  const token = searchParams.get('token') || '';
  const localPath = searchParams.get('local_path') ? decodeURIComponent(searchParams.get('local_path') || '') : undefined;
  const repoUrl = searchParams.get('repo_url') ? decodeURIComponent(searchParams.get('repo_url') || '') : undefined;
  const language = searchParams.get('language') || 'en';
  const repoHost = (() => {
    if (!repoUrl) return '';
    try {
      return new URL(repoUrl).hostname.toLowerCase();
    } catch (e) {
      console.warn(`Invalid repoUrl provided: ${repoUrl}`);
      return '';
    }
  })();
  const repoType = repoHost?.includes('bitbucket')
    ? 'bitbucket'
    : repoHost?.includes('gitlab')
      ? 'gitlab'
      : repoHost?.includes('github')
        ? 'github'
        : searchParams.get('type') || 'github';

  // Import language context for translations
  const { messages } = useLanguage();

  // Initialize repo info
  const repoInfo = useMemo<RepoInfo>(() => ({
    owner,
    repo,
    type: repoType,
    token: token || null,
    localPath: localPath || null,
    repoUrl: repoUrl || null
  }), [owner, repo, repoType, localPath, repoUrl, token]);

  // State variables
  const [isLoading, setIsLoading] = useState(true);
  const [loadingMessage, setLoadingMessage] = useState<string | undefined>(
    messages.loading?.initializing || 'Initializing context generation...'
  );
  const [error, setError] = useState<string | null>(null);
  const [wikiStructure, setWikiStructure] = useState<WikiStructure | undefined>();
  const [currentPageId, setCurrentPageId] = useState<string | undefined>();
  const [generatedPages, setGeneratedPages] = useState<Record<string, WikiPage>>({});
  const [isExporting, setIsExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);
  const [originalMarkdown, setOriginalMarkdown] = useState<Record<string, string>>({});
  const [currentToken, setCurrentToken] = useState(token); // Track current effective token
  const [effectiveRepoInfo, setEffectiveRepoInfo] = useState(repoInfo); // Track effective repo info with cached data
  const [embeddingError, setEmbeddingError] = useState(false);

  const [showModelOptions, setShowModelOptions] = useState(false); // Controls whether to show model options
  const excludedDirs = searchParams.get('excluded_dirs') || '';
  const excludedFiles = searchParams.get('excluded_files') || '';
  const [modelExcludedDirs, setModelExcludedDirs] = useState(excludedDirs);
  const [modelExcludedFiles, setModelExcludedFiles] = useState(excludedFiles);
  const includedDirs = searchParams.get('included_dirs') || '';
  const includedFiles = searchParams.get('included_files') || '';
  const [modelIncludedDirs, setModelIncludedDirs] = useState(includedDirs);
  const [modelIncludedFiles, setModelIncludedFiles] = useState(includedFiles);


  // Create a flag to ensure the effect only runs once
  const effectRan = React.useRef(false);

  // Authentication state
  const [authRequired, setAuthRequired] = useState<boolean>(false);
  const [authCode, setAuthCode] = useState<string>('');
  const [isAuthLoading, setIsAuthLoading] = useState<boolean>(true);

  // Default branch state
  const [defaultBranch, setDefaultBranch] = useState<string>('main');

  const [currentJobId, setCurrentJobId] = useState<string | null>(null);
  const pollingRef = useRef<NodeJS.Timeout | null>(null);

  // Repo-specific guidance (content of <repo>/.prelude/guidance.md)
  // If the home page stashed pending guidance, pick it up on mount.
  const [guidanceText, setGuidanceText] = useState<string>(() => {
    if (typeof window === 'undefined') return '';
    try {
      const key = `prelude:pending-guidance:${owner}/${repo}`;
      const pending = sessionStorage.getItem(key);
      if (pending) {
        sessionStorage.removeItem(key);
        return pending;
      }
    } catch { /* noop */ }
    return '';
  });
  const [guidanceFileText, setGuidanceFileText] = useState<string>('');  // last-loaded from server
  const [guidancePath, setGuidancePath] = useState<string>('');
  const [showGuidance, setShowGuidance] = useState<boolean>(false);
  const [guidanceBusy, setGuidanceBusy] = useState<boolean>(false);
  const [guidanceSaveOnRun] = useState<boolean>(false);

  // Git info captured at context-generation time (branch/commit/dirty/generated_at)
  const [gitInfo, setGitInfo] = useState<import('@/components/GitBanner').GitInfo | null>(null);
  // Guidance frozen in the manifest at generation time (what was actually used)
  const [guidanceUsed, setGuidanceUsed] = useState<string | null>(null);
  // Regenerate flow (used for spinner on the editor button)
  const [regenerating, setRegenerating] = useState<boolean>(false);
  // FULL_REGEN flow — explicit "delete everything and rebuild" path
  // distinct from the existing Regenerate Context button (which routes
  // through ModelSelectionModal and the legacy /api/wiki/generate
  // resume-from-disk path).
  const [showFullRegenModal, setShowFullRegenModal] = useState(false);
  // Idempotency conflict on POST /api/wiki/generate — populated when the
  // backend returns 409 because an active job for this (repo, params)
  // already exists with different params.
  const [idempotencyConflict, setIdempotencyConflict] = useState<{
    existing_job_id: string;
    existing_params: Record<string, unknown>;
    attempted_params: Record<string, unknown>;
  } | null>(null);

  // Backend-driven context generation
  const startBackendGeneration = useCallback(async () => {
    setIsLoading(true);
    setError(null);
    setLoadingMessage('Starting context generation...');

    try {
      const repoUrl = getRepoUrl(effectiveRepoInfo);
      const requestBody: Record<string, unknown> = {
        owner: effectiveRepoInfo.owner,
        repo: effectiveRepoInfo.repo,
        repo_type: effectiveRepoInfo.type,
        provider: 'claude-code-subscription',
        model: 'sonnet',
        language,
      };
      if (effectiveRepoInfo.type === 'local' && effectiveRepoInfo.localPath) {
        requestBody.local_path = effectiveRepoInfo.localPath;
      } else {
        requestBody.repo_url = repoUrl;
      }
      if (currentToken) requestBody.token = currentToken;
      if (modelExcludedDirs) requestBody.excluded_dirs = modelExcludedDirs;
      if (modelExcludedFiles) requestBody.excluded_files = modelExcludedFiles;
      if (modelIncludedDirs) requestBody.included_dirs = modelIncludedDirs;
      if (modelIncludedFiles) requestBody.included_files = modelIncludedFiles;
      // Only send custom_guidance when it differs from the on-disk file.
      // Otherwise leave it out so the backend reads the file itself.
      if (guidanceText.trim() && guidanceText !== guidanceFileText) {
        requestBody.custom_guidance = guidanceText;
        if (guidanceSaveOnRun) requestBody.custom_guidance_save = true;
      }

      const response = await fetch('/api/wiki/generate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(requestBody),
      });

      // 409 — an active job for this repo exists with different params.
      // Surface the IdempotencyConflictModal so the user can decide
      // whether to view the existing job or cancel and start fresh.
      if (response.status === 409) {
        const body = await response.json().catch(() => ({}));
        const detail = body?.detail ?? {};
        if (detail?.error === 'idempotency_conflict' && detail?.existing_job_id) {
          setIdempotencyConflict({
            existing_job_id: detail.existing_job_id,
            existing_params: detail.existing_params ?? {},
            attempted_params: requestBody as Record<string, unknown>,
          });
          setIsLoading(false);
          setLoadingMessage(undefined);
          return;
        }
      }

      if (!response.ok) {
        throw new Error(`Failed to start generation: ${response.status}`);
      }

      const { job_id } = await response.json();
      setCurrentJobId(job_id);
      console.log('Started backend generation job:', job_id);

      // Start polling
      pollingRef.current = setInterval(async () => {
        try {
          const statusRes = await fetch(`/api/wiki/status/${job_id}`);
          if (!statusRes.ok) return;
          const status = await statusRes.json();

          // Update loading message
          setLoadingMessage(status.current_step || `Generating: ${status.pages_completed}/${status.pages_total} pages`);

          // Update wiki structure when available
          if (status.wiki_structure && status.wiki_structure.pages) {
            const structure: WikiStructure = {
              ...status.wiki_structure,
              sections: status.wiki_structure.sections || [],
              rootSections: status.wiki_structure.rootSections || [],
            };
            setWikiStructure(structure);
            if (!currentPageId && structure.pages.length > 0) {
              setCurrentPageId(structure.pages[0].id);
            }
          }

          // Update completed pages
          if (status.completed_pages && Object.keys(status.completed_pages).length > 0) {
            setGeneratedPages(prev => ({ ...prev, ...status.completed_pages }));
          }

          // Check terminal states
          if (status.status === 'completed') {
            if (pollingRef.current) clearInterval(pollingRef.current);
            setIsLoading(false);
            setLoadingMessage(undefined);
            console.log('Backend generation completed');
          } else if (status.status === 'failed') {
            if (pollingRef.current) clearInterval(pollingRef.current);
            setIsLoading(false);
            setError(status.error || 'Context generation failed');
            setLoadingMessage(undefined);
          } else if (status.status === 'cancelled') {
            if (pollingRef.current) clearInterval(pollingRef.current);
            setIsLoading(false);
            setLoadingMessage(undefined);
          }
        } catch (pollError) {
          console.error('Polling error:', pollError);
        }
      }, 2000);

    } catch (err) {
      console.error('Failed to start backend generation:', err);
      setError(err instanceof Error ? err.message : 'Failed to start generation');
      setIsLoading(false);
    }
  }, [effectiveRepoInfo, language, currentToken,
      modelExcludedDirs, modelExcludedFiles, modelIncludedDirs, modelIncludedFiles, currentPageId,
      guidanceText, guidanceFileText, guidanceSaveOnRun]);

  // Cleanup polling on unmount
  useEffect(() => {
    return () => {
      if (pollingRef.current) clearInterval(pollingRef.current);
    };
  }, []);

  // Helper function to generate proper repository file URLs
  const generateFileUrl = useCallback((filePath: string): string => {
    if (effectiveRepoInfo.type === 'local') {
      // For local repositories, we can't generate web URLs
      return filePath;
    }

    const repoUrl = effectiveRepoInfo.repoUrl;
    if (!repoUrl) {
      return filePath;
    }

    try {
      const url = new URL(repoUrl);
      const hostname = url.hostname;
      
      if (hostname === 'github.com' || hostname.includes('github')) {
        // GitHub URL format: https://github.com/owner/repo/blob/branch/path
        return `${repoUrl}/blob/${defaultBranch}/${filePath}`;
      } else if (hostname === 'gitlab.com' || hostname.includes('gitlab')) {
        // GitLab URL format: https://gitlab.com/owner/repo/-/blob/branch/path
        return `${repoUrl}/-/blob/${defaultBranch}/${filePath}`;
      } else if (hostname === 'bitbucket.org' || hostname.includes('bitbucket')) {
        // Bitbucket URL format: https://bitbucket.org/owner/repo/src/branch/path
        return `${repoUrl}/src/${defaultBranch}/${filePath}`;
      }
    } catch (error) {
      console.warn('Error generating file URL:', error);
    }

    // Fallback to just the file path
    return filePath;
  }, [effectiveRepoInfo, defaultBranch]);

  // Memoize repo info to avoid triggering updates in callbacks

  // Add useEffect to handle scroll reset
  useEffect(() => {
    // Scroll to top when currentPageId changes
    const wikiContent = document.getElementById('wiki-content');
    if (wikiContent) {
      wikiContent.scrollTo({ top: 0, behavior: 'smooth' });
    }
  }, [currentPageId]);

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




  // Function to export wiki content
  const exportWiki = useCallback(async (format: 'markdown' | 'json') => {
    if (!wikiStructure || Object.keys(generatedPages).length === 0) {
      setExportError('No context to export');
      return;
    }

    try {
      setIsExporting(true);
      setExportError(null);
      setLoadingMessage(`${language === 'ja' ? 'コンテキストを' : 'Exporting context as '} ${format} ${language === 'ja' ? 'としてエクスポート中...' : '...'}`);

      // Prepare the pages for export
      const pagesToExport = wikiStructure.pages.map(page => {
        // Use the generated content if available, otherwise use an empty string
        const content = generatedPages[page.id]?.content || 'Content not generated';
        return {
          ...page,
          content
        };
      });

      // Get repository URL
      const repoUrl = getRepoUrl(effectiveRepoInfo);

      // Make API call to export wiki
      const response = await fetch(`/export/wiki`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          repo_url: repoUrl,
          type: effectiveRepoInfo.type,
          pages: pagesToExport,
          format
        })
      });

      if (!response.ok) {
        const errorText = await response.text().catch(() => 'No error details available');
        throw new Error(`Error exporting context: ${response.status} - ${errorText}`);
      }

      // Get the filename from the Content-Disposition header if available
      const contentDisposition = response.headers.get('Content-Disposition');
      let filename = `${effectiveRepoInfo.repo}_context.${format === 'markdown' ? 'md' : 'json'}`;

      if (contentDisposition) {
        const filenameMatch = contentDisposition.match(/filename=(.+)/);
        if (filenameMatch && filenameMatch[1]) {
          filename = filenameMatch[1].replace(/"/g, '');
        }
      }

      // Convert the response to a blob and download it
      const blob = await response.blob();
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      window.URL.revokeObjectURL(url);
      document.body.removeChild(a);

    } catch (err) {
      console.error('Error exporting context:', err);
      const errorMessage = err instanceof Error ? err.message : 'Unknown error during export';
      setExportError(errorMessage);
    } finally {
      setIsExporting(false);
      setLoadingMessage(undefined);
    }
  }, [wikiStructure, generatedPages, effectiveRepoInfo, language]);

  // No longer needed as we use the modal directly

  const confirmRefresh = useCallback(async (newToken?: string) => {
    setShowModelOptions(false);
    setLoadingMessage(messages.loading?.clearingCache || 'Clearing server cache...');
    setIsLoading(true); // Show loading indicator immediately

    try {
      const params = new URLSearchParams({
        owner: effectiveRepoInfo.owner,
        repo: effectiveRepoInfo.repo,
        repo_type: effectiveRepoInfo.type,
        language: language,
        provider: 'claude-code-subscription',
        model: 'sonnet',
        authorization_code: authCode,
      });

      // Add file filters configuration
      if (modelExcludedDirs) {
        params.append('excluded_dirs', modelExcludedDirs);
      }
      if (modelExcludedFiles) {
        params.append('excluded_files', modelExcludedFiles);
      }

      if(authRequired && !authCode) {
        setIsLoading(false);
        console.error("Authorization code is required");
        setError('Authorization code is required');
        return;
      }

      const response = await fetch(`/api/wiki_cache?${params.toString()}`, {
        method: 'DELETE',
        headers: {
          'Accept': 'application/json',
        }
      });

      if (response.ok) {
        console.log('Server-side context cache cleared successfully.');
        // Optionally, show a success message for cache clearing if desired
        // setLoadingMessage('Cache cleared. Refreshing context...');
      } else {
        const errorText = await response.text();
        console.warn(`Failed to clear server-side context cache (status: ${response.status}): ${errorText}. Proceeding with refresh anyway.`);
        // Optionally, inform the user about the cache clear failure but that refresh will still attempt
        // setError(\`Cache clear failed: ${errorText}. Trying to refresh...\`);
        if(response.status == 401) {
          setIsLoading(false);
          setLoadingMessage(undefined);
          setError('Failed to validate the authorization code');
          console.error('Failed to validate the authorization code')
          return;
        }
      }
    } catch (err) {
      console.warn('Error calling DELETE /api/wiki_cache:', err);
      setIsLoading(false);
      setEmbeddingError(false); // Reset embedding error state
      // Optionally, inform the user about the cache clear error
      // setError(\`Error clearing cache: ${err instanceof Error ? err.message : String(err)}. Trying to refresh...\`);
      throw err;
    }

    // Update token if provided
    if (newToken) {
      // Update current token state
      setCurrentToken(newToken);
      // Update the URL parameters to include the new token
      const currentUrl = new URL(window.location.href);
      currentUrl.searchParams.set('token', newToken);
      window.history.replaceState({}, '', currentUrl.toString());
    }

    // Proceed with the rest of the refresh logic
    console.log('Refreshing context. Server cache will be overwritten upon new generation if not cleared.');

    // Clear the localStorage cache (if any remnants or if it was used before this change)
    const localStorageCacheKey = getCacheKey(effectiveRepoInfo.owner, effectiveRepoInfo.repo, effectiveRepoInfo.type, language);
    localStorage.removeItem(localStorageCacheKey);

    // Allow the main data loading useEffect to run again
    effectRan.current = false;

    // Reset all state
    setWikiStructure(undefined);
    setCurrentPageId(undefined);
    setGeneratedPages({});
    setError(null);
    setEmbeddingError(false);
    setIsLoading(true);
    setLoadingMessage(messages.loading?.initializing || 'Initializing context generation...');
  }, [effectiveRepoInfo, language, messages.loading, modelExcludedDirs, modelExcludedFiles, authCode, authRequired]);

  // Start context generation when component mounts
  useEffect(() => {
    if (effectRan.current === false) {
      effectRan.current = true; // Set to true immediately to prevent re-entry due to StrictMode

      const loadData = async () => {
        // Try loading from server-side cache first
        setLoadingMessage(messages.loading?.fetchingCache || 'Checking for cached context...');
        try {
          const params = new URLSearchParams({
            owner: effectiveRepoInfo.owner,
            repo: effectiveRepoInfo.repo,
            repo_type: effectiveRepoInfo.type,
            language: language,
          });
          const response = await fetch(`/api/wiki_cache?${params.toString()}`);

          if (response.ok) {
            const cachedData = await response.json(); // Returns null if no cache
            if (cachedData && cachedData.wiki_structure && cachedData.generated_pages && Object.keys(cachedData.generated_pages).length > 0) {
              console.log('Using server-cached context data');

              // Capture git info + frozen guidance-used if present
              if (cachedData.git) setGitInfo(cachedData.git);
              if (typeof cachedData.guidance_used !== 'undefined') setGuidanceUsed(cachedData.guidance_used ?? null);

              // Update repoInfo
              if(cachedData.repo) {
                setEffectiveRepoInfo(cachedData.repo);
              } else if (cachedData.repo_url && !effectiveRepoInfo.repoUrl) {
                const updatedRepoInfo = { ...effectiveRepoInfo, repoUrl: cachedData.repo_url };
                setEffectiveRepoInfo(updatedRepoInfo); // Update effective repo info state
                console.log('Using cached repo_url:', cachedData.repo_url);
              }

              // Ensure the cached structure has sections and rootSections
              const cachedStructure = {
                ...cachedData.wiki_structure,
                sections: cachedData.wiki_structure.sections || [],
                rootSections: cachedData.wiki_structure.rootSections || []
              };

              // If sections or rootSections are missing, create intelligent ones based on page titles
              if (!cachedStructure.sections.length || !cachedStructure.rootSections.length) {
                const pages = cachedStructure.pages;
                const sections: WikiSection[] = [];
                const rootSections: string[] = [];

                // Group pages by common prefixes or categories
                const pageClusters = new Map<string, WikiPage[]>();

                // Define common categories that might appear in page titles
                const categories = [
                  { id: 'overview', title: 'Overview', keywords: ['overview', 'introduction', 'about'] },
                  { id: 'architecture', title: 'Architecture', keywords: ['architecture', 'structure', 'design', 'system'] },
                  { id: 'features', title: 'Core Features', keywords: ['feature', 'functionality', 'core'] },
                  { id: 'components', title: 'Components', keywords: ['component', 'module', 'widget'] },
                  { id: 'api', title: 'API', keywords: ['api', 'endpoint', 'service', 'server'] },
                  { id: 'data', title: 'Data Flow', keywords: ['data', 'flow', 'pipeline', 'storage'] },
                  { id: 'models', title: 'Models', keywords: ['model', 'ai', 'ml', 'integration'] },
                  { id: 'ui', title: 'User Interface', keywords: ['ui', 'interface', 'frontend', 'page'] },
                  { id: 'setup', title: 'Setup & Configuration', keywords: ['setup', 'config', 'installation', 'deploy'] }
                ];

                // Initialize clusters with empty arrays
                categories.forEach(category => {
                  pageClusters.set(category.id, []);
                });

                // Add an "Other" category for pages that don't match any category
                pageClusters.set('other', []);

                // Assign pages to categories based on title keywords
                pages.forEach((page: WikiPage) => {
                  const title = page.title.toLowerCase();
                  let assigned = false;

                  // Try to find a matching category
                  for (const category of categories) {
                    if (category.keywords.some(keyword => title.includes(keyword))) {
                      pageClusters.get(category.id)?.push(page);
                      assigned = true;
                      break;
                    }
                  }

                  // If no category matched, put in "Other"
                  if (!assigned) {
                    pageClusters.get('other')?.push(page);
                  }
                });

                // Create sections for non-empty categories
                for (const [categoryId, categoryPages] of pageClusters.entries()) {
                  if (categoryPages.length > 0) {
                    const category = categories.find(c => c.id === categoryId) ||
                                    { id: categoryId, title: categoryId === 'other' ? 'Other' : categoryId.charAt(0).toUpperCase() + categoryId.slice(1) };

                    const sectionId = `section-${categoryId}`;
                    sections.push({
                      id: sectionId,
                      title: category.title,
                      pages: categoryPages.map((p: WikiPage) => p.id)
                    });
                    rootSections.push(sectionId);

                    // Update page parentId
                    categoryPages.forEach((page: WikiPage) => {
                      page.parentId = sectionId;
                    });
                  }
                }

                // If we still have no sections (unlikely), fall back to importance-based grouping
                if (sections.length === 0) {
                  const highImportancePages = pages.filter((p: WikiPage) => p.importance === 'high').map((p: WikiPage) => p.id);
                  const mediumImportancePages = pages.filter((p: WikiPage) => p.importance === 'medium').map((p: WikiPage) => p.id);
                  const lowImportancePages = pages.filter((p: WikiPage) => p.importance === 'low').map((p: WikiPage) => p.id);

                  if (highImportancePages.length > 0) {
                    sections.push({
                      id: 'section-high',
                      title: 'Core Components',
                      pages: highImportancePages
                    });
                    rootSections.push('section-high');
                  }

                  if (mediumImportancePages.length > 0) {
                    sections.push({
                      id: 'section-medium',
                      title: 'Key Features',
                      pages: mediumImportancePages
                    });
                    rootSections.push('section-medium');
                  }

                  if (lowImportancePages.length > 0) {
                    sections.push({
                      id: 'section-low',
                      title: 'Additional Information',
                      pages: lowImportancePages
                    });
                    rootSections.push('section-low');
                  }
                }

                cachedStructure.sections = sections;
                cachedStructure.rootSections = rootSections;
              }

              setWikiStructure(cachedStructure);
              setGeneratedPages(cachedData.generated_pages);
              setCurrentPageId(cachedStructure.pages.length > 0 ? cachedStructure.pages[0].id : undefined);
              setIsLoading(false);
              setEmbeddingError(false);
              setLoadingMessage(undefined);
              return; // Exit if cache is successfully loaded
            } else {
              console.log('No valid context data in server cache or cache is empty.');
            }
          } else {
            // Log error but proceed to fetch structure, as cache is optional
            console.error('Error fetching context cache from server:', response.status, await response.text());
          }
        } catch (error) {
          console.error('Error loading from server cache:', error);
          // Proceed to fetch structure if cache loading fails
        }

        // If we reached here, either there was no cache, it was invalid, or an error occurred
        // Kick off backend-driven context generation
        console.log('Starting backend context generation');
        startBackendGeneration();
      };

      loadData();

    } else {
      console.log('Skipping duplicate repository fetch/cache check');
    }

  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [effectiveRepoInfo, effectiveRepoInfo.owner, effectiveRepoInfo.repo, effectiveRepoInfo.type, language, messages.loading?.fetchingCache, startBackendGeneration]);

  // Load stored guidance for this repo identity (any repo type).
  useEffect(() => {
    if (!effectiveRepoInfo.owner || !effectiveRepoInfo.repo || !effectiveRepoInfo.type) return;
    const qs = new URLSearchParams({
      owner: effectiveRepoInfo.owner,
      repo: effectiveRepoInfo.repo,
      repo_type: effectiveRepoInfo.type,
    }).toString();
    fetch(`/api/wiki/guidance?${qs}`)
      .then(r => r.ok ? r.json() : null)
      .then(d => {
        if (d) {
          setGuidanceText(d.text || '');
          setGuidanceFileText(d.text || '');
          setGuidancePath(d.path || '');
        }
      })
      .catch(e => console.warn('guidance load failed', e));
  }, [effectiveRepoInfo.owner, effectiveRepoInfo.repo, effectiveRepoInfo.type]);

  const saveGuidance = useCallback(async () => {
    setGuidanceBusy(true);
    try {
      const res = await fetch('/api/wiki/guidance', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          owner: effectiveRepoInfo.owner,
          repo: effectiveRepoInfo.repo,
          repo_type: effectiveRepoInfo.type,
          text: guidanceText,
        }),
      });
      if (!res.ok) throw new Error(`save failed: ${res.status}`);
      setGuidanceFileText(guidanceText);
    } finally {
      setGuidanceBusy(false);
    }
  }, [effectiveRepoInfo.owner, effectiveRepoInfo.repo, effectiveRepoInfo.type, guidanceText]);

  const regenerateWithGuidance = useCallback(async () => {
    setGuidanceBusy(true);
    setRegenerating(true);
    try {
      const res = await fetch('/api/wiki/guidance/regenerate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          owner: effectiveRepoInfo.owner,
          repo: effectiveRepoInfo.repo,
          repo_type: effectiveRepoInfo.type,
          language,
          local_path: effectiveRepoInfo.localPath,
          text: guidanceText,
          provider: 'claude-code-subscription',
          model: 'sonnet',
        }),
      });
      if (!res.ok) throw new Error(`regenerate failed: ${res.status}`);
      const body = await res.json();
      setCurrentJobId(body.job_id);
      // The on-disk guidance is now what we just sent
      setGuidanceFileText(guidanceText);
      setShowGuidance(false);
      // Reset view so the viewer shows the in-progress state
      setCurrentPageId(undefined);
      setWikiStructure(undefined);
      setGeneratedPages({});
      setIsLoading(true);
      setLoadingMessage('Regenerating context with new guidance…');
    } catch (e) {
      console.error(e);
      alert(`Regenerate failed: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setGuidanceBusy(false);
      setRegenerating(false);
    }
  }, [effectiveRepoInfo, language, guidanceText]);


  const handlePageSelect = (pageId: string) => {
    if (currentPageId != pageId) {
      setCurrentPageId(pageId)
    }
  };

  const [isModelSelectionModalOpen, setIsModelSelectionModalOpen] = useState(false);

  return (
    <div className="h-screen paper-texture p-4 md:p-8 flex flex-col">
      <style>{wikiStyles}</style>

      <header className="max-w-[90%] xl:max-w-[1400px] mx-auto mb-8 h-fit w-full">
        <div className="flex items-center justify-between gap-4">
          <Link href="/" className="text-[var(--accent-primary)] hover:text-[var(--highlight)] flex items-center gap-1.5 transition-colors border-b border-[var(--border-color)] hover:border-[var(--accent-primary)] pb-0.5">
            <FaHome /> {messages.repoPage?.home || 'Home'}
          </Link>
          <ThemeToggle />
        </div>
      </header>

      <main className="flex-1 max-w-[90%] xl:max-w-[1400px] mx-auto overflow-y-auto">
        {isLoading ? (
          <div className="flex flex-col items-center justify-center p-8 bg-[var(--card-bg)] rounded-lg shadow-custom card-japanese">
            <div className="relative mb-6">
              <div className="absolute -inset-4 bg-[var(--accent-primary)]/10 rounded-full blur-md animate-pulse"></div>
              <div className="relative flex items-center justify-center">
                <div className="w-3 h-3 bg-[var(--accent-primary)]/70 rounded-full animate-pulse"></div>
                <div className="w-3 h-3 bg-[var(--accent-primary)]/70 rounded-full animate-pulse delay-75 mx-2"></div>
                <div className="w-3 h-3 bg-[var(--accent-primary)]/70 rounded-full animate-pulse delay-150"></div>
              </div>
            </div>
            <p className="text-[var(--foreground)] text-center mb-3 font-serif">
              {loadingMessage || messages.common?.loading || 'Loading...'}
              {isExporting && (messages.loading?.preparingDownload || ' Please wait while we prepare your download...')}
            </p>

            {/* Progress bar for page generation */}
            {wikiStructure && (() => {
              const completedCount = Object.keys(generatedPages).length;
              const totalCount = wikiStructure.pages.length;
              const pending = wikiStructure.pages.filter(p => !generatedPages[p.id]);
              const pendingCount = pending.length;
              return (
                <div className="w-full max-w-md mt-3">
                  <div className="bg-[var(--background)]/50 rounded-full h-2 mb-3 overflow-hidden border border-[var(--border-color)]">
                    <div
                      className="bg-[var(--accent-primary)] h-2 rounded-full transition-all duration-300 ease-in-out"
                      style={{
                        width: `${Math.max(5, 100 * completedCount / Math.max(totalCount, 1))}%`
                      }}
                    />
                  </div>
                  <p className="text-xs text-[var(--muted)] text-center">
                    {language === 'ja'
                      ? `${totalCount}ページ中${completedCount}ページ完了`
                      : messages.repoPage?.pagesCompleted
                          ? messages.repoPage.pagesCompleted
                              .replace('{completed}', completedCount.toString())
                              .replace('{total}', totalCount.toString())
                          : `${completedCount} of ${totalCount} pages completed`}
                  </p>

                  {/* Show list of pending pages */}
                  {pendingCount > 0 && (
                    <div className="mt-4 text-xs">
                      <p className="text-[var(--muted)] mb-2">
                        {messages.repoPage?.currentlyProcessing || 'Currently processing:'}
                      </p>
                      <ul className="text-[var(--foreground)] space-y-1">
                        {pending.slice(0, 3).map(p => (
                          <li key={p.id} className="truncate border-l-2 border-[var(--accent-primary)]/30 pl-2">{p.title}</li>
                        ))}
                        {pendingCount > 3 && (
                          <li className="text-[var(--muted)]">
                            {language === 'ja'
                              ? `...他に${pendingCount - 3}ページ`
                              : messages.repoPage?.andMorePages
                                  ? messages.repoPage.andMorePages.replace('{count}', (pendingCount - 3).toString())
                                  : `...and ${pendingCount - 3} more`}
                          </li>
                        )}
                      </ul>
                    </div>
                  )}
                </div>
              );
            })()}
          </div>
        ) : error ? (
          <div className="bg-[var(--highlight)]/5 border border-[var(--highlight)]/30 rounded-lg p-5 mb-4 shadow-sm">
            <div className="flex items-center text-[var(--highlight)] mb-3">
              <FaExclamationTriangle className="mr-2" />
              <span className="font-bold font-serif">{messages.repoPage?.errorTitle || messages.common?.error || 'Error'}</span>
            </div>
            <p className="text-[var(--foreground)] text-sm mb-3">{error}</p>
            <p className="text-[var(--muted)] text-xs">
              {embeddingError ? (
                messages.repoPage?.embeddingErrorDefault || 'This error is related to the document embedding system used for analyzing your repository. Please verify your embedding model configuration, API keys, and try again. If the issue persists, consider switching to a different embedding provider in the model settings.'
              ) : (
                messages.repoPage?.errorMessageDefault || 'Please check that your repository exists and is public. Valid formats are "owner/repo", "https://github.com/owner/repo", "https://gitlab.com/owner/repo", "https://bitbucket.org/owner/repo", or local folder paths like "C:\\path\\to\\folder" or "/path/to/folder".'
              )}
            </p>
            <div className="mt-5">
              <Link
                href="/"
                className="btn-japanese px-5 py-2 inline-flex items-center gap-1.5"
              >
                <FaHome className="text-sm" />
                {messages.repoPage?.backToHome || 'Back to Home'}
              </Link>
            </div>
          </div>
        ) : wikiStructure ? (
          <div className="h-full overflow-y-auto flex flex-col lg:flex-row gap-4 w-full overflow-hidden bg-[var(--card-bg)] rounded-lg shadow-custom card-japanese">
            {/* Wiki Navigation */}
            <div className="h-full w-full lg:w-[280px] xl:w-[320px] flex-shrink-0 bg-[var(--background)]/50 rounded-lg rounded-r-none p-5 border-b lg:border-b-0 lg:border-r border-[var(--border-color)] overflow-y-auto">
              <h3 className="text-lg font-bold text-[var(--foreground)] mb-3 font-serif">{wikiStructure.title}</h3>
              <p className="text-[var(--muted)] text-sm mb-5 leading-relaxed">{wikiStructure.description}</p>

              {/* Display repository info */}
              <div className="text-xs text-[var(--muted)] mb-2 flex items-center">
                {effectiveRepoInfo.type === 'local' ? (
                  <div className="flex items-center">
                    <FaFolder className="mr-2" />
                    <span className="break-all">{effectiveRepoInfo.localPath}</span>
                  </div>
                ) : (
                  <>
                    {effectiveRepoInfo.type === 'github' ? (
                      <FaGithub className="mr-2" />
                    ) : effectiveRepoInfo.type === 'gitlab' ? (
                      <FaGitlab className="mr-2" />
                    ) : (
                      <FaBitbucket className="mr-2" />
                    )}
                    <a
                      href={effectiveRepoInfo.repoUrl ?? ''}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="hover:text-[var(--accent-primary)] transition-colors border-b border-[var(--border-color)] hover:border-[var(--accent-primary)]"
                    >
                      {effectiveRepoInfo.owner}/{effectiveRepoInfo.repo}
                    </a>
                  </>
                )}
              </div>

              {/* Git metadata captured at context-generation time */}
              {gitInfo && <GitBanner git={gitInfo} variant="full" className="mb-3" />}


              {/* Refresh Wiki button */}
              <div className="mb-3">
                <button
                  onClick={() => setIsModelSelectionModalOpen(true)}
                  disabled={isLoading}
                  className="flex items-center w-full text-xs px-3 py-2 bg-[var(--background)] text-[var(--foreground)] rounded-md hover:bg-[var(--background)]/80 disabled:opacity-50 disabled:cursor-not-allowed border border-[var(--border-color)] transition-colors hover:cursor-pointer"
                >
                  <FaSync className={`mr-2 ${isLoading ? 'animate-spin' : ''}`} />
                  {messages.repoPage?.refreshWiki || 'Regenerate Context'}
                </button>
              </div>

              {/* Force-rebuild (FULL_REGEN) button. Distinct from the
                  Regenerate Context button above — that one resumes from
                  disk and skips already-completed pages. This one purges
                  every artifact and rebuilds from zero. Hidden when no
                  wiki has been generated yet. */}
              {Object.keys(generatedPages).length > 0 && (
                <div className="mb-3">
                  <button
                    onClick={() => setShowFullRegenModal(true)}
                    disabled={isLoading}
                    data-testid="force-rebuild-button"
                    className="flex items-center w-full text-xs px-3 py-2 bg-[var(--background)] text-[var(--foreground)] rounded-md hover:bg-red-50 dark:hover:bg-red-950/30 disabled:opacity-50 disabled:cursor-not-allowed border border-red-300 dark:border-red-700 text-red-700 dark:text-red-300 transition-colors hover:cursor-pointer"
                    title="Delete all generated pages and rebuild from scratch (FULL_REGEN)"
                  >
                    <FaTrashAlt className="mr-2" />
                    Force rebuild
                  </button>
                </div>
              )}

              {/* Auto-update card. Shown only after the wiki has been
                  generated (the schedule needs an existing wiki to
                  refresh against). Wired to STALE_UPDATE under the hood. */}
              {Object.keys(generatedPages).length > 0 && (
                <div className="mb-5">
                  <AutoUpdateCard
                    repoKey={`${effectiveRepoInfo.type}__${effectiveRepoInfo.owner}__${effectiveRepoInfo.repo}__${language}`}
                  />
                </div>
              )}

              {/* User Guidance button */}
              <div className="mb-5">
                <button
                  onClick={() => setShowGuidance(true)}
                  disabled={isLoading || regenerating}
                  className="flex items-center w-full text-xs px-3 py-2 bg-[var(--background)] text-[var(--foreground)] rounded-md hover:bg-[var(--background)]/80 disabled:opacity-50 disabled:cursor-not-allowed border border-[var(--border-color)] transition-colors hover:cursor-pointer"
                >
                  <FaBookOpen className="mr-2" />
                  {messages.repoPage?.userGuidance || 'User Guidance'}
                </button>
              </div>


              {/* Export buttons */}
              {Object.keys(generatedPages).length > 0 && (
                <div className="mb-5">
                  <h4 className="text-sm font-semibold text-[var(--foreground)] mb-3 font-serif">
                    {messages.repoPage?.exportWiki || 'Export Context'}
                  </h4>
                  <div className="flex flex-col gap-2">
                    <button
                      onClick={() => exportWiki('markdown')}
                      disabled={isExporting}
                      className="btn-japanese flex items-center text-xs px-3 py-2 rounded-md disabled:opacity-50 disabled:cursor-not-allowed"
                    >
                      <FaDownload className="mr-2" />
                      {messages.repoPage?.exportAsMarkdown || 'Export as Markdown'}
                    </button>
                    <button
                      onClick={() => exportWiki('json')}
                      disabled={isExporting}
                      className="flex items-center text-xs px-3 py-2 bg-[var(--background)] text-[var(--foreground)] rounded-md hover:bg-[var(--background)]/80 disabled:opacity-50 disabled:cursor-not-allowed border border-[var(--border-color)] transition-colors"
                    >
                      <FaFileExport className="mr-2" />
                      {messages.repoPage?.exportAsJson || 'Export as JSON'}
                    </button>
                  </div>
                  {exportError && (
                    <div className="mt-2 text-xs text-[var(--highlight)]">
                      {exportError}
                    </div>
                  )}
                </div>
              )}

              <h4 className="text-md font-semibold text-[var(--foreground)] mb-3 font-serif">
                {messages.repoPage?.pages || 'Pages'}
              </h4>
              <WikiTreeView
                wikiStructure={wikiStructure}
                currentPageId={currentPageId}
                onPageSelect={handlePageSelect}
                messages={messages.repoPage}
              />
            </div>

            {/* Wiki Content */}
            <div id="wiki-content" className="w-full flex-grow p-6 lg:p-8 overflow-y-auto">
              {currentPageId && generatedPages[currentPageId] ? (
                <div className="max-w-[900px] xl:max-w-[1000px] mx-auto">
                  <h3 className="text-xl font-bold text-[var(--foreground)] mb-4 break-words font-serif">
                    {generatedPages[currentPageId].title}
                  </h3>



                  <div className="prose prose-sm md:prose-base lg:prose-lg max-w-none">
                    <Markdown
                      content={generatedPages[currentPageId].content}
                      onWikiLinkClick={(href) => {
                        const target = resolveWikiHref(href, currentPageId, generatedPages);
                        if (target) setCurrentPageId(target);
                      }}
                    />
                  </div>

                  {generatedPages[currentPageId].relatedPages.length > 0 && (
                    <div className="mt-8 pt-4 border-t border-[var(--border-color)]">
                      <h4 className="text-sm font-semibold text-[var(--muted)] mb-3">
                        {messages.repoPage?.relatedPages || 'Related Pages:'}
                      </h4>
                      <div className="flex flex-wrap gap-2">
                        {generatedPages[currentPageId].relatedPages.map(relatedId => {
                          const relatedPage = wikiStructure.pages.find(p => p.id === relatedId);
                          return relatedPage ? (
                            <button
                              key={relatedId}
                              className="bg-[var(--accent-primary)]/10 hover:bg-[var(--accent-primary)]/20 text-xs text-[var(--accent-primary)] px-3 py-1.5 rounded-md transition-colors truncate max-w-full border border-[var(--accent-primary)]/20"
                              onClick={() => handlePageSelect(relatedId)}
                            >
                              {relatedPage.title}
                            </button>
                          ) : null;
                        })}
                      </div>
                    </div>
                  )}
                </div>
              ) : (
                <div className="flex flex-col items-center justify-center p-8 text-[var(--muted)] h-full">
                  <div className="relative mb-4">
                    <div className="absolute -inset-2 bg-[var(--accent-primary)]/5 rounded-full blur-md"></div>
                    <FaBookOpen className="text-4xl relative z-10" />
                  </div>
                  <p className="font-serif">
                    {messages.repoPage?.selectPagePrompt || 'Select a page from the navigation to view its content'}
                  </p>
                </div>
              )}
            </div>
          </div>
        ) : null}
      </main>

      <GuidanceModal
        isOpen={showGuidance}
        onClose={() => setShowGuidance(false)}
        guidanceText={guidanceText}
        setGuidanceText={setGuidanceText}
        guidanceFileText={guidanceFileText}
        guidanceUsed={guidanceUsed}
        guidancePath={guidancePath}
        guidanceBusy={guidanceBusy}
        regenerating={regenerating}
        onSave={saveGuidance}
        onRegenerate={regenerateWithGuidance}
      />

      <ModelSelectionModal
        isOpen={isModelSelectionModalOpen}
        onClose={() => setIsModelSelectionModalOpen(false)}
        showFileFilters={true}
        excludedDirs={modelExcludedDirs}
        setExcludedDirs={setModelExcludedDirs}
        excludedFiles={modelExcludedFiles}
        setExcludedFiles={setModelExcludedFiles}
        includedDirs={modelIncludedDirs}
        setIncludedDirs={setModelIncludedDirs}
        includedFiles={modelIncludedFiles}
        setIncludedFiles={setModelIncludedFiles}
        onApply={confirmRefresh}
        showTokenInput={effectiveRepoInfo.type !== 'local' && !currentToken} // Show token input if not local and no current token
        repositoryType={effectiveRepoInfo.type as 'github' | 'gitlab' | 'bitbucket'}
        authRequired={authRequired}
        authCode={authCode}
        setAuthCode={setAuthCode}
        isAuthLoading={isAuthLoading}
      />

      {/* 409 idempotency-conflict modal — opened when POST
          /api/wiki/generate returns 409 because an active job for
          this (repo_key, params) already exists. */}
      <IdempotencyConflictModal
        conflict={idempotencyConflict}
        onClose={() => setIdempotencyConflict(null)}
        onCancelAndRetry={async () => {
          // After the existing job is cancelled (handled inside the
          // modal), retry the original generation.
          setIdempotencyConflict(null);
          await startBackendGeneration();
        }}
      />

      {/* FULL_REGEN destructive-rebuild modal. */}
      <FullRegenModal
        open={showFullRegenModal}
        onClose={() => setShowFullRegenModal(false)}
        repoKey={`${effectiveRepoInfo.type}__${effectiveRepoInfo.owner}__${effectiveRepoInfo.repo}__${language}`}
        onTriggered={() => {
          setShowFullRegenModal(false);
          // Reset the in-flight view state so the user sees the
          // rebuild start fresh rather than "stuck" on the old wiki.
          setCurrentPageId(undefined);
          setWikiStructure(undefined);
          setGeneratedPages({});
          setIsLoading(true);
          setLoadingMessage('Force rebuild started — old pages deleted; new generation running…');
        }}
      />

    </div>
  );
}
