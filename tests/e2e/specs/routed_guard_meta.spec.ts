/**
 * Meta-test for the routed fixture's fail-closed API guard.
 *
 * Shared instant_complete stack (fast-instant project). The guard under test
 * is the one every other routed spec relies on, so a silent regression in it
 * would let unstubbed writes reach the shared backend unnoticed.
 *
 * Coverage split:
 *   - WHAT the guard decides (method/path/exemption table) is pinned by the
 *     fast Vitest tier, tests/unit/routeGuard.test.ts.
 *   - THAT the decision is enforced — safe traffic passes, a blocked call is
 *     really aborted and recorded, and an unacknowledged block fails the run —
 *     is pinned here.
 *
 * The probe path `/api/__guard_probe__` is deliberately one the backend does
 * not serve: it matches the guard's `**\/api\/**` pattern and is unambiguously
 * a mutation, yet a guard failure that let it through would only produce a
 * 404 rather than mutating the stack other specs share.
 */
import { test, expect } from '../fixtures/routed';
import { type Stack } from '../fixtures/server';

let stack: Stack;

test.beforeAll(async ({ stack: s }) => {
    stack = s;
});

/** Issue a browser-side request and report whether the network layer killed it. */
async function probe(
    page: import('@playwright/test').Page,
    method: string,
    path: string,
): Promise<string> {
    return page.evaluate(
        async ({ method, path }) => {
            try {
                const init: RequestInit = { method };
                if (method !== 'GET') {
                    init.headers = { 'content-type': 'application/json' };
                    init.body = '{}';
                }
                const res = await fetch(path, init);
                return `http:${res.status}`;
            } catch {
                return 'aborted';
            }
        },
        { method, path },
    );
}

test.describe('routed guard — safe traffic still reaches the backend', () => {
    test.use({ allowFallthrough: [{ method: 'POST', path: '/api/branch/canonical' }] });

    test('a GET falls through', async ({ page }) => {
        await page.goto(`${stack.frontendURL}/`);
        expect(await probe(page, 'GET', '/api/auth/status')).not.toBe('aborted');
    });

    test('a declared-safe POST falls through', async ({ page }) => {
        await page.goto(`${stack.frontendURL}/`);
        expect(await probe(page, 'POST', '/api/branch/canonical')).not.toBe('aborted');
    });
});

test.describe('routed guard — an unexempted mutation is blocked', () => {
    test('the request is aborted, and the exact method+path is recorded', async ({
        page,
        guardViolations,
    }) => {
        await page.goto(`${stack.frontendURL}/`);

        // Aborted, not merely recorded: a guard that fell through instead
        // would return an HTTP status here while teardown still failed, so
        // asserting the network outcome is what pins fail-closed behaviour.
        expect(await probe(page, 'POST', '/api/__guard_probe__')).toBe('aborted');
        expect(guardViolations).toEqual(['POST /api/__guard_probe__']);

        // Acknowledge the expected block so the fixture's teardown assertion
        // (the backstop for every OTHER spec) passes and this test can be a
        // plain must-pass test rather than an expected-failure.
        guardViolations.splice(0);
    });
});

test.describe('routed guard — an unacknowledged block fails the run', () => {
    // Pins the backstop itself: a spec that does NOT consume guardViolations
    // must fail at teardown. The body asserts nothing on purpose — were the
    // guard removed, the probe would succeed, teardown would stay green, and
    // Playwright would report "expected to fail, but passed".
    test.fail();

    test('POST to an unstubbed endpoint fails the test at teardown', async ({ page }) => {
        await page.goto(`${stack.frontendURL}/`);
        await probe(page, 'POST', '/api/__guard_probe__');
    });
});
