/**
 * Decision table for the routed fixture's fail-closed API guard.
 *
 * Pins WHAT the guard decides. That a blocked decision is actually enforced
 * (the request aborted, the run failed) is pinned separately by
 * tests/e2e/specs/routed_guard_meta.spec.ts.
 */
import { describe, it, expect } from 'vitest';
import { shouldBlock, type Fallthrough } from '../e2e/fixtures/routeGuard';

const NONE: Fallthrough[] = [];
const CANONICAL: Fallthrough[] = [{ method: 'POST', path: '/api/branch/canonical' }];

describe('shouldBlock — safe methods always fall through', () => {
    it.each(['GET', 'HEAD', 'OPTIONS'])('%s reaches the shared backend', (method) => {
        expect(shouldBlock(method, '/api/anything', NONE)).toBe(false);
    });
});

describe('shouldBlock — unexempted mutations are blocked', () => {
    it.each(['POST', 'PUT', 'DELETE', 'PATCH'])('%s is blocked', (method) => {
        expect(shouldBlock(method, '/api/wiki/generate', NONE)).toBe(true);
    });
});

describe('shouldBlock — exemptions match exact method AND exact path', () => {
    it('lets the declared pair through', () => {
        expect(shouldBlock('POST', '/api/branch/canonical', CANONICAL)).toBe(false);
    });

    it('still blocks a different method on the exempted path', () => {
        expect(shouldBlock('DELETE', '/api/branch/canonical', CANONICAL)).toBe(true);
    });

    it('still blocks a longer path that starts with the exempted one', () => {
        expect(shouldBlock('POST', '/api/branch/canonical/cache', CANONICAL)).toBe(true);
    });

    it('still blocks a path the exempted one is a suffix of', () => {
        expect(shouldBlock('POST', '/api/v2/api/branch/canonical', CANONICAL)).toBe(true);
    });

    it('does not leak an exemption to an unrelated path', () => {
        expect(shouldBlock('POST', '/api/wiki/generate', CANONICAL)).toBe(true);
    });

    it('honours several exemptions independently', () => {
        const two: Fallthrough[] = [
            { method: 'POST', path: '/api/a' },
            { method: 'PUT', path: '/api/b' },
        ];
        expect(shouldBlock('POST', '/api/a', two)).toBe(false);
        expect(shouldBlock('PUT', '/api/b', two)).toBe(false);
        expect(shouldBlock('PUT', '/api/a', two)).toBe(true);
        expect(shouldBlock('POST', '/api/b', two)).toBe(true);
    });
});

describe('shouldBlock — fails closed on unfamiliar input', () => {
    it('blocks a method it does not recognise', () => {
        expect(shouldBlock('PROPFIND', '/api/anything', NONE)).toBe(true);
    });

    it('is case-sensitive on the method, so a lowercase verb stays blocked', () => {
        // Playwright reports methods uppercase; anything else is unexpected
        // input and must not be waved through as "safe".
        expect(shouldBlock('get', '/api/anything', NONE)).toBe(true);
    });
});
