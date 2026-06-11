import RepoInfo from "@/types/repoinfo";

export default function getRepoUrl(repoInfo: RepoInfo): string {
  if (repoInfo.type === 'local' && repoInfo.localPath) {
    return repoInfo.localPath;
  }
  if (repoInfo.repoUrl) return repoInfo.repoUrl;
  // No explicit repoUrl in state (typical when wiki is loaded from cache —
  // `read_full_wiki_multi` doesn't persist the original URL). For
  // well-known hosts we can reconstruct the canonical URL from
  // (type, owner, repo). For 'local' without a localPath, or other
  // types, return '' rather than a fake URL — passing
  // `http://example/owner/repo` to `git ls-remote` previously caused
  // a 15s timeout that hid the AutoUpdateCard and other branch-aware
  // UI behind a stuck canonical-branch resolve.
  if (repoInfo.owner && repoInfo.repo) {
    if (repoInfo.type === 'github') return `https://github.com/${repoInfo.owner}/${repoInfo.repo}`;
    if (repoInfo.type === 'gitlab') return `https://gitlab.com/${repoInfo.owner}/${repoInfo.repo}`;
    if (repoInfo.type === 'bitbucket') return `https://bitbucket.org/${repoInfo.owner}/${repoInfo.repo}`;
  }
  return '';
}