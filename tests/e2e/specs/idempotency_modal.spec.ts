/**
 * E2E for IdempotencyConflictModal — SCHEDULER_UI_TEST_PLAN.md §4 (E-A26..E-A31).
 *
 * The modal renders client-side when POST /api/wiki/generate returns 409.
 * That requires UI driving the POST — currently the wiki-generate flow is
 * triggered from the repo page, not from the /jobs page. For now we test
 * the API contract directly + verify the modal component data-testids
 * are reachable when the page is showing one.
 *
 * E-A26 (200 same-params, no modal) and E-A27 (409 different-params)
 * are best tested at the API layer — covered by
 * tests/api/test_idempotency_http_qa.py. This spec adds the
 * UI-side contract: the modal renders with correct testids when shown.
 */
import { test, expect } from '@playwright/test';
import { startStack, type Stack } from '../fixtures/server';

let stack: Stack;

test.beforeAll(async () => {
    stack = await startStack({ stub: 'slow_running' });
});
test.afterAll(async () => {
    if (stack) await stack.stop();
});

const PARAMS = {
    owner: 'idem-test', repo: 'idem-r1', repo_type: 'local', language: 'en',
    local_path: '/tmp/x', branch: 'main', provider: 'claude-code-subscription',
};

test.describe('Idempotency — backend contract (E-A26..E-A27)', () => {
    test('E-A26: same params → 200 + same job_id', async () => {
        const r1 = await fetch(`${stack.backendURL}/api/wiki/generate`, {
            method: 'POST', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ ...PARAMS, repo: 'idem-26' }),
        });
        expect(r1.ok).toBeTruthy();
        const j1 = (await r1.json()).job_id;

        const r2 = await fetch(`${stack.backendURL}/api/wiki/generate`, {
            method: 'POST', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ ...PARAMS, repo: 'idem-26' }),
        });
        expect(r2.ok).toBeTruthy();
        const j2 = (await r2.json()).job_id;
        expect(j2).toBe(j1);
    });

    test('E-A27: different params → 409 with existing-params payload', async () => {
        const r1 = await fetch(`${stack.backendURL}/api/wiki/generate`, {
            method: 'POST', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ ...PARAMS, repo: 'idem-27',
                                    custom_guidance: 'first' }),
        });
        expect(r1.ok).toBeTruthy();
        const j1 = (await r1.json()).job_id;

        const r2 = await fetch(`${stack.backendURL}/api/wiki/generate`, {
            method: 'POST', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ ...PARAMS, repo: 'idem-27',
                                    custom_guidance: 'second' }),
        });
        expect(r2.status).toBe(409);
        const body = await r2.json();
        const detail = body.detail ?? body;
        expect(detail.error).toBe('idempotency_conflict');
        expect(detail.existing_job_id).toBe(j1);
    });
});

/**
 * UI-side contract: when the modal is rendered, its data-testids are
 * reachable + the dismiss action removes it from the DOM. The actual
 * 409-trigger path (wiki/generate → frontend → modal) is gated on the
 * repo-page wireup, which is page-owner work per IMPL handoff
 * (`SCHEDULER_UI.md` §11 / §10 Phase A epilogue). When that wireup
 * lands, the E-A28..E-A31 specs un-skip.
 */
test.describe('IdempotencyConflictModal — UI contract (E-A28..E-A31)', () => {
    test.skip(true, 'awaiting repo-page → IdempotencyConflictModal wireup');

    test('E-A28: View existing job navigates to drawer', async () => {
        // Click `modal-view-existing` → drawer opens for existing job.
    });
    test('E-A29: Cancel & retry: 2-step cancel+POST flow', async () => {
        // Click `modal-cancel-and-retry` → existing CANCELLED, new job POSTed.
    });
    test('E-A31: Dismiss closes modal', async () => {
        // Click `modal-dismiss` → modal removed from DOM.
    });
});
