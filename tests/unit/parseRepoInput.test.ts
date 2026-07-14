import { describe, expect, it } from 'vitest';
import { parseRepoInput } from '@/lib/parseRepoInput';

describe('parseRepoInput', () => {
  it('accepts owner/repo shorthand as github (the form the UI promises)', () => {
    expect(parseRepoInput('fortinac/FortiNAC')).toEqual({
      owner: 'fortinac', repo: 'FortiNAC', type: 'github',
      // Shorthand must yield a CLONEABLE URL — the raw input is not a git
      // URL and fails backend ls-remote (live-caught 2026-07-13).
      repoUrl: 'https://github.com/fortinac/FortiNAC.git',
    });
    // GitHub owners cannot contain dots (a dotted first segment is a URL
    // host); repo names CAN contain dots.
    expect(parseRepoInput('a-b_c/my.repo.js')).toMatchObject({ owner: 'a-b_c', repo: 'my.repo.js', type: 'github' });
    expect(parseRepoInput('owner/repo.git')).toMatchObject({ repo: 'repo' });
    expect(parseRepoInput('owner/repo/')).toMatchObject({ owner: 'owner', repo: 'repo' });
  });

  it('parses hosted URLs with and without scheme/.git', () => {
    expect(parseRepoInput('https://github.com/o/r')).toMatchObject({ owner: 'o', repo: 'r', type: 'github', repoUrl: 'https://github.com/o/r.git' });
    // Scheme-less input must be normalized to a cloneable https URL.
    expect(parseRepoInput('github.com/o/r.git')).toMatchObject({ owner: 'o', repo: 'r', type: 'github', repoUrl: 'https://github.com/o/r.git' });
    expect(parseRepoInput('https://gitlab.com/group/proj')).toMatchObject({ type: 'gitlab' });
    expect(parseRepoInput('https://bitbucket.org/team/repo')).toMatchObject({ type: 'bitbucket' });
  });

  it('parses self-hosted gitlab and unknown hosts', () => {
    expect(parseRepoInput('https://gitlab.corp.example/team/proj')).toMatchObject({ type: 'gitlab' });
    expect(parseRepoInput('https://git.internal.example/team/proj')).toMatchObject({ type: 'web', owner: 'team', repo: 'proj' });
  });

  it('takes the LAST two segments of nested group paths', () => {
    expect(parseRepoInput('https://gitlab.com/g1/g2/proj')).toMatchObject({ owner: 'g2', repo: 'proj' });
  });

  it('parses unix absolute paths as local', () => {
    expect(parseRepoInput('/Users/ning/tmp/faqdemo')).toEqual({
      owner: 'local', repo: 'faqdemo', type: 'local', localPath: '/Users/ning/tmp/faqdemo',
    });
    expect(parseRepoInput('/srv/repos/x/')).toMatchObject({ repo: 'x' });
  });

  it('parses windows absolute paths as local', () => {
    expect(parseRepoInput('C:\\work\\repo')).toEqual({
      owner: 'local', repo: 'repo', type: 'local', localPath: 'C:\\work\\repo',
    });
  });

  it('a dotted first segment is a URL host, not an owner shorthand', () => {
    expect(parseRepoInput('gitlab.com/o/r')).toMatchObject({ type: 'gitlab', owner: 'o', repo: 'r' });
    // a bare host with ONE path segment is not a repo
    expect(parseRepoInput('github.com/onlyowner')).toBeNull();
  });

  it('normalizes browser URLs to the repository ROOT remote (M-007)', () => {
    // Subpages must not pollute identity or the remote.
    expect(parseRepoInput('https://github.com/o/r/tree/main')).toMatchObject({
      owner: 'o', repo: 'r', repoUrl: 'https://github.com/o/r.git',
    });
    expect(parseRepoInput('https://gitlab.com/g/p/-/merge_requests/5')).toMatchObject({
      owner: 'g', repo: 'p', repoUrl: 'https://gitlab.com/g/p.git',
    });
    // Query strings / fragments are stripped from the remote.
    expect(parseRepoInput('https://github.com/o/r?tab=readme#top')).toMatchObject({
      owner: 'o', repo: 'r', repoUrl: 'https://github.com/o/r.git',
    });
    // Nested gitlab groups keep the FULL group path in the remote.
    expect(parseRepoInput('https://gitlab.com/g1/g2/proj/-/tree/dev')).toMatchObject({
      owner: 'g2', repo: 'proj', repoUrl: 'https://gitlab.com/g1/g2/proj.git',
    });
  });

  it('M-010: repos literally NAMED like subpage markers still parse', () => {
    expect(parseRepoInput('https://github.com/foo/tree')).toMatchObject({
      owner: 'foo', repo: 'tree', repoUrl: 'https://github.com/foo/tree.git',
    });
    expect(parseRepoInput('https://gitlab.com/wiki/raw')).toMatchObject({
      owner: 'wiki', repo: 'raw',
    });
  });

  it('rejects garbage', () => {
    expect(parseRepoInput('')).toBeNull();
    expect(parseRepoInput('   ')).toBeNull();
    expect(parseRepoInput('justoneword')).toBeNull();
    expect(parseRepoInput('http://')).toBeNull();
  });

  it('trims surrounding whitespace', () => {
    expect(parseRepoInput('  owner/repo  ')).toMatchObject({ owner: 'owner', repo: 'repo' });
  });
});
