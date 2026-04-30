/**
 * Phase A E2E — QuotaBanner — SCHEDULER_UI_TEST_PLAN.md §4 (E-A21..E-A25).
 *
 * Banner subscribes to `GET /api/quota` (polled cadence per SCHEDULER_UI.md §7).
 * Shows when any provider is unavailable; hides when all healthy. Survives
 * navigation between pages (mounted at the layout level, not per-page).
 */
import { test, expect } from '@playwright/test';

const PHASE_A_PENDING =
    'awaiting Phase A impl — GET /api/quota + QuotaBanner component. ' +
    'See docs/SCHEDULER_UI_TEST_PLAN.md §4 + docs/QA_HANDOFF.md UI-Q1.';

test.describe('Phase A — QuotaBanner', () => {
    test.skip(true, PHASE_A_PENDING);

    test('E-A21: banner hidden when all providers healthy', async ({ page }) => {
        await page.goto('/jobs');
        await expect(page.getByTestId('quota-banner')).toHaveCount(0);
    });

    test('E-A22: banner appears within 30s of provider going unavailable', async ({ page }) => {
        await page.goto('/jobs');
        // Mark provider unavailable via test-backend hook.
        // Polling cadence is 2s default per §7; banner should appear well
        // before 30s.
        await expect(page.getByTestId('quota-banner')).toBeVisible({ timeout: 30_000 });
    });

    test('E-A23: banner countdown decreases over time', async ({ page }) => {
        // Set unavailable with reset_at = now + 10min.
        // Take two snapshots 5s apart of the banner's "reset_in_seconds" text.
        // Second snapshot must be smaller than the first.
        // Use page.clock.install() for determinism (Playwright ≥1.45).
    });

    test('E-A24: banner clears when provider becomes available', async ({ page }) => {
        // Provider unavailable → banner visible.
        // Test-backend marks provider available.
        // Within 30s banner is gone.
        await expect(page.getByTestId('quota-banner')).toHaveCount(0, { timeout: 30_000 });
    });

    test('E-A25: banner survives navigation between pages', async ({ page }) => {
        // Provider unavailable.
        // Navigate /jobs → /schedules → /alice/myrepo (repo page).
        // Banner remains visible at every step (mounted at layout level
        // per SCHEDULER_UI.md §6).
    });
});
