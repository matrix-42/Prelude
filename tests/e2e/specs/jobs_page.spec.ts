/**
 * Phase A E2E — `/jobs` page — SCHEDULER_UI_TEST_PLAN.md §4 (E-A1..E-A12).
 *
 * All tests `test.skip` pending:
 *  - Phase A frontend: `/jobs` page + JobsTable + filter chips
 *    (SCHEDULER_UI.md §4).
 *  - Phase A backend: GET /api/quota (open contract question UI-Q1).
 *  - Test infrastructure: backend-per-spec fixture + PRELUDE_TEST_HANDLER
 *    env hook (open contract question UI-TestHook).
 *
 * Open the QA_HANDOFF.md "Open contract questions" entry before un-skipping.
 *
 * The fixtures referenced (`backend`, `seedJob`) live in
 * `tests/e2e/fixtures/server.ts` (not yet authored — IMPL gate).
 */
import { test, expect } from '@playwright/test';

const PHASE_A_PENDING =
    'awaiting Phase A impl — see docs/SCHEDULER_UI_TEST_PLAN.md §4';

test.describe('Phase A — /jobs page', () => {
    test.skip(true, PHASE_A_PENDING);

    test('E-A1: empty state when no jobs', async ({ page }) => {
        await page.goto('/jobs');
        await expect(page.getByTestId('jobs-empty-state')).toBeVisible();
        await expect(page.getByTestId('jobs-empty-state'))
            .toContainText('No jobs yet');
        await expect(page.locator('[data-testid=job-row]')).toHaveCount(0);
    });

    test('E-A2: loading state renders skeleton rows of correct height', async ({ page }) => {
        // Slow down the API so we can observe the skeleton state.
        await page.route('**/api/jobs**', async (route) => {
            await new Promise((r) => setTimeout(r, 500));
            await route.continue();
        });
        const navigation = page.goto('/jobs');
        // Skeleton rows must share the className of real rows so the page
        // doesn't reflow when data lands. Assert *className*, not pixel height.
        await expect(page.locator('[data-testid=job-skeleton-row]').first())
            .toHaveClass(/job-row|h-row/);
        await navigation;
    });

    test('E-A3: populated table renders one row per job', async () => {
        // seedJob(...) ×3 via the test-backend seed endpoint, then navigate.
        // Assert page.locator('[data-testid=job-row]').count() === 3.
    });

    test('E-A4: status badge color matches enum', async () => {
        // Seed one job per status: RUNNING, COMPLETED, FAILED, RATE_LIMITED, CANCELLED.
        // Assert each row's status-badge has the expected className —
        // bg-blue-* / bg-green-* / bg-red-* / bg-amber-* / bg-gray-*.
        // No RGB / hex assertions (brittle).
    });

    test('E-A5: progress bar reflects pages_completed/pages_total', async () => {
        // Seed a job with progress { pages_total: 12, pages_completed: 4 }.
        // Assert the row's progress bar has aria-valuenow="33" (rounded
        // 4/12 = 0.333… → 33).
    });

    test('E-A6: polling refresh picks up new jobs without reload', async ({ page }) => {
        // page.goto('/jobs') — empty.
        // Backend seedJob(...) post-load.
        // Within 5s a row appears (polling cadence is 2s baseline per SCHEDULER_UI.md §7).
        await page.waitForTimeout(5000);
    });

    test('E-A7: polling backs off on network errors', async () => {
        // Inject 503 on /api/jobs three times.
        // Assert the third poll fires at >2s (backoff: 2 → 4 → 8).
        // Brittle without controllable time — `page.clock.install()` is
        // Playwright 1.45+. Punt to manual QA if clock control isn't reliable.
    });

    test('E-A8: error state appears after 3 consecutive failures', async ({ page }) => {
        // Inject 503 three times in a row.
        // Assert page.getByTestId('jobs-error-banner') is visible with copy
        // matching SCHEDULER_UI.md §11 "Error" state ("Couldn't load jobs.").
    });

    test('E-A9: filter chips: Status All/Active/Completed/Failed', async ({ page }) => {
        // Seed jobs across statuses.
        // Click Active chip; assert only PENDING/RUNNING/RATE_LIMITED rows visible.
    });

    test('E-A10: filter chips: Type', async () => {
        // Single-type today; assert chip exists and is selectable.
        // Multi-type un-skip when FAQ_UPDATE etc ship (Phase B+).
    });

    test('E-A11: filter: repo search box narrows by substring', async ({ page }) => {
        // Seed jobs for repos alice/repo_a, bob/repo_b.
        // Type "alice" into the search box; only alice's row visible.
    });

    test('E-A12: row click opens JobDetailDrawer', async ({ page }) => {
        // Seed one job, click row.
        // Assert page.getByTestId('job-detail-drawer') is visible (slide-in
        // from right per SCHEDULER_UI.md §6).
    });
});
