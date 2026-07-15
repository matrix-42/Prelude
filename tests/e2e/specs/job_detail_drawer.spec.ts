/**
 * E2E for JobDetailDrawer — SCHEDULER_UI_TEST_PLAN.md §4 (E-A13..E-A20).
 *
 * Stack: backend (PRELUDE_TEST_HANDLER=slow_running so jobs stay RUNNING
 * long enough to inspect) + Next.js dev.
 */
import { test, expect } from '../fixtures/test';
import { type Stack } from '../fixtures/server';

// Dedicated slow_running worker stack (fast-drawer project): accumulates active
// slow jobs + uses .first()/action state, so it is NOT shared with other specs.
let stack: Stack;

test.beforeAll(async ({ stack: s }) => {
    stack = s;
});

async function seedJob(backendURL: string, repo = 'd-test'): Promise<string> {
    const res = await fetch(`${backendURL}/api/wiki/generate`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
            owner: 'alice', repo, repo_type: 'local', language: 'en',
            local_path: '/tmp/x', branch: 'main', provider: 'claude-code-subscription',
        }),
    });
    expect(res.ok).toBeTruthy();
    return (await res.json()).job_id;
}

test.describe('JobDetailDrawer — Phase A E2E', () => {
    test('E-A13: drawer opens with full job_id visible', async ({ page }) => {
        const jobId = await seedJob(stack.backendURL, 'd-13');
        await expect.poll(async () => {
            const res = await fetch(`${stack.backendURL}/api/jobs/${jobId}/events`);
            expect(res.ok).toBeTruthy();
            return (await res.json()).length;
        }, { timeout: 10_000 }).toBeGreaterThan(0);
        await page.goto(`${stack.frontendURL}/jobs`);
        await page.getByTestId('job-row').first().waitFor({ timeout: 10_000 });
        await page.getByTestId('job-row').first().click();

        const drawer = page.getByTestId('job-detail-drawer');
        await expect(drawer).toBeVisible();
        const timeline = page.getByTestId('event-timeline');
        await expect(timeline).toBeVisible();
        await expect(timeline.getByTestId('event-row').first()).toBeVisible();
        // Full job_id (UUID) must be visible somewhere in the drawer —
        // truncation in the table header is fine, but the source of
        // truth lives inside.
        await expect(drawer).toContainText(jobId);
    });

    test('E-A14: params block renders pretty JSON', async ({ page }) => {
        // UI-Q3 resolved in 374cf39 — `_job_to_dict` now exposes `params`.
        await seedJob(stack.backendURL, 'd-14');
        await page.goto(`${stack.frontendURL}/jobs`);
        await page.getByTestId('job-row').first().waitFor({ timeout: 10_000 });
        await page.getByTestId('job-row').first().click();
        const params = page.getByTestId('drawer-params');
        await expect(params).toBeVisible();
        await expect(params).toContainText('"owner"');
        await expect(params).toContainText('"alice"');
    });

    test('E-A17a: Cancel button is reachable + clickable for a RUNNING job', async ({ page }) => {
        // Pure UI presence — the network outcome of the click is exercised
        // by the API-side test below + the existing
        // tests/api/test_cancel_during_llm_qa.py suite.
        await seedJob(stack.backendURL, 'd-17a');
        await page.goto(`${stack.frontendURL}/jobs`);
        await page.getByTestId('job-row').first().waitFor({ timeout: 10_000 });
        await page.getByTestId('job-row').first().click();
        const cancelBtn = page.getByTestId('drawer-cancel');
        await expect(cancelBtn).toBeVisible();
        await expect(cancelBtn).toBeEnabled();
    });

    test('E-A17b: POST /api/jobs/{id}/cancel transitions job to CANCELLED', async () => {
        const id = await seedJob(stack.backendURL, 'd-17b');
        // The slow_running stub's await asyncio.sleep(30) is interrupted by
        // task.cancel(), so the cancel API alone is enough to reach CANCELLED.
        const res = await fetch(
            `${stack.backendURL}/api/jobs/${id}/cancel`, { method: 'POST' });
        expect(res.ok).toBeTruthy();
        await expect.poll(async () => {
            const r = await fetch(`${stack.backendURL}/api/jobs/${id}`);
            const body = await r.json();
            return body.status;
        }, { timeout: 10_000 }).toBe('CANCELLED');
    });

    test('E-A18: action buttons match the job status', async ({ page }) => {
        // RUNNING (slow_running stub keeps the job in RUNNING).
        await seedJob(stack.backendURL, 'd-18-running');
        await page.goto(`${stack.frontendURL}/jobs`);
        await page.getByTestId('job-row').first().waitFor({ timeout: 10_000 });
        await page.getByTestId('job-row').first().click();
        // RUNNING → Cancel visible; Resume hidden; Retry hidden.
        await expect(page.getByTestId('drawer-cancel')).toBeVisible();
        await expect(page.getByTestId('drawer-resume')).toHaveCount(0);
        await expect(page.getByTestId('drawer-retry')).toHaveCount(0);
    });

    test('drawer closes on backdrop click', async ({ page }) => {
        await seedJob(stack.backendURL, 'd-close');
        await page.goto(`${stack.frontendURL}/jobs`);
        await page.getByTestId('job-row').first().waitFor({ timeout: 10_000 });
        await page.getByTestId('job-row').first().click();
        await expect(page.getByTestId('job-detail-drawer')).toBeVisible();
        await page.getByTestId('drawer-backdrop').click();
        await expect(page.getByTestId('job-detail-drawer')).toHaveCount(0);
    });
});
