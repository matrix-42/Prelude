/**
 * Display-only git-provider resolution, shared by the sidebar context rows,
 * /contexts, and the home cards. Extracted from ProcessedProjects (U8,
 * 2026-07-13) — the stored repo_type is unreliable (historically 'github'
 * even for GitLab/self-hosted onboards), so the REMOTE URL host wins:
 *   - github.com            -> GitHub
 *   - *bitbucket*           -> Bitbucket
 *   - gitlab.com / anything else self-hosted -> GitLab (enterprise
 *     self-hosted git is overwhelmingly GitLab; internal hosts rarely
 *     carry 'gitlab' in the domain).
 * Never mutates identity/keys — display only.
 */
export function platformOf(repoType: string, remoteUrl?: string | null): { key: string; label: string } {
  if ((repoType || '').toLowerCase() === 'local') return { key: 'local', label: 'local' };
  let host = '';
  try { host = new URL(remoteUrl || '').host.toLowerCase(); } catch { host = ''; }
  if (host) {
    if (host === 'github.com' || host.endsWith('.github.com')) return { key: 'github', label: 'GitHub' };
    if (host.includes('bitbucket')) return { key: 'bitbucket', label: 'Bitbucket' };
    return { key: 'gitlab', label: 'GitLab' };
  }
  const t = (repoType || '').toLowerCase();
  if (t === 'github') return { key: 'github', label: 'GitHub' };
  if (t === 'gitlab') return { key: 'gitlab', label: 'GitLab' };
  if (t === 'bitbucket') return { key: 'bitbucket', label: 'Bitbucket' };
  return { key: 'git', label: repoType || 'git' };
}
