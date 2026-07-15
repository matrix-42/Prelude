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
import { type Page, type Route } from '@playwright/test';
import { test, expect } from '../fixtures/test';
import { type Stack } from '../fixtures/server';

// Dedicated slow_running worker stack (fast-idempotency project): its real-backend
// tests need an active long job, so it is NOT shared with other specs.
let stack: Stack;

test.beforeAll(async ({ stack: s }) => {
    stack = s;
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
 * UI-side contract (E-A28..E-A31). The repo-page → IdempotencyConflictModal
 * wireup HAS shipped: page.tsx renders <IdempotencyConflictModal> and opens
 * it when POST /api/wiki/generate returns 409 with
 * detail={error:'idempotency_conflict', existing_job_id, existing_params}.
 * These are route-interception tests (same pattern as
 * branch_identity_phase2.spec.ts): every backend call is stubbed at the
 * browser layer so the 409 (and the cancel→retry follow-up) are deterministic
 * and independent of real job/store state.
 */
const UI_OWNER = 'idem-ui';
const UI_REPO = 'r1';
const UI_REPO_URL = `https://github.com/${UI_OWNER}/${UI_REPO}`;
const UI_REPO_KEY = 'github__idem-ui__r1__b-deadbeefcafebabe__en';
const EXISTING_JOB_ID = 'existing-job-42';

/** Minimal cached-wiki payload so a wiki renders and the Regenerate modal
 *  (generation-modal-button) is reachable. */
function uiCachePayload(branch = 'main') {
    const pageId = 'overview';
    return {
        wiki_structure: {
            id: 'wiki', title: `Wiki for ${branch}`,
            description: `Generated from ${branch}`,
            pages: [{
                id: pageId, title: 'Overview', content: '# Overview',
                filePaths: ['src/main.py'], importance: 'high', relatedPages: [],
            }],
            sections: [{ id: 's1', title: 'Sec', pages: [pageId] }],
            rootSections: ['s1'],
        },
        generated_pages: {
            [pageId]: {
                id: pageId, title: 'Overview', content: '# Overview',
                filePaths: ['src/main.py'], importance: 'high', relatedPages: [],
            },
        },
        git: { branch, commit_short: 'abc1234' },
        repo: {
            owner: UI_OWNER, repo: UI_REPO, type: 'github',
            repoUrl: UI_REPO_URL, token: null, localPath: null,
        },
        repo_url: UI_REPO_URL,
    };
}

interface UIState {
    generateBodies: Array<Record<string, unknown>>;
    cancelPaths: string[];
    /** How many generate POSTs return 409 before switching to 200. The first
     *  N calls conflict; the rest succeed. */
    conflictsRemaining: number;
}

/** Stub every endpoint the repo page + the conflict modal touch. */
async function stubBackendUI(page: Page, state: UIState) {
    const json = (route: Route, body: unknown, status = 200) =>
        route.fulfill({
            status, contentType: 'application/json',
            body: JSON.stringify(body ?? null),
        });

    await page.route('**/api/auth/status', (r) => json(r, { auth_required: false }));
    await page.route('**/api/wiki_cache**', (r) => json(r, uiCachePayload('main')));

    // U20-9: the READER now loads via the structure-first bootstrap endpoint
    // — mirror the cache stub (initial_page = first page's content) so the
    // wiki renders exactly as it did with the full payload.
    await page.route('**/api/wiki/bootstrap**', (r) => {
        const c = uiCachePayload('main') as Record<string, any> | null; // eslint-disable-line @typescript-eslint/no-explicit-any
        if (!c || !c.wiki_structure) return json(r, null);
        const pages = (c.wiki_structure.pages ?? []) as Array<Record<string, any>>; // eslint-disable-line @typescript-eslint/no-explicit-any
        const first = pages[0];
        const gen = (c.generated_pages ?? {}) as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
        return json(r, {
            ...c,
            generated_pages: undefined,
            is_complete: pages.length > 0 && pages.every((p) => gen[p.id]),
            revision: '2026-07-13T00:00:00Z',
            repo_key: UI_REPO_KEY,
            initial_page: first && gen[first.id]
                ? { id: first.id, content: gen[first.id].content ?? '' }
                : null,
        });
    });

    await page.route('**/api/wiki/guidance**', (r) =>
        json(r, { text: '', exists: false, path: null }),
    );
    await page.route('**/api/wiki/status/**', (r) =>
        json(r, {
            status: 'running', current_step: 'Generating',
            pages_completed: 0, pages_total: 1,
        }),
    );
    await page.route('**/api/secrets/token**', (route) => {
        const m = route.request().method();
        if (m === 'GET') return json(route, { stored: false });
        if (m === 'PUT') return json(route, { stored: true });
        if (m === 'DELETE') return json(route, { deleted: true });
        return route.continue();
    });
    await page.route('**/api/branch/canonical', (r) =>
        json(r, { branch: 'main', repo_key: UI_REPO_KEY }),
    );

    // Unified /api/jobs handler: list, single-job detail poll, and cancel.
    await page.route('**/api/jobs**', (route) => {
        const req = route.request();
        const path = new URL(req.url()).pathname;
        if (req.method() === 'POST' && path.endsWith('/cancel')) {
            state.cancelPaths.push(path);
            return json(route, { status: 'ok' });
        }
        const detail = path.match(/\/api\/jobs\/([^/]+)$/);
        if (req.method() === 'GET' && detail) {
            // The modal's post-cancel poll waits for a terminal state.
            return json(route, { job_id: detail[1], status: 'CANCELLED' });
        }
        return json(route, []); // list
    });

    // POST /api/wiki/generate → 409 (conflict) then 200 (retry succeeds).
    await page.route('**/api/wiki/generate', (route) => {
        state.generateBodies.push(
            route.request().postDataJSON() as Record<string, unknown>,
        );
        if (state.conflictsRemaining > 0) {
            state.conflictsRemaining -= 1;
            return route.fulfill({
                status: 409, contentType: 'application/json',
                body: JSON.stringify({
                    detail: {
                        error: 'idempotency_conflict',
                        existing_job_id: EXISTING_JOB_ID,
                        existing_params: {
                            owner: UI_OWNER, repo: UI_REPO, model: 'opus',
                        },
                    },
                }),
            });
        }
        return json(route, { job_id: 'fresh-job-99', status: 'pending' });
    });
}

function uiRepoURL(): string {
    const q = new URLSearchParams({
        type: 'github', repo_url: UI_REPO_URL, language: 'en', branch: 'main',
    });
    return `${stack.frontendURL}/${UI_OWNER}/${UI_REPO}?${q.toString()}`;
}

/** Render the wiki, open the Regenerate modal, click Generate → drive the
 *  409 so the IdempotencyConflictModal appears. */
async function triggerConflict(page: Page) {
    await expect(
        page.getByRole('heading', { name: 'Wiki for main' }),
    ).toBeVisible({ timeout: 15_000 });
    await page.getByTestId('generation-modal-button').click();
    await expect(page.getByTestId('generation-modal')).toBeVisible();
    await page.getByTestId('generation-confirm').click();
    await expect(page.getByTestId('idempotency-modal')).toBeVisible({ timeout: 15_000 });
}

test.describe('IdempotencyConflictModal — UI contract (E-A28..E-A31)', () => {
    test('E-A28: View existing job navigates to Activity jobs tab with the job selected', async ({
        page,
    }) => {
        const state: UIState = { generateBodies: [], cancelPaths: [], conflictsRemaining: 99 };
        await stubBackendUI(page, state);
        await page.goto(uiRepoURL());
        await triggerConflict(page);

        // The diff panel renders (existing model=opus vs attempted sonnet).
        await expect(page.getByTestId('modal-diff-list')).toBeVisible();

        // "View existing job" is a Link to /activity?tab=jobs&selected=<id>
        // (sidebar-shell Phase A: /jobs deep links target the Activity tab).
        await page.getByTestId('modal-view-existing').click();
        await page.waitForURL(
            new RegExp(`/activity\\?tab=jobs&selected=${EXISTING_JOB_ID}`), { timeout: 15_000 },
        );
        expect(page.url()).toContain(`selected=${EXISTING_JOB_ID}`);
    });

    test('E-A29: Cancel & retry cancels the existing job then POSTs a fresh generate', async ({
        page,
    }) => {
        // Only the first generate conflicts; the retry (after cancel) succeeds.
        const state: UIState = { generateBodies: [], cancelPaths: [], conflictsRemaining: 1 };
        await stubBackendUI(page, state);
        await page.goto(uiRepoURL());
        await triggerConflict(page);

        // First generate POST is the conflicting attempt.
        expect(state.generateBodies).toHaveLength(1);

        await page.getByTestId('modal-cancel-and-retry').click();

        // The existing job's cancel endpoint was hit ...
        await expect
            .poll(() => state.cancelPaths.length, { timeout: 15_000 })
            .toBeGreaterThan(0);
        expect(state.cancelPaths[0]).toContain(`/api/jobs/${EXISTING_JOB_ID}/cancel`);

        // ... and a NEW generate POST follows (2 total: conflict + retry).
        await expect
            .poll(() => state.generateBodies.length, { timeout: 15_000 })
            .toBe(2);

        // The modal closes once the retry is dispatched.
        await expect(page.getByTestId('idempotency-modal')).toHaveCount(0);
    });

    test('E-A31: Dismiss removes the modal from the DOM', async ({ page }) => {
        const state: UIState = { generateBodies: [], cancelPaths: [], conflictsRemaining: 99 };
        await stubBackendUI(page, state);
        await page.goto(uiRepoURL());
        await triggerConflict(page);

        await page.getByTestId('modal-dismiss').click();
        await expect(page.getByTestId('idempotency-modal')).toHaveCount(0);

        // Dismiss must NOT retry — no cancel, no second generate.
        expect(state.cancelPaths).toHaveLength(0);
        expect(state.generateBodies).toHaveLength(1);
    });
});
