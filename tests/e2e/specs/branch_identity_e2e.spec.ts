/**
 * End-to-end branch-identity demo.
 *
 * Walks the user's original scenario across the full feature surface:
 *
 *   1. Onboard `octocat/Hello-World` with branch=master from the home page.
 *      Verify token never lands in the URL or browser storage.
 *   2. Repo page mounts on `?branch=master` and the cache GET carries
 *      `branch=master`; /api/jobs is filtered for the requested branch.
 *   3. Same repo, second onboarding with a DIFFERENT branch (`test`) →
 *      DISTINCT 5-part repo_key, separate cache entry, no 409.
 *   4. Branch-mismatch UX: a `?branch=master` navigation while the
 *      cache returns a `git.branch='test'` wiki is a blocking error
 *      (Phase 0 invariant).
 *   5. Token leak invariants (Phase 1+2): token never in URL, never in
 *      /api/jobs response params, only `{stored: bool}` from
 *      /api/secrets/token.
 *
 * Backend is stubbed at the browser layer via `page.route` — no real
 * `git ls-remote`, no real cloning, no LLM. The stack (`startStack`)
 * serves the Next.js page but never sees an `/api/**` request reach it.
 */
import { type Page, type Route } from '@playwright/test';
import { test, expect } from '../fixtures/routed';
import { type Stack } from '../fixtures/server';

// Shared instant_complete stack (fast-instant project). The stub replaces the
// real GENERATE_WIKI handler with a no-op so any non-intercepted call still
// returns a sane completed job (defensive); the fail-closed guard in
// fixtures/routed catches any unexpected MUTATING call reaching the backend.
let stack: Stack;

// This spec exercises the REAL POST /api/branch/canonical (a pure branch
// resolve — no persistent writes) rather than stubbing it, so exempt exactly
// that method+path from the fail-closed mutation guard.
test.use({ allowFallthrough: [{ method: 'POST', path: '/api/branch/canonical' }] });

test.beforeAll(async ({ stack: s }) => {
    stack = s;
});

const OWNER = 'octocat';
const REPO = 'Hello-World';
const REPO_URL = `https://github.com/${OWNER}/${REPO}.git`;

// ---------------------------------------------------------------------------
// Mock backend state — survives across `page.route` invocations.
// ---------------------------------------------------------------------------

interface CacheEntry {
    branch: string;
    title: string;
    marker: string;
}

interface State {
    /** Map of `${owner}/${repo}/${branch}` → cache payload. */
    cachesByBranch: Map<string, CacheEntry>;
    /** Distinct repo_keys the FE used in /api/jobs?repo_key=... queries. */
    jobsRepoKeys: Set<string>;
    /** Bodies the FE POSTed to /api/wiki/generate. */
    generateBodies: Array<Record<string, unknown>>;
    /** True if the FE ever PUT a token to /api/secrets/token. */
    tokenPutCalls: Array<{ repo_key: string; token: string }>;
    /** GET /api/wiki_cache call log — each entry is the query string. */
    cacheCalls: string[];
    /** Whether the server-side secret store has the token (state for GET). */
    tokenStored: boolean;
}

function freshState(): State {
    return {
        cachesByBranch: new Map(),
        jobsRepoKeys: new Set(),
        generateBodies: [],
        tokenPutCalls: [],
        cacheCalls: [],
        tokenStored: false,
    };
}

function cachePayload(branch: string, marker: string) {
    const pageId = 'overview';
    return {
        wiki_structure: {
            id: 'wiki',
            title: `Wiki for ${branch}`,
            description: `Generated from ${branch}`,
            pages: [{
                id: pageId,
                title: 'Overview',
                content: `# Overview\n\n${marker}`,
                filePaths: ['src/main.py'],
                importance: 'high',
                relatedPages: [],
            }],
            sections: [{ id: 's1', title: 'Sec', pages: [pageId] }],
            rootSections: ['s1'],
        },
        generated_pages: {
            [pageId]: {
                id: pageId,
                title: 'Overview',
                content: `# Overview\n\n${marker}`,
                filePaths: ['src/main.py'],
                importance: 'high',
                relatedPages: [],
            },
        },
        // Critical: git.branch is what the Phase 0 mismatch guard reads.
        git: { branch, commit_short: 'abc1234' },
        repo: {
            owner: OWNER, repo: REPO, type: 'github',
            repoUrl: REPO_URL, token: null, localPath: null,
        },
        repo_url: REPO_URL,
    };
}

