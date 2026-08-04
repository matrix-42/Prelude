/**
 * Fully-route-intercepted fast specs: the worker-stack fixture PLUS a
 * fail-closed API guard.
 *
 * These specs stub every backend call they assert on with `page.route`, and
 * share ONE `instant_complete` backend (the `fast-instant` project). A warm
 * backend is still required because Next SSR fetches run server-side and are
 * NOT interceptable by `page.route`; the browser-side calls are what the specs
 * stub.
 *
 * The guard registers a catch-all route matching every /api/ path in the `page` fixture
 * (BEFORE the test body), so it runs LAST in Playwright's reverse-registration
 * order — a spec's specific handlers, registered later, take precedence. Any
 * request no handler claimed reaches the catch-all:
 *   - GET/HEAD/OPTIONS fall through to the shared backend (harmless + idempotent;
 *     some specs deliberately let reads like /api/auth/status hit the backend).
 *   - a MUTATING call (POST/PUT/DELETE/PATCH) is ABORTED (truly fail-closed — the
 *     write never reaches the shared backend, so it can't pollute state for a
 *     later test in the same worker) AND recorded, so the test also fails at
 *     teardown pointing at the offending call.
 *
 * A spec that INTENTIONALLY exercises a real non-GET endpoint that does not
 * mutate persistent state (e.g. POST /api/branch/canonical — a pure branch
 * resolve) declares it via
 * `test.use({ allowFallthrough: [{ method: 'POST', path: '/api/branch/canonical' }] })`.
 * Exemptions match on EXACT method + EXACT pathname (not a substring), so a future
 * `POST /api/branch/canonical/cache` or `DELETE /api/branch/canonical` is still caught.
 *
 * Specs must use `route.fallback()` (not `route.continue()`) for request shapes
 * they don't explicitly handle, so those reach this guard instead of bypassing
 * it straight to the network.
 */
import { test as base, expect } from './test';
import type { Route } from '@playwright/test';
import { shouldBlock, type Fallthrough } from './routeGuard';

export const test = base.extend<{
    allowFallthrough: Fallthrough[];
    guardViolations: string[];
}>({
    // Exact {method, pathname} pairs whose non-GET fallthrough is a known-safe
    // resolve, not a state mutation. Override per spec with
    // test.use({ allowFallthrough: [{ method: 'POST', path: '/api/...' }] }).
    allowFallthrough: [[], { option: true }],

    // Blocked calls recorded during the test, as "<METHOD> <pathname>".
    // Exposed so the guard's own meta-test can assert WHAT was blocked; a spec
    // that reads it may drain it to acknowledge an expected block. Ordinary
    // specs never request this fixture, so the teardown assertion below stays
    // their fail-closed backstop.
    guardViolations: async ({}, run) => { await run([]); },

    // `run` is Playwright's fixture-use callback (passed positionally); it is
    // NOT React's use() — named `run` to dodge the react-hooks lint rule.
    page: async ({ page, allowFallthrough, guardViolations }, run) => {
        const unexpected: string[] = guardViolations;
        await page.route('**/api/**', async (route: Route) => {
            const req = route.request();
            const m = req.method();
            const path = new URL(req.url()).pathname;
            if (shouldBlock(m, path, allowFallthrough)) {
                // Fail CLOSED: block the write so it can't mutate the shared
                // backend, and record it so teardown fails naming the call.
                unexpected.push(`${m} ${path}`);
                await route.abort();
                return;
            }
            await route.fallback();
        });
        await run(page);
        expect(
            unexpected,
            'unexpected mutating API call(s) reached the shared backend — add an in-browser stub for these',
        ).toEqual([]);
    },
});

export { expect };
