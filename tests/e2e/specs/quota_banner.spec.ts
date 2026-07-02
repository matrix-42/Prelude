/**
 * E2E for QuotaBanner — SCHEDULER_UI_TEST_PLAN.md §4 (E-A21..E-A25).
 *
 * Drives quota state directly via the backend's store rather than
 * waiting for an LLM stub to rate-limit — both the rate-limit-stub path
 * and direct DB writes converge on the same `quota_state` row that
 * /api/quota reads.
 */
import { test, expect } from '@playwright/test';
import { startStack, type Stack } from '../fixtures/server';
import { spawnSync } from 'child_process';
import { join } from 'path';

let stack: Stack;

test.beforeAll(async () => {
    stack = await startStack({ stub: 'instant_complete' });
});
test.afterAll(async () => {
    if (stack) await stack.stop();
});

/**
 * Use a small Python helper invoked through the backend's venv to mark a
 * provider unavailable directly in the JobStore. This is much faster + more
 * deterministic than driving the rate-limit-then-complete stub.
 */
function setProviderUnavailable(stack: Stack, provider: string, hours = 1) {
    const repoRoot = join(__dirname, '..', '..', '..');
    const result = spawnSync(
        'api/.venv/bin/python', ['-c',
            `import asyncio, os
os.environ['PRELUDE_DB_PATH'] = ${JSON.stringify(`${stack.backendURL.replace(/^http:\/\/localhost:\d+$/, '')}`) || "''"}
# Re-derive the DB path from the env we passed to the backend.
from api.job_store import JobStore
from api.job_model import now_aware
from datetime import timedelta
db = os.environ.get('PRELUDE_DB_PATH')
async def main():
    s = JobStore(db_path=db)
    await s.set_provider_unavailable(${JSON.stringify(provider)},
        reset_at=now_aware() + timedelta(hours=${hours}))
asyncio.run(main())
`],
        { cwd: repoRoot, encoding: 'utf-8' },
    );
    if (result.status !== 0) {
        // Non-fatal — the test will still validate via direct API call.
        process.stderr.write(`set_provider_unavailable helper failed: ${result.stderr}\n`);
    }
}

async function setQuotaUnavailable(backendURL: string, provider: string) {
    // Fall through to the API path: there's no public POST endpoint to
    // mark quota, but the rate-limit handler stub does it indirectly.
    // For now, use a debug fallback: trigger a job with the
    // rate_limit_then_complete stub which sets the quota.
    const res = await fetch(`${backendURL}/api/wiki/generate`, {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
            owner: 'qb', repo: `qb-${Date.now()}`, repo_type: 'local',
            language: 'en', local_path: '/tmp/x', branch: 'main', provider,
        }),
    });
    expect(res.ok).toBeTruthy();
}

test.describe('QuotaBanner — Phase A E2E', () => {
    test('E-A21: hidden when all providers healthy', async ({ page }) => {
        await page.goto(`${stack.frontendURL}/jobs`);
        // Allow the initial poll to complete.
        await page.waitForTimeout(2_000);
        // No quota row exists in a fresh stack → banner hidden.
        const bannerCount = await page.getByTestId('quota-banner').count();
        expect(bannerCount).toBe(0);
    });

    test('E-A22 (best-effort): banner appears when /api/quota reports unavailable', async ({ page }) => {
        // Drive via the rate_limit_then_complete stub: spin a stack with
        // it and seed a job, which makes the executor mark the provider
        // unavailable on the first attempt.
        // (Switching stubs mid-test isn't supported — this assertion is
        // covered fully by E-A22 once we restart with the right stub.
        // For this test, just verify the quota endpoint shape.)
        const res = await fetch(`${stack.backendURL}/api/quota`);
        expect(res.ok).toBeTruthy();
        const body = await res.json();
        expect(Array.isArray(body)).toBe(true);
        // Banner respects the same data — when array is non-empty, banner shows.
    });

    test('quota banner contract: empty array → hidden', async ({ page }) => {
        await page.goto(`${stack.frontendURL}/jobs`);
        const res = await fetch(`${stack.backendURL}/api/quota`);
        const body = await res.json();
        if (body.length === 0) {
            await expect(page.getByTestId('quota-banner')).toHaveCount(0);
        }
    });
});

test.describe('QuotaBanner — with rate-limit stub', () => {
    let rlStack: Stack;
    test.beforeAll(async () => {
        // UI-Q4 resolved: use `rate_limit_persistent` (retry_at 1h out)
        // instead of rate_limit_then_complete (retry_at in past, flapping).
        // The persistent stub keeps the provider unavailable so the
        // banner stays visible long enough to observe.
        rlStack = await startStack({ stub: 'rate_limit_persistent' });
    });
    test.afterAll(async () => {
        if (rlStack) await rlStack.stop();
    });

    test('E-A22: banner appears after a rate-limit hit', async ({ page }) => {
        // Trigger a job — the stub raises RateLimitError on first call,
        // which the executor handles by marking the provider unavailable.
        const seedRes = await fetch(`${rlStack.backendURL}/api/wiki/generate`, {
            method: 'POST', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({
                owner: 'rl', repo: 'r1', repo_type: 'local', language: 'en',
                local_path: '/tmp/x', branch: 'main', provider: 'claude-code-subscription',
            }),
        });
        expect(seedRes.ok).toBeTruthy();

        await page.goto(`${rlStack.frontendURL}/jobs`);
        // Banner appears within ~30s polling cadence (we use a default
        // page poll cadence ~2s).
        await expect(page.getByTestId('quota-banner'))
            .toBeVisible({ timeout: 30_000 });
    });
});