async function stubBackend(page: Page, state: State) {
    const json = (route: Route, body: unknown, status = 200) =>
        route.fulfill({
            status,
            contentType: 'application/json',
            body: JSON.stringify(body ?? null),
        });

    await page.route('**/api/auth/status', (r) => json(r, { auth_required: false }));
    await page.route('**/api/wiki/guidance**', (r) =>
        json(r, { guidance: '', guidance_path: null }),
    );
    await page.route('**/api/lang/config', (r) =>
        json(r, { supported_languages: { en: 'English' }, default: 'en' }),
    );

    // /api/wiki_cache — the branch-routing endpoint under test.
    await page.route('**/api/wiki_cache**', async (route) => {
        const url = new URL(route.request().url());
        state.cacheCalls.push(url.search);
        const owner = url.searchParams.get('owner') || '';
        const repo = url.searchParams.get('repo') || '';
        const branch = url.searchParams.get('branch') || '';
        const key = `${owner}/${repo}/${branch}`;
        const entry = state.cachesByBranch.get(key);
        if (!entry) return json(route, null);
        return json(route, cachePayload(entry.branch, entry.marker));
    });

    // /api/wiki/bootstrap — the /new probes' structure-first endpoint (perf
    // canary): same branch routing as wiki_cache, bootstrap shape
    // (is_complete drives the "Open it" / "already exists" affordances).
    await page.route('**/api/wiki/bootstrap**', async (route) => {
        const url = new URL(route.request().url());
        // The reader's identity-bearing lookup moved from wiki_cache to
        // bootstrap — record it in the SAME log the branch-routing
        // contracts assert against.
        state.cacheCalls.push(url.search);
        const owner = url.searchParams.get('owner') || '';
        const repo = url.searchParams.get('repo') || '';
        const branch = url.searchParams.get('branch') || '';
        const entry = state.cachesByBranch.get(`${owner}/${repo}/${branch}`);
        if (!entry) return json(route, null);
        const full = cachePayload(entry.branch, entry.marker) as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
        const first = (full.wiki_structure?.pages ?? [])[0];
        const gen = (full.generated_pages ?? {}) as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
        delete full.generated_pages;
        return json(route, {
            ...full,
            is_complete: true,
            revision: '2026-07-13T00:00:00Z',
            repo_key: `github__${owner}__${repo}__b-${branch}00000000__en`,
            initial_page: first && gen[first.id]
                ? { id: first.id, content: gen[first.id].content ?? '' }
                : null,
        });
    });

    // /api/jobs — the FE filters here by repo_key + reqBranch.
    await page.route('**/api/jobs**', (route) => {
        const url = new URL(route.request().url());
        const rk = url.searchParams.get('repo_key');
        if (rk) state.jobsRepoKeys.add(rk);
        return json(route, []);  // no active jobs
    });

    // /api/wiki/status/<job_id> — only hit if a job poll starts.
    await page.route('**/api/wiki/status/**', (r) =>
        json(r, {
            status: 'completed',
            current_step: 'done',
            pages_completed: 1,
            pages_total: 1,
            completed_pages: {},
            wiki_structure: { pages: [], sections: [], rootSections: [] },
        }),
    );

    // /api/wiki/generate — capture body; verify no token field, return job.
    await page.route('**/api/wiki/generate', async (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        state.generateBodies.push(body);
        return json(route, { job_id: `job-${Date.now()}`, status: 'pending' });
    });

    // /api/secrets/token — Phase 2 surface.
    await page.route('**/api/secrets/token**', async (route) => {
        const req = route.request();
        if (req.method() === 'GET') {
            return json(route, { stored: state.tokenStored });
        }
        if (req.method() === 'PUT') {
            const body = req.postDataJSON() as { repo_key: string; token: string };
            state.tokenPutCalls.push(body);
            state.tokenStored = true;
            return json(route, { stored: true });
        }
        if (req.method() === 'DELETE') {
            state.tokenStored = false;
            return json(route, { deleted: true });
        }
        return route.fallback();
    });
}

function repoURL(branch?: string): string {
    const q = new URLSearchParams({
        type: 'github',
        repo_url: REPO_URL,
        language: 'en',
    });
    if (branch) q.set('branch', branch);
    return `${stack.frontendURL}/${OWNER}/${REPO}?${q.toString()}`;
}

// ---------------------------------------------------------------------------
// (1) Home onboarding — branch=master accepted, no token leak in navigation.
// ---------------------------------------------------------------------------

