'use client';

import React, { useCallback, useState, useEffect, useRef, useMemo } from 'react';
import { useParams, useRouter, useSearchParams } from 'next/navigation';
import Link from 'next/link';
import { FaArrowLeft, FaSync, FaDownload } from 'react-icons/fa';
import ThemeToggle from '@/components/theme-toggle';
import Markdown from '@/components/Markdown';
import { useLanguage } from '@/contexts/LanguageContext';
import { RepoInfo } from '@/types/repoinfo';
import getRepoUrl from '@/utils/getRepoUrl';
import { backendWsUrl } from '@/utils/backendUrl';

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
) => {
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
};

export default function WorkshopPage() {
  // Get route parameters and search params
  const params = useParams();
  const searchParams = useSearchParams();
  const router = useRouter();

  // Extract owner and repo from route params
  const owner = params.owner as string;
  const repo = params.repo as string;

  // Phase 2: tokens are no longer carried in the browser at rest. This
  // auxiliary page does not currently resolve the server-side encrypted
  // token; for private repos workshop calls will succeed only when the
  // upstream API resolves the token from /api/secrets/token by
  // repo_key. Acceptable for public repos; private-repo workshop is a
  // known limitation to wire up later.
  const token = '';
  // Defensive scrub: drop any stale ?token= from the address bar.
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const url = new URL(window.location.href);
    if (url.searchParams.has('token')) {
      url.searchParams.delete('token');
      window.history.replaceState({}, '', url.toString());
    }
  }, []);
  // Token-free query string for back-link construction (never propagate
  // a token through a navigation URL).
  const backLinkSearch = (() => {
    if (typeof window === 'undefined') return '';
    const u = new URL(window.location.href);
    u.searchParams.delete('token');
    return u.search;
  })();
  const repoType = searchParams.get('type') || 'github';
  const localPath = searchParams.get('local_path') ? decodeURIComponent(searchParams.get('local_path') || '') : undefined;
  const repoUrl = searchParams.get('repo_url') ? decodeURIComponent(searchParams.get('repo_url') || '') : undefined;
  const providerParam = searchParams.get('provider') || '';
  const modelParam = searchParams.get('model') || '';
  const isCustomModelParam = searchParams.get('is_custom_model') === 'true';
  const customModelParam = searchParams.get('custom_model') || '';
  const language = searchParams.get('language') || 'en';
  // Subfolder scope (subfolder-scoped wikis), read from the URL and
  // .trim()'d so a whitespace-only `?subfolder=` is treated as whole-repo.
  // Empty ⇒ whole repo ⇒ no `subfolder` added to any call below
  // (byte-identical to the pre-feature flow). The back-link is built from
  // window.location, so `?subfolder=` is preserved there automatically.
  const subfolder = (searchParams.get('subfolder') || '').trim();

  // Import language context for translations
  const { messages } = useLanguage();

  // Initialize repo info with useMemo to prevent unnecessary re-renders
  const repoInfo = useMemo<RepoInfo>(() => ({
    owner,
    repo,
    type: repoType,
    token: token || null,
    localPath: localPath || null,
    repoUrl: repoUrl || null
  }), [owner, repo, repoType, token, localPath, repoUrl]);

  // State variables
  const [isLoading, setIsLoading] = useState(false);
  // Mirror isLoading into a ref so async flows can read the LATEST value
  // (not a stale closure) — a stale `isLoading===true` from a previous scope
  // must not block the new scope's generation.
  const isLoadingRef = useRef(isLoading);
  isLoadingRef.current = isLoading;
  // Uniform stale-apply guard: `scopeEpochRef` increments whenever the
  // (branch, subfolder) scope changes; every async flow (branch-canonical,
  // cache fetch, generation) captures the epoch at start and drops its result
  // if the epoch moved. The bump effect also clears the one-shot start ref so
  // nothing stays pinned across a scope change.
  const scopeEpochRef = useRef(0);
  // The (branch, subfolder) scope generation has been STARTED for. Claimed
  // synchronously to block re-entry; rolled back on empty/failed/superseded
  // so a later run can retry; cleared on any scope change by the bump effect.
  const startedForScopeRef = useRef<string | null>(null);
  const [loadingMessage, setLoadingMessage] = useState<string | undefined>(
    messages.loading?.initializing || 'Initializing workshop generation...'
  );
  const [error, setError] = useState<string | null>(null);
  const [workshopContent, setWorkshopContent] = useState<string>('');
  const [isExporting, setIsExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);
  // Define a type for the wiki content
  interface WikiPage {
    id: string;
    title: string;
    content: string;
    importance: string;
    filePaths: string[];
    relatedPages: string[];
  }

  interface WikiSection {
    id: string;
    title: string;
    pages: string[];
    subsections: string[];
  }

  interface WikiStructure {
    description: string;
    pages: WikiPage[];
    sections: WikiSection[];
    rootSections: string[];
  }

  interface WikiCacheData {
    wiki_structure: WikiStructure;
    generated_pages: Record<string, WikiPage>;
  }

  const [cachedWikiContent, setCachedWikiContent] = useState<WikiCacheData | null>(null);

  // Phase 4 E (codex round 4): /api/wiki_cache requires `branch`. If
  // the URL lacks `?branch=` (stale bookmark), canonicalize the
  // default server-side and REWRITE the URL so the page's one-shot
  // load effect sees the branch synchronously on the next render.
  const branchParam = searchParams.get('branch') || '';
  // Bump the scope epoch + clear the one-shot start ref whenever the
  // (branch, subfolder) scope changes, so every in-flight async drops its
  // stale result and the new scope re-generates from scratch. CRITICAL:
  // also reset the loading state so a stale `isLoadingRef===true` left by the
  // previous scope's generation can't make the new scope's generation return
  // early (which would also leave its startedForScopeRef claim pinned →
  // permanent stuck state where the new scope never generates).
  useEffect(() => {
    scopeEpochRef.current += 1;
    startedForScopeRef.current = null;
    isLoadingRef.current = false;
    setIsLoading(false);
  }, [branchParam, subfolder]);
  useEffect(() => {
    if (typeof window === 'undefined') return;
    if (branchParam) return;
    let cancelled = false;
    (async () => {
      try {
        const r = await fetch('/api/branch/canonical', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            repo_type: repoInfo.type,
            owner: repoInfo.owner,
            repo: repoInfo.repo,
            language,
            branch: null,
            // Resolve the canonical branch for THIS scope. Empty ⇒ omitted.
            ...(subfolder ? { subfolder } : {}),
            repo_url: repoInfo.type === 'local' ? null : repoUrl ?? null,
            local_path: repoInfo.type === 'local' ? (repoInfo.localPath ?? null) : null,
            token: null,
          }),
        });
        if (cancelled) return;
        if (r.ok) {
          const j = await r.json();
          // Re-check after the json() await — a scope change in that window
          // would otherwise let a stale canonicalize write the OLD scope's
          // branch into the URL after the user already switched.
          if (cancelled) return;
          if (j?.branch) {
            // `sp` cloned from searchParams → `?subfolder=` preserved.
            const sp = new URLSearchParams(searchParams?.toString() ?? '');
            sp.set('branch', j.branch);
            router.replace(`${window.location.pathname}?${sp.toString()}`);
            return;
          }
          setError(
            'Server returned no canonical branch. Append `?branch=<name>` ' +
            'to the URL or re-onboard the repo.',
          );
          setIsLoading(false);
        } else {
          const body = await r.json().catch(() => ({}));
          setError(
            body?.detail ||
            `Could not resolve a default branch (status ${r.status}).`,
          );
          setIsLoading(false);
        }
      } catch {
        if (cancelled) return;
        setError(
          'Could not resolve a default branch. Append `?branch=<name>` ' +
          'to the URL or re-onboard the repo.',
        );
        setIsLoading(false);
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [branchParam, repoInfo, language, repoUrl, subfolder]);

  // Function to fetch cached wiki content. Gated on a resolved branch. Returns
  // the fresh data to the caller and ALSO mirrors it into state — but the
  // state write is dropped if the (branch, subfolder) scope changed while the
  // fetch was in flight, so an old-scope response never overwrites the new
  // scope's cache state. The return value is always the fetched result so the
  // scope-load effect can hand it directly to generation.
  const fetchCachedWikiContent = useCallback(async () => {
    if (!branchParam) return null;
    const myEpoch = scopeEpochRef.current;
    try {
      const params = new URLSearchParams({
        owner: repoInfo.owner,
        repo: repoInfo.repo,
        repo_type: repoInfo.type,
        language: language,
        branch: branchParam,
      });
      // Subfolder scope: empty ⇒ no param (whole-repo lookup, unchanged).
      if (subfolder) params.set('subfolder', subfolder);
      const response = await fetch(`/api/wiki_cache?${params.toString()}`);

      if (response.ok) {
        const cachedData = await response.json();
        if (cachedData && cachedData.wiki_structure && cachedData.generated_pages &&
            Object.keys(cachedData.generated_pages).length > 0) {
          console.log('Successfully fetched cached wiki data for workshop generation');
          if (scopeEpochRef.current === myEpoch) setCachedWikiContent(cachedData);
          return cachedData;
        } else {
          console.log('No valid wiki data in server cache or cache is empty.');
          return null;
        }
      } else {
        console.error('Error fetching wiki cache from server:', response.status);
        return null;
      }
    } catch (error) {
      console.error('Error loading from server cache:', error);
      return null;
    }
  }, [repoInfo.owner, repoInfo.repo, repoInfo.type, language, branchParam, subfolder]);

  // Generate workshop content. `wikiDataOverride` lets the scope-load effect
  // pass FRESHLY-fetched cache data so generation never reads a stale
  // `cachedWikiContent` closure from a previous (branch, subfolder) scope.
  // `epochAtStart` (when called by the scope-load effect) lets streaming /
  // final-commit drop results once the user switches scope. Reads
  // `isLoadingRef.current` (not the closure) so a stale isLoading from a
  // previous scope can't block the new scope's run.
  const generateWorkshopContent = useCallback(async (
    wikiDataOverride?: WikiCacheData | null,
    epochAtStart?: number,
  ) => {
    if (isLoadingRef.current) return;
    // True only while the scope that started this run is still current.
    const scopeOk = () => epochAtStart === undefined || scopeEpochRef.current === epochAtStart;

    setIsLoading(true);
    setError(null);
    // Clear previous content
    setWorkshopContent('');
    setLoadingMessage(messages.loading?.generatingWorkshop || 'Generating workshop content...');

    try {
      // Get repository URL
      const repoUrl = getRepoUrl(repoInfo);

      // Use freshly-fetched data when provided (scope-load effect); otherwise
      // fall back to cached state, fetching if absent.
      let wikiData = wikiDataOverride ?? cachedWikiContent;
      if (!wikiData) {
        wikiData = await fetchCachedWikiContent();
      }

      // We'll just pass the entire wiki data to the LLM without complex processing
      let wikiContent = '';

      if (wikiData && wikiData.wiki_structure && wikiData.generated_pages) {
        // Add the wiki structure description
        wikiContent += `## Project Overview\n${wikiData.wiki_structure.description || ''}\n\n`;

        // Add all wiki pages content
        const pages = wikiData.wiki_structure.pages || [];
        const generatedPages = wikiData.generated_pages || {};

        // Limit the total content to avoid token limits
        let totalContentLength = 0;
        const maxContentLength = 30000; // Approximate limit to avoid token issues

        // First add high importance pages
        const highImportancePages = pages.filter(page => page.importance === 'high');
        for (const page of highImportancePages) {
          if (generatedPages[page.id] && generatedPages[page.id].content) {
            const content = `## ${page.title}\n${generatedPages[page.id].content}\n\n`;
            wikiContent += content;
            totalContentLength += content.length;

            if (totalContentLength > maxContentLength) break;
          }
        }

        // Then add other pages if we still have space
        if (totalContentLength < maxContentLength) {
          for (const page of pages) {
            // Skip high importance pages we've already added
            if (page.importance === 'high') continue;

            if (generatedPages[page.id] && generatedPages[page.id].content) {
              const content = `## ${page.title}\n${generatedPages[page.id].content}\n\n`;

              // Check if adding this content would exceed our limit
              if (totalContentLength + content.length > maxContentLength) {
                // If it would exceed, just add a summary
                const summaryMatch = generatedPages[page.id].content.match(/# .*?\n\n(.*?)(\n\n|$)/);
                const summary = summaryMatch ? summaryMatch[1].trim() : 'No summary available';
                const summaryContent = `## ${page.title}\n${summary}\n\n`;

                wikiContent += summaryContent;
                totalContentLength += summaryContent.length;
              } else {
                // Otherwise add the full content
                wikiContent += content;
                totalContentLength += content.length;
              }

              if (totalContentLength > maxContentLength) break;
            }
          }
        }
      }

      // Prepare request body with enhanced context from wiki
      const requestBody: Record<string, unknown> = {
        repo_url: repoUrl,
        type: repoInfo.type,
        messages: [{
          role: 'user',
          content: `Create a comprehensive workshop for learning how to use and contribute to the ${owner}/${repo} repository.

I'll provide you with information from the project's wiki to help you create a more accurate and relevant workshop.

${wikiContent}

This workshop should be designed as a hands-on tutorial that guides users through understanding, using, and potentially contributing to this project. The workshop should be highly readable and optimized for quick onboarding of new users.

The workshop should include:

1. A series of progressive exercises that build on each other (at least 3-4 exercises)
2. Clear instructions for each exercise with step-by-step guidance
3. Code examples and snippets where appropriate
4. "Challenge" sections that encourage deeper exploration
5. Solutions for each exercise and challenge (in collapsible sections using <details> tags)
6. Explanations that connect the exercises to the actual codebase

Format the workshop in Markdown with the following structure:

# ${repo} Workshop

## Introduction
- Brief overview of the project
- What users will learn in this workshop
- Prerequisites and setup instructions

## Exercise 1: [First Core Concept]
- Explanation of the concept
- Step-by-step instructions with clear formatting
- Expected outcome
- Challenge (optional harder task)
- Solution (in a collapsible section using <details> tags)

## Exercise 2: [Second Core Concept]
...

## Exercise 3: [Third Core Concept]
...

## Final Project
- A culminating exercise that brings together multiple concepts
- Clear success criteria
- Solution

## Next Steps
- Suggestions for further learning
- How to contribute to the project
- Additional resources

IMPORTANT FORMATTING GUIDELINES:
1. Use clear headings and subheadings with proper hierarchy
2. Use bullet points and numbered lists for clarity
3. Highlight important information in **bold** or with blockquotes
4. Use code blocks with proper syntax highlighting
5. Include Mermaid diagrams where they would help illustrate concepts or workflows
6. Put solutions in collapsible <details> sections
7. Use tables for comparing options or summarizing information
8. Break long sections into smaller, digestible chunks
9. Use consistent formatting throughout

IMPORTANT CONTENT GUIDELINES:
1. Make sure each exercise focuses on a REAL aspect of the ${repo} repository
2. Use REAL code examples from the repository, not generic examples
3. Create exercises that are practical and relevant to the actual codebase
4. Include at least 3-4 exercises covering different aspects of the repository
5. The final project should be challenging but achievable
6. Ensure the workshop is specific to this repository, not generic
7. Focus on the most important/core features of the repository
8. Include diagrams to visualize complex concepts
9. Make sure the workshop is engaging and interactive

Make the workshop content in ${language === 'en' ? 'English' :
  language === 'ja' ? 'Japanese (日本語)' :
  language === 'zh' ? 'Mandarin Chinese (中文)' :
  language === 'zh-tw' ? 'Traditional Chinese (繁體中文)' :
  language === 'es' ? 'Spanish (Español)' :
  language === 'kr' ? 'Korean (한국어)' :
  language === 'vi' ? 'Vietnamese (Tiếng Việt)' : 
  language === "pt-br" ? "Brazilian Portuguese (Português Brasileiro)" :
  language === "fr" ? "Français (French)" :
  language === "ru" ? "Русский (Russian)" :
  'English'} language.`
        }]
      };

      // Add tokens if available
      addTokensToRequestBody(requestBody, token, repoInfo.type, providerParam, modelParam, isCustomModelParam, customModelParam, language);

      // Use WebSocket for communication
      let content = '';

      try {
        const wsUrl = backendWsUrl('/ws/chat');

        // Create a new WebSocket connection
        const ws = new WebSocket(wsUrl);

        // Create a promise that resolves when the WebSocket connection is complete
        await new Promise<void>((resolve, reject) => {
          // Set up event handlers
          ws.onopen = () => {
            console.log('WebSocket connection established for workshop generation');
            // Send the request as JSON
            ws.send(JSON.stringify(requestBody));
            resolve();
          };

          ws.onerror = (error) => {
            console.error('WebSocket error:', error);
            reject(new Error('WebSocket connection failed'));
          };

          // If the connection doesn't open within 5 seconds, fall back to HTTP
          const timeout = setTimeout(() => {
            reject(new Error('WebSocket connection timeout'));
          }, 5000);

          // Clear the timeout if the connection opens successfully
          ws.onopen = () => {
            clearTimeout(timeout);
            console.log('WebSocket connection established for workshop generation');
            // Send the request as JSON
            ws.send(JSON.stringify(requestBody));
            resolve();
          };
        });

        // Create a promise that resolves when the WebSocket response is complete
        await new Promise<void>((resolve, reject) => {
          // Use a local variable to accumulate content
          let accumulatedContent = '';

          // Handle incoming messages
          ws.onmessage = (event) => {
            const chunk = event.data;
            content += chunk;
            accumulatedContent += chunk;

            // Update the state with the accumulated content — but only while
            // this run's scope is still current (drop stale-scope streaming).
            if (scopeOk()) setWorkshopContent(accumulatedContent);
          };

          // Handle WebSocket close
          ws.onclose = () => {
            console.log('WebSocket connection closed for workshop generation');
            resolve();
          };

          // Handle WebSocket errors
          ws.onerror = (error) => {
            console.error('WebSocket error during message reception:', error);
            reject(new Error('WebSocket error during message reception'));
          };
        });
      } catch (wsError) {
        console.error('WebSocket error, falling back to HTTP:', wsError);

        // Fall back to HTTP if WebSocket fails
        const response = await fetch(`/api/chat/stream`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify(requestBody)
        });

        if (!response.ok) {
          const errorText = await response.text().catch(() => 'No error details available');
          throw new Error(`Error generating workshop content: ${response.status} - ${errorText}`);
        }

        // Process the response
        content = '';
        const reader = response.body?.getReader();
        const decoder = new TextDecoder();

        if (!reader) {
          throw new Error('Failed to get response reader');
        }

        try {
          // Use a local variable to accumulate content
          let accumulatedContent = '';

          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            const chunk = decoder.decode(value, { stream: true });
            content += chunk;
            accumulatedContent += chunk;

            // Update the state with the accumulated content — only while this
            // run's scope is still current (drop stale-scope streaming).
            if (scopeOk()) setWorkshopContent(accumulatedContent);
          }
          // Ensure final decoding
          const finalChunk = decoder.decode();
          content += finalChunk;
          accumulatedContent += finalChunk;
          if (scopeOk()) setWorkshopContent(accumulatedContent);
        } catch (readError) {
          console.error('Error reading stream:', readError);
          throw new Error('Error processing response stream');
        }
      }

      // Clean up markdown delimiters
      content = content.replace(/^```markdown\s*/i, '').replace(/```\s*$/i, '');

      // Add a table of contents if it doesn't already have one
      if (!content.includes('## Table of Contents') && !content.includes('## Contents')) {
        const headings = content.match(/^## (.*)$/gm) || [];
        if (headings.length > 0) {
          let toc = '## Table of Contents\n\n';
          headings.forEach(heading => {
            const headingText = heading.replace('## ', '');
            // Create a link-friendly version of the heading
            const headingLink = headingText
              .toLowerCase()
              .replace(/[^\w\s-]/g, '')
              .replace(/\s+/g, '-');
            toc += `- [${headingText}](#${headingLink})\n`;
          });
          toc += '\n';

          // Find the position after the introduction heading
          const introPos = content.indexOf('# ') + 1;
          const nextHeadingPos = content.indexOf('## ', introPos);

          if (nextHeadingPos > introPos) {
            // Insert the TOC after the introduction
            content = content.slice(0, nextHeadingPos) + toc + content.slice(nextHeadingPos);
          }
        }
      }

      // Add progress indicators to exercises
      const exerciseHeadings = content.match(/^## Exercise \d+:/gm) || [];
      if (exerciseHeadings.length > 0) {
        const totalExercises = exerciseHeadings.length;

        // Replace each exercise heading with a heading that includes a progress indicator
        for (let i = 0; i < totalExercises; i++) {
          const exerciseHeading = exerciseHeadings[i];

          // Estimate time to complete based on exercise number (earlier exercises are usually simpler)
          let estimatedTime = 10; // default 10 minutes
          if (i === 0) estimatedTime = 5; // first exercise is usually simpler
          else if (i === totalExercises - 1) estimatedTime = 15; // last exercise is usually more complex
          else if (i > Math.floor(totalExercises / 2)) estimatedTime = 12; // later exercises are more complex

          const progressIndicator = `<div style="text-align: right; font-size: 0.85em; color: #666;">
Exercise ${i + 1} of ${totalExercises} | Estimated time: ${estimatedTime} minutes
</div>\n\n`;

          // Find the position of the exercise heading
          const headingPos = content.indexOf(exerciseHeading);
          if (headingPos !== -1) {
            // Find the end of the line
            const lineEndPos = content.indexOf('\n', headingPos);
            if (lineEndPos !== -1) {
              // Insert the progress indicator after the heading
              content = content.slice(0, lineEndPos + 1) + progressIndicator + content.slice(lineEndPos + 1);
            }
          }
        }
      }

      // Add a note about the final project
      const finalProjectHeading = content.match(/^## Final Project/m);
      if (finalProjectHeading) {
        const headingPos = content.indexOf(finalProjectHeading[0]);
        if (headingPos !== -1) {
          const lineEndPos = content.indexOf('\n', headingPos);
          if (lineEndPos !== -1) {
            const finalProjectNote = `<div style="text-align: right; font-size: 0.85em; color: #666;">
Estimated time: 20-30 minutes | Combines concepts from all exercises
</div>\n\n`;
            content = content.slice(0, lineEndPos + 1) + finalProjectNote + content.slice(lineEndPos + 1);
          }
        }
      }

      if (scopeOk()) setWorkshopContent(content);

    } catch (err) {
      console.error('Error generating workshop content:', err);
      if (scopeOk()) setError(err instanceof Error ? err.message : 'An unknown error occurred');
    } finally {
      // ALWAYS release this run's internal loading claim — gating it behind
      // scopeOk() is exactly what would leave isLoadingRef stuck `true` after
      // a scope switch and block the new scope's generation. The user-visible
      // loading STATE is only reset when this run's scope is still current
      // (otherwise the new scope's run owns the visible spinner/message).
      isLoadingRef.current = false;
      if (scopeOk()) {
        setIsLoading(false);
        setLoadingMessage(undefined);
      }
    }
  }, [owner, repo, repoInfo, token, providerParam, modelParam, isCustomModelParam, customModelParam, language, messages.loading, cachedWikiContent, fetchCachedWikiContent]);

  // Export workshop content
  const exportWorkshop = useCallback(async () => {
    if (!workshopContent) {
      setExportError('No workshop content to export');
      return;
    }

    try {
      setIsExporting(true);
      setExportError(null);

      // Create a blob with the workshop content
      const blob = new Blob([workshopContent], { type: 'text/markdown' });
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${repo}_workshop.md`;
      document.body.appendChild(a);
      a.click();
      window.URL.revokeObjectURL(url);
      document.body.removeChild(a);

    } catch (err) {
      console.error('Error exporting workshop:', err);
      setExportError(err instanceof Error ? err.message : 'An unknown error occurred');
    } finally {
      setIsExporting(false);
    }
  }, [workshopContent, repo]);

  // Generate workshop content on page load, and again when the scope changes.
  // `startedForScopeRef` (declared up top) is claimed synchronously to block
  // re-entry; rolled back on empty/superseded so a later run can retry. Keyed
  // deps are ONLY the scope — the generate/fetch callbacks are intentionally
  // excluded (their identity churns on state changes and would re-fire/loop
  // this effect); the async passes the freshly-fetched data straight into
  // generation so no stale closure is read.
  useEffect(() => {
    const scopeKey = `${branchParam}\x00${subfolder}`;
    if (startedForScopeRef.current === scopeKey) return;  // already started for this scope
    startedForScopeRef.current = scopeKey;                // claim synchronously (no re-entry)
    const myEpoch = scopeEpochRef.current;
    let cancelled = false;

    (async () => {
      // Re-fetch the cache for the CURRENT scope (fetchCachedWikiContent
      // scopes its query by subfolder) and hand the fresh result directly to
      // generation, so old-scope content can never be reused.
      const fresh = await fetchCachedWikiContent();
      // Drop (and un-claim) if the scope changed mid-load so the new scope
      // can run and this stale run applies nothing.
      if (cancelled || scopeEpochRef.current !== myEpoch) {
        if (startedForScopeRef.current === scopeKey) startedForScopeRef.current = null;
        return;
      }
      // If the scoped fetch yielded nothing, roll back the claim so a later
      // re-run (e.g. once the wiki exists) can retry this scope.
      if (!fresh) { startedForScopeRef.current = null; return; }
      await generateWorkshopContent(fresh, myEpoch);
    })();

    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [branchParam, subfolder]);

  return (
    <div className="min-h-screen flex flex-col bg-[var(--background)]">
      {/* Header */}
      <header className="sticky top-0 z-10 bg-[var(--card-bg)] border-b border-[var(--border-color)] shadow-sm">
        <div className="container mx-auto px-4 py-3 flex items-center justify-between">
          <div className="flex items-center space-x-4">
            <Link
              href={`/${owner}/${repo}${backLinkSearch}`}
              className="flex items-center text-[var(--foreground)] hover:text-[var(--accent-primary)] transition-colors"
            >
              <FaArrowLeft className="mr-2" />
              <span>{messages.workshop?.backToWiki || 'Back to Context'}</span>
            </Link>
            <h1 className="text-xl font-bold text-[var(--accent-primary)]">
              {messages.workshop?.title || 'Workshop'}: {repo}
            </h1>
          </div>
          <div className="flex items-center space-x-3">
            <button
              onClick={() => generateWorkshopContent(undefined, scopeEpochRef.current)}
              disabled={isLoading}
              className={`p-2 rounded-md ${isLoading ? 'bg-[var(--button-disabled-bg)] text-[var(--button-disabled-text)]' : 'bg-[var(--accent-primary)]/10 text-[var(--accent-primary)] hover:bg-[var(--accent-primary)]/20'} transition-colors`}
              title={messages.workshop?.regenerate || 'Regenerate Workshop'}
            >
              <FaSync className={`${isLoading ? 'animate-spin' : ''}`} />
            </button>
            <button
              onClick={exportWorkshop}
              disabled={!workshopContent || isExporting}
              className={`p-2 rounded-md ${!workshopContent || isExporting ? 'bg-[var(--button-disabled-bg)] text-[var(--button-disabled-text)]' : 'bg-[var(--accent-primary)]/10 text-[var(--accent-primary)] hover:bg-[var(--accent-primary)]/20'} transition-colors`}
              title={messages.workshop?.export || 'Export Workshop'}
            >
              <FaDownload />
            </button>
            <ThemeToggle />
          </div>
        </div>
      </header>

      {/* Main content */}
      <main className="flex-1 container mx-auto px-4 py-6">
        {isLoading && !workshopContent ? (
          <div className="flex flex-col items-center justify-center p-8">
            <div className="w-12 h-12 border-4 border-[var(--accent-primary)]/30 border-t-[var(--accent-primary)] rounded-full animate-spin mb-4"></div>
            <p className="text-[var(--foreground)]">{loadingMessage}</p>
          </div>
        ) : error ? (
          <div className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-md p-4 mb-6">
            <h3 className="text-red-800 dark:text-red-400 font-medium mb-2">{messages.common?.error || 'Error'}</h3>
            <p className="text-red-700 dark:text-red-300">{error}</p>
          </div>
        ) : (
          <div className="bg-[var(--card-bg)] border border-[var(--border-color)] rounded-lg shadow-sm p-6">
            {exportError && (
              <div className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-md p-3 mb-4">
                <p className="text-red-700 dark:text-red-300 text-sm">{exportError}</p>
              </div>
            )}
            <Markdown content={workshopContent} />
          </div>
        )}
      </main>
    </div>
  );
}
