/**
 * Harness smoke test: confirms `startStack` can spawn the backend +
 * frontend, reach both, and stop cleanly. If this fails, no other E2E
 * spec will run — fix it first.
 */
import { test, expect } from '../fixtures/test';
import { type Stack } from '../fixtures/server';

test.describe('e2e harness smoke', () => {
    // Shared instant_complete worker stack (fast-instant project). Real-backend
    // spec, no route interception → base fixtures/test (no API guard).
    let stack: Stack;
    test.beforeAll(async ({ stack: s }) => {
        stack = s;
    });

    test('backend /health returns 200', async () => {
        const res = await fetch(`${stack.backendURL}/health`);
        expect(res.ok).toBeTruthy();
        const body = await res.json();
        expect(body.status).toBe('healthy');
    });

    test('frontend serves /jobs', async ({ page }) => {
        await page.goto(`${stack.frontendURL}/jobs`);
        // The page renders something — exact content covered by the
        // jobs_page spec. Here we just assert the dev server didn't 500.
        // /jobs is a compatibility REDIRECT to /activity?tab=jobs, so the
        // URL legitimately ends on either side of that redirect (the bare
        // /jobs assertion raced the redirect and flaked under load).
        await expect(page).toHaveURL(/\/jobs|\/activity\?tab=jobs/);
    });
});
