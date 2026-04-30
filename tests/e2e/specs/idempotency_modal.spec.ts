/**
 * Phase A E2E — IdempotencyConflictModal — SCHEDULER_UI_TEST_PLAN.md §4
 * (E-A26..E-A31).
 *
 * Modal appears when POST /api/wiki/generate returns 409 (different params
 * for an active job). Three actions: View existing job (drawer),
 * Cancel & start fresh (2-step), Dismiss.
 *
 * The "Cancel & start fresh" race is pinned in SCHEDULER_UI.md §11 — show
 * spinner while existing job cancels, auto-POST new generation on
 * CANCELLED, fall back to manual retry after 10s if cancel doesn't reach
 * CANCELLED.
 */
import { test, expect } from '@playwright/test';

const PHASE_A_PENDING =
    'awaiting Phase A impl — IdempotencyConflictModal component. ' +
    'See docs/SCHEDULER_UI_TEST_PLAN.md §4.';

test.describe('Phase A — IdempotencyConflictModal', () => {
    test.skip(true, PHASE_A_PENDING);

    test('E-A26: same-params resubmit returns existing job, no modal', async ({ page }) => {
        // POST /api/wiki/generate twice with identical params.
        // Both return 200 + same job_id (per existing
        // tests/api/test_idempotency_http_qa.py).
        // No modal renders — UI sees the same job_id and treats it as a no-op.
        await expect(page.getByTestId('idempotency-modal')).toHaveCount(0);
    });

    test('E-A27: different-params resubmit shows conflict modal', async ({ page }) => {
        // POST job with custom_guidance="A".
        // POST again with custom_guidance="B" → 409.
        // Modal renders with the existing job's guidance ("A") visible
        // for comparison.
        await expect(page.getByTestId('idempotency-modal')).toBeVisible();
        await expect(page.getByTestId('existing-job-guidance')).toContainText('A');
    });

    test('E-A28: View existing job navigates to drawer', async ({ page }) => {
        // 409 modal showing.
        // Click "View existing job" → drawer opens for the existing job_id.
        await expect(page.getByTestId('job-detail-drawer')).toBeVisible();
    });

    test('E-A29: Cancel & start fresh: 2-step flow', async ({ page }) => {
        // 409 modal showing.
        // Click "Cancel & start fresh".
        // Step 1: modal shows "Cancelling existing job..." spinner.
        // Step 2: existing job reaches CANCELLED → new job auto-created.
        // Final state: modal closed, new job visible in JobsTable.
    });

    test('E-A30: Cancel & start fresh: timeout fallback', async ({ page }) => {
        // Inject a handler that ignores cancel for 15s.
        // Click "Cancel & start fresh" → wait 10s.
        // Modal copy switches to "Existing job didn't cancel cleanly. Try again?"
        // with a manual retry button. No new job created automatically.
        await expect(page.getByTestId('cancel-stuck-message')).toBeVisible({ timeout: 11_000 });
    });

    test('E-A31: Dismiss button closes modal without action', async ({ page }) => {
        // 409 modal showing.
        // Click Dismiss.
        // Modal disappears. No POST /api/wiki/jobs/{id}/cancel; no new job created.
        await expect(page.getByTestId('idempotency-modal')).toHaveCount(0);
    });
});
