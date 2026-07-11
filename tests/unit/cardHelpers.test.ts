import { describe, it, expect } from 'vitest';
import { platformOf, formatCadence } from '@/components/ProcessedProjects';

// These lock the home-card redesign logic (2026-07-10): the platform chip is
// derived from the REAL remote URL, not the historically-unreliable repo_type
// key, and the auto-update chip shows a human cadence.

describe('platformOf — provider from the real remote URL, not the key', () => {
  it('local repo_type → folder, regardless of any remote', () => {
    expect(platformOf('local', 'https://dops-git106.corp/x/y.git')).toEqual({ key: 'local', label: 'local' });
    expect(platformOf('local', null)).toEqual({ key: 'local', label: 'local' });
  });

  it('public github.com → GitHub', () => {
    expect(platformOf('github', 'https://github.com/o/r.git')).toEqual({ key: 'github', label: 'GitHub' });
    // A subdomain of github.com still counts as GitHub.
    expect(platformOf('web', 'https://www.github.com/o/r')).toEqual({ key: 'github', label: 'GitHub' });
  });

  it('bitbucket host → Bitbucket', () => {
    expect(platformOf('bitbucket', 'https://bitbucket.org/o/r.git')).toEqual({ key: 'bitbucket', label: 'Bitbucket' });
  });

  it('gitlab.com → GitLab', () => {
    expect(platformOf('gitlab', 'https://gitlab.com/o/r.git')).toEqual({ key: 'gitlab', label: 'GitLab' });
  });

  it('KEY POLE: a repo stored as github but really on a self-hosted host → GitLab', () => {
    // The exact regression the user hit: repo_type is historically 'github'
    // but the remote is an internal GitLab with no 'gitlab' in the host.
    expect(platformOf('github', 'https://dops-git106.fortinet-us.com/fortinac/FortiNAC.git'))
      .toEqual({ key: 'gitlab', label: 'GitLab' });
  });

  it('no usable URL → falls back to the stored type', () => {
    expect(platformOf('github', null)).toEqual({ key: 'github', label: 'GitHub' });
    expect(platformOf('gitlab', '')).toEqual({ key: 'gitlab', label: 'GitLab' });
    expect(platformOf('bitbucket', undefined)).toEqual({ key: 'bitbucket', label: 'Bitbucket' });
    // Unknown type with no URL → generic git glyph, label echoes the type.
    expect(platformOf('web', null)).toEqual({ key: 'git', label: 'web' });
  });

  it('malformed URL never throws → treated as no-host, falls back to type', () => {
    expect(platformOf('github', 'not a url')).toEqual({ key: 'github', label: 'GitHub' });
  });
});

describe('formatCadence — human cron', () => {
  it('daily', () => {
    expect(formatCadence('40 12 * * *')).toBe('daily 12:40');
    expect(formatCadence('0 2 * * *')).toBe('daily 02:00');
  });

  it('weekly (dow name)', () => {
    expect(formatCadence('30 9 * * 1')).toBe('Mon 09:30');
    expect(formatCadence('0 1 * * 0')).toBe('Sun 01:00');
  });

  it('non-simple cron falls back to the raw string', () => {
    expect(formatCadence('*/15 * * * *')).toBe('*/15 * * * *');
    expect(formatCadence('0 0 1 * *')).toBe('0 0 1 * *'); // monthly — not daily/weekly
  });

  it('empty / malformed → null or raw', () => {
    expect(formatCadence(undefined)).toBeNull();
    expect(formatCadence('')).toBeNull();
    expect(formatCadence('bad')).toBe('bad');
  });
});
