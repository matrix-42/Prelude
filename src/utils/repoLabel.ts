// Shared repo-key display helpers so every table/filter shows the repo the
// same way. A repo_key is {type}__{owner}__{repo}__b-<hex>__{lang} (5-part) or
// {type}__{owner}__{repo}__{lang} (legacy 4-part) — both render as owner/repo.

export function repoLabel(key: string | null | undefined): string {
  if (!key) return '—';
  const p = key.split('__');
  return p.length >= 3 ? `${p[1]}/${p[2]}` : key;
}

/** Distinct owner/repo labels present in a dataset → options for a repo
 *  dropdown (pick a real repo, no typing). */
export function distinctRepos<T extends { repo_key: string | null }>(items: T[]): string[] {
  const set = new Set<string>();
  for (const it of items) {
    const l = repoLabel(it.repo_key);
    if (l && l !== '—') set.add(l);
  }
  return Array.from(set).sort();
}
