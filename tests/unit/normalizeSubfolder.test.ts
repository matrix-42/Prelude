/**
 * normalizeSubfolder — frontend mirror of api/job_model.py normalize_subfolder
 * (U14L-003). Identity rule: an alias spelling of the same folder must
 * normalize to the same canonical string everywhere a subfolder enters
 * frontend identity (contextKey, contextHref, URL params); values the
 * backend rejects (absolute, '..') pass through as-trimmed so the backend
 * 400 stays the authority.
 */
import { describe, expect, it } from 'vitest';

import { contextKey, normalizeSubfolder } from '@/lib/contexts';

describe('normalizeSubfolder', () => {
  it('canonicalizes alias spellings to the backend identity', () => {
    expect(normalizeSubfolder('./services//api/')).toBe('services/api');
    expect(normalizeSubfolder('services/api')).toBe('services/api');
    expect(normalizeSubfolder('services\\api\\')).toBe('services/api');
    expect(normalizeSubfolder('  services/api  ')).toBe('services/api');
    expect(normalizeSubfolder('././a/./b')).toBe('a/b');
  });

  it('whole-repo stays the canonical empty string', () => {
    expect(normalizeSubfolder('')).toBe('');
    expect(normalizeSubfolder('   ')).toBe('');
    expect(normalizeSubfolder(null)).toBe('');
    expect(normalizeSubfolder(undefined)).toBe('');
    expect(normalizeSubfolder('/')).toBe('');
    expect(normalizeSubfolder('.')).toBe('');
    expect(normalizeSubfolder('.//.')).toBe('');
  });

  it('leaves backend-rejected values as-trimmed (backend 400 is authoritative)', () => {
    expect(normalizeSubfolder('../evil')).toBe('../evil');
    expect(normalizeSubfolder('a/../b')).toBe('a/../b');
    expect(normalizeSubfolder('/abs/path')).toBe('/abs/path');
    expect(normalizeSubfolder('C:/drive')).toBe('C:/drive');
  });

  it('contextKey treats alias and canonical spellings as ONE identity', () => {
    const base = { owner: 'o', repo: 'r', repo_type: 'local', language: 'en', branch: 'main' };
    expect(contextKey({ ...base, subfolder: './services//api/' }))
      .toBe(contextKey({ ...base, subfolder: 'services/api' }));
    expect(contextKey({ ...base, subfolder: '' }))
      .toBe(contextKey({ ...base, subfolder: null }));
  });
});