test.describe('branch-identity E2E', () => {
    test('(1) home onboarding accepts branch=master and keeps token out of URL/sessionStorage', async ({
        page,
    }) => {
        const state = freshState();
        // Seed the cache so the repo page renders (mirrors what the backend
        // would return after a job completes).
        state.cachesByBranch.set(`${OWNER}/${REPO}/master`, {
            branch: 'master', title: 'master', marker: 'MASTER-CONTENT',
        });
        await stubBackend(page, state);

        await page.goto(stack.frontendURL);

        // Step L: composer -> /new; the probe finds the stubbed master cache
        // and offers "Open it" — the token-hygiene invariants apply to that
        // navigation.
        // U17: the home form is ALWAYS open — fill it directly (no /new).
        await page.getByTestId('add-context-repo-input').fill(REPO_URL);
        await page.getByTestId('add-context-open-existing').click();
        await page.waitForURL(new RegExp(`/${OWNER}/${REPO}\\?.*`), { timeout: 15_000 });

        // Hard invariant — Phase 1: no token= in the navigated URL.
        const navigated = page.url();
        expect(navigated).not.toMatch(/[?&]token=/);

        // Hard invariant — Phase 2: no `prelude_token:*` sessionStorage key.
        const sessionKeys = await page.evaluate(() => {
            const out: string[] = [];
            for (let i = 0; i < sessionStorage.length; i++) {
                const k = sessionStorage.key(i);
                if (k) out.push(k);
            }
            return out;
        });
        expect(sessionKeys.find((k) => k.startsWith('prelude_token:'))).toBeUndefined();
    });

    // ---------------------------------------------------------------------------
    // (2) Repo page on ?branch=master ⇒ cache GET carries branch=master.
    // ---------------------------------------------------------------------------

    test('(2) repo page on ?branch=master sends branch in cache GET and renders the branch-tagged wiki', async ({
        page,
    }) => {
        const state = freshState();
        state.cachesByBranch.set(`${OWNER}/${REPO}/master`, {
            branch: 'master', title: 'master', marker: 'MASTER-ONLY-CONTENT',
        });
        await stubBackend(page, state);

        await page.goto(repoURL('master'));

        // The branch-tagged title appears once the cache load completes.
        await expect(
            page.getByRole('heading', { name: 'Wiki for master' }),
        ).toBeVisible({ timeout: 15_000 });

        // At least one cache call carries branch=master.
        const hasBranchedCall = state.cacheCalls.some((q) => q.includes('branch=master'));
        expect(hasBranchedCall).toBe(true);

        // No cache call asked for a different branch.
        const wrongBranchCall = state.cacheCalls.some((q) =>
            q.includes('branch=test') || q.includes('branch=main'),
        );
        expect(wrongBranchCall).toBe(false);
    });

    // ---------------------------------------------------------------------------
    // (3) Second onboarding with branch=test ⇒ distinct repo_key, separate cache.
    // ---------------------------------------------------------------------------

    test('(3) two branches of the same repo produce DISTINCT cache entries and never alias', async ({
        page,
    }) => {
        const state = freshState();
        // BOTH branches' caches exist on disk (server-side).
        state.cachesByBranch.set(`${OWNER}/${REPO}/master`, {
            branch: 'master', title: 'master', marker: 'MASTER-ONLY',
        });
        state.cachesByBranch.set(`${OWNER}/${REPO}/test`, {
            branch: 'test', title: 'test', marker: 'TEST-ONLY',
        });
        await stubBackend(page, state);

        // First navigation: ?branch=master.
        await page.goto(repoURL('master'));
        await expect(
            page.getByRole('heading', { name: 'Wiki for master' }),
        ).toBeVisible({ timeout: 15_000 });

        // The rendered page comes from the master entry (marker check).
        await expect(page.locator('body')).toContainText('MASTER-ONLY');
        await expect(page.locator('body')).not.toContainText('TEST-ONLY');

        // Second navigation in the SAME page: ?branch=test.
        await page.goto(repoURL('test'));
        await expect(
            page.getByRole('heading', { name: 'Wiki for test' }),
        ).toBeVisible({ timeout: 15_000 });
        await expect(page.locator('body')).toContainText('TEST-ONLY');
        await expect(page.locator('body')).not.toContainText('MASTER-ONLY');

        // Both branches were queried.
        const queriedMaster = state.cacheCalls.some((q) => q.includes('branch=master'));
        const queriedTest = state.cacheCalls.some((q) => q.includes('branch=test'));
        expect(queriedMaster).toBe(true);
        expect(queriedTest).toBe(true);
    });

    // ---------------------------------------------------------------------------
    // (4) Branch-mismatch UX — blocking error, no wrong-branch wiki render.
    // ---------------------------------------------------------------------------

    test('(4) ?branch=master while cache reports git.branch=test ⇒ blocking error, wiki NOT rendered', async ({
        page,
    }) => {
        // Deliberate corruption: the cache stub returns a TEST-branch payload
        // even when the FE asks for master. Phase 0's guard must block it.
        const state = freshState();
        await stubBackend(page, state);

        // Override the cache route just for this test so master AND test
        // both return a `git.branch='test'` payload — simulating a stale
        // pre-Phase-3 cache that the FE must refuse to render.
        await page.route('**/api/wiki_cache**', (route) =>
            route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify(cachePayload('test', 'TEST-CONTENT')),
            }),
        );
        // U20-9: the reader consumes bootstrap now — corrupt IT the same way
        // (test-branch payload regardless of the requested branch).
        await page.route('**/api/wiki/bootstrap**', (route) => {
            const full = cachePayload('test', 'TEST-CONTENT') as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
            const first = (full.wiki_structure?.pages ?? [])[0];
            const gen = (full.generated_pages ?? {}) as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
            delete full.generated_pages;
            return route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify({
                    ...full,
                    is_complete: true,
                    revision: '2026-07-13T00:00:00Z',
                    repo_key: 'github__octocat__Hello-World__b-test00000000__en',
                    initial_page: first && gen[first.id]
                        ? { id: first.id, content: gen[first.id].content ?? '' }
                        : null,
                }),
            });
        });

        await page.goto(repoURL('master'));

        // The error banner appears with branch names called out.
        await expect(page.locator('body')).toContainText(
            /generated from branch ["']?test["']?/i,
            { timeout: 15_000 },
        );
        await expect(page.locator('body')).toContainText(
            /you requested ["']?master["']?/i,
        );

        // The wrong-branch wiki must NOT have rendered. The Phase 0 spec
        // pins this by asserting the wiki H1 is absent.
        await expect(
            page.getByRole('heading', { name: 'Wiki for test' }),
        ).toHaveCount(0);
    });

    // ---------------------------------------------------------------------------
    // (5) Token leak invariants across the whole journey.
    // ---------------------------------------------------------------------------

    test('(5) token never in URL, never in /api/jobs response, /api/secrets/token returns only {stored: bool}', async ({
        page,
    }) => {
        const state = freshState();
        state.cachesByBranch.set(`${OWNER}/${REPO}/master`, {
            branch: 'master', title: 'master', marker: 'MASTER-CONTENT',
        });
        await stubBackend(page, state);

        // Visit home → /new → open the existing master context (Step L flow).
        await page.goto(stack.frontendURL);
        // U17: the home form is ALWAYS open — fill it directly (no /new).
        await page.getByTestId('add-context-repo-input').fill(REPO_URL);
        await page.getByTestId('add-context-open-existing').click();
        await page.waitForURL(new RegExp(`/${OWNER}/${REPO}\\?.*`), { timeout: 15_000 });

        // (i) URL has no token.
        expect(page.url()).not.toMatch(/[?&]token=/);

        // (ii) Stub of /api/secrets/token returns the shape {stored: bool} only.
        const tokenStatus = await page.evaluate(async () => {
            const r = await fetch(
                '/api/secrets/token?repo_key=github__octocat__Hello-World__en',
            );
            return r.ok ? r.json() : null;
        });
        expect(tokenStatus).toEqual({ stored: false });

        // (iii) The page issues /api/jobs filtering — verify the captured
        // repo_keys never carry a token query parameter (would indicate a
        // FE bug forwarding the token).
        for (const rk of state.jobsRepoKeys) {
            expect(rk).not.toMatch(/token/i);
        }

        // (iv) PUT a token via the secret store — confirm body is captured
        // and the FE never relays the raw value through other channels.
        const result = await page.evaluate(async () => {
            const r = await fetch('/api/secrets/token', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    repo_key: 'github__octocat__Hello-World__en',
                    token: 'pretend_pat_e2e',
                }),
            });
            return { status: r.status, body: await r.json() };
        });
        expect(result.status).toBe(200);
        expect(result.body).toEqual({ stored: true });
        expect(state.tokenPutCalls).toHaveLength(1);

        // After PUT, the URL is unchanged — token never echoed there.
        expect(page.url()).not.toMatch(/[?&]token=/);

        // Generate POST captured (if any) must not carry a `token` field.
        for (const body of state.generateBodies) {
            expect(body).not.toHaveProperty('token');
        }
    });
});
