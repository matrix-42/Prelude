/**
 * Shared repository-input parser (Step M). Extracted from the home page's
 * component-local parseRepositoryInput and fixed: the old URL regex required
 * three slash-separated segments, so the plain `owner/repo` shorthand the UI
 * promises fell into the unsupported branch (codex Step-M review, BLOCKING-3).
 *
 * Accepted forms:
 *  - `owner/repo` shorthand            -> github
 *  - hosted URLs (github/gitlab/bitbucket, with/without scheme or .git)
 *  - self-hosted git URLs              -> type 'web' (full URL kept by caller)
 *  - Unix absolute paths (/x/y)        -> local
 *  - Windows absolute paths (C:\x\y)   -> local
 */
import { extractUrlDomain } from '@/utils/urlDecoder';

export interface ParsedRepoInput {
  owner: string;
  repo: string;
  type: string; // github | gitlab | bitbucket | web | local
  fullPath?: string;
  localPath?: string;
  /**
   * A CLONEABLE https URL for remote repos (absent for local paths). The raw
   * input is not always usable: `owner/repo` shorthand and scheme-less hosts
   * ("github.com/o/r") fail the backend's ls-remote (live-caught 2026-07-13).
   */
  repoUrl?: string;
}

const WINDOWS_PATH = /^[a-zA-Z]:\\(?:[^\\/:*?"<>|\r\n]+\\)*[^\\/:*?"<>|\r\n]*$/;
// owner/repo shorthand: exactly two segments, no scheme, no dots-as-host in the
// first segment (a dotted first segment like "gitlab.com/x" is a URL, not a
// shorthand — URLs are matched by HOSTED below).
const SHORTHAND = /^([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?\/?$/;
// hosted/self-hosted URL: host + >=2 path segments (scheme optional).
const HOSTED = /^(?:https?:\/\/)?([^\/]+)\/(.+?)\/([^\/]+?)(?:\.git)?\/?$/;

export function parseRepoInput(raw: string): ParsedRepoInput | null {
  const input = raw.trim();
  if (!input) return null;

  if (WINDOWS_PATH.test(input)) {
    const repo = input.split('\\').filter(Boolean).pop() || 'local-repo';
    return { owner: 'local', repo: clean(repo), type: 'local', localPath: input };
  }
  if (input.startsWith('/')) {
    const repo = input.split('/').filter(Boolean).pop() || 'local-repo';
    return { owner: 'local', repo: clean(repo), type: 'local', localPath: input };
  }

  const short = !input.includes('://') && SHORTHAND.exec(input);
  if (short && !short[1].includes('.')) {
    const owner = short[1];
    const repo = clean(short[2]);
    return { owner, repo, type: 'github', repoUrl: `https://github.com/${owner}/${repo}.git` };
  }

  if (HOSTED.test(input)) {
    const domain = extractUrlDomain(input);
    let type = 'web';
    if (domain?.includes('github.com')) type = 'github';
    else if (domain?.includes('gitlab.com') || domain?.includes('gitlab.')) type = 'gitlab';
    else if (domain?.includes('bitbucket.org') || domain?.includes('bitbucket.')) type = 'bitbucket';
    // M-007: normalize to a CANONICAL, CLONEABLE repository-root remote.
    // Browser URLs carry query/hash and subpages (/tree/main, /blob/x,
    // /-/merge_requests) whose last-two-segments misidentify the repo.
    let u: URL | null = null;
    try { u = new URL(input.includes('://') ? input : `https://${input}`); } catch { u = null; }
    if (!u) return null;
    const segs = u.pathname.replace(/\/+$/, '').split('/').filter(Boolean);
    // Cut at the first known subpage marker (provider UI path, not repo id).
    const MARKERS = new Set(['tree', 'blob', 'commits', 'commit', 'releases',
      'issues', 'pull', 'pulls', 'merge_requests', 'wiki', 'raw', 'branches',
      'tags', 'src', '-']);
    // M-010: a marker can only FOLLOW an identity — the first two segments
    // are always owner/repo, so a repo literally named "tree" or an owner
    // named "wiki" is never mis-cut.
    let cut = segs.findIndex((p, i) => i >= 2 && MARKERS.has(p));
    if (cut === -1) cut = segs.length;
    const idSegs = segs.slice(0, cut);
    if (idSegs.length < 2) return null;
    const repo = clean((idSegs[idSegs.length - 1] || '').trim());
    const owner = (idSegs[idSegs.length - 2] || '').trim();
    if (!owner || !repo) return null;
    const fullPath = idSegs.join('/').replace(/\.git$/, '');
    // Rebuild the remote from parsed parts: no query, no hash, no subpage.
    const repoUrl = `${u.protocol}//${u.host}/${idSegs.join('/').replace(/\.git$/, '')}.git`
      .replace(/\.git\.git$/, '.git');
    return { owner, repo, type, fullPath, repoUrl };
  }
  return null;
}

function clean(repo: string): string {
  return repo.endsWith('.git') ? repo.slice(0, -4) : repo;
}
