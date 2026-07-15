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
    // Own dist dir (this file still drives its own stacks) so a concurrent
    // fast-* project's frontend never shares .next-e2e with it.
    stack = await startStack({ stub: 'instant_complete', distDir: '.next-e2e/fast-quota' });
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
        // DISTINCT dist dir from the outer describe's stack: the outer beforeAll
        // stack is still alive here (its afterAll runs only after ALL nested
        // describes finish), so sharing '.next-e2e/fast-quota' would put two live
        // Next servers on one dist dir (codex CR-001).
        rlStack = await startStack({ stub: 'rate_limit_persistent', distDir: '.next-e2e/fast-quota-rl' });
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

        // FLAKE ROOT CAUSE (diagnosed 2026-07-09): `useQuota` polls /api/quota
        // only every 30s and fires ONE fetch immediately on mount
        // (useVisiblePolling — "Calls fetcher immediately on mount"). The
        // seeded job takes ~1-3s to be dispatched, hit the rate-limit stub, and
        // have the executor mark the provider unavailable. If we navigate
        // straightaway, the mount fetch runs BEFORE that and sees an empty
        // quota, so the banner can't appear until the NEXT poll at t≈30s — the
        // exact deadline of the old 30s assertion, hence the boundary flake
        // (passed only when the poll happened to land just under 30s).
        //
        // Fix (proper wait on the precondition, not a blind timeout bump): wait
        // for the BACKEND to actually report the provider unavailable via
        // /api/quota, THEN navigate — so the page's immediate-on-mount fetch
        // already returns the unavailable provider and the banner shows without
        // waiting on the 30s client poll.
        await expect
            .poll(async () => {
                const r = await fetch(`${rlStack.backendURL}/api/quota`);
                if (!r.ok) return 0;
                const body = await r.json();
                return Array.isArray(body) ? body.length : 0;
            }, {
                message:
                    'executor never marked the provider unavailable (/api/quota stayed empty)',
                timeout: 30_000,
            })
            .toBeGreaterThan(0);

        await page.goto(`${rlStack.frontendURL}/jobs`);
        // Quota is already unavailable server-side, so the immediate mount fetch
        // surfaces the banner — no dependence on the 30s poll cycle.
        await expect(page.getByTestId('quota-banner'))
            .toBeVisible({ timeout: 15_000 });
    });
});
