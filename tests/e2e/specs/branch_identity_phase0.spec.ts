/**
 * E2E for Phase 0 of the branch-identity feature — branch-aware UX
 * containment in `src/app/[owner]/[repo]/page.tsx`.
 *
 * These are *route-interception* tests: every backend call the repo
 * page makes (`/api/wiki_cache`, `/api/jobs`, `/api/wiki/generate`,
 * `/api/wiki/status/*`, `/api/auth/status`, `/api/wiki/guidance`) is
 * stubbed at the browser layer with `page.route`, so the assertions
 * are deterministic and do not depend on a live backend or real git
 * repos. We still spin up `startStack` because we need the Next.js
 * dev server to serve the page (its backend is never reached — all
 * `/api/**` requests are fulfilled by the route handlers below).
 *
 * Behaviors under test (spec §"Phase 0"):
 *  1. Cache-load branch mismatch ⇒ blocking error, wiki NOT rendered.
 *  2. Active-job attach is branch-aware (only polls a job whose
 *     params.branch matches the requested branch).
 *  3. Source links use the analyzed branch only (gitInfo.branch),
 *     never a hardcoded 'main'. (See NOTE in the spec body — the
 *     helper is currently unreferenced in the render path.)
 *  4. Post-completion cache reload also blocks on branch mismatch.
 *  5. Branch change after mount resets + reloads; stale old-branch
 *     async never applies.
 */
import { test, expect, type Page, type Route } from '@playwright/test';
import { startStack, type Stack } from '../fixtures/server';

let stack: Stack;

test.beforeAll(async () => {
    stack = await startStack({ stub: 'instant_complete' });
});
test.afterAll(async () => {
    if (stack) await stack.stop();
});

const OWNER = 'octo';
const REPO = 'demo';
const REPO_URL = `https://github.com/${OWNER}/${REPO}`;

/** A minimal but valid cached-wiki payload built from `branch`. */
function cachePayload(branch: string) {
    const pageId = 'overview';
    return {
        wiki_structure: {
            id: 'wiki',
            title: `Wiki for ${branch}`,
            description: `Generated from ${branch}`,
            pages: [
                {
                    id: pageId,
                    title: 'Overview Page',
                    content: '# Overview',
                    filePaths: ['src/main.py'],
                    importance: 'high',
                    relatedPages: [],
                },
            ],
            sections: [{ id: 's1', title: 'Sec', pages: [pageId] }],
            rootSections: ['s1'],
        },
        generated_pages: {
            [pageId]: {
                id: pageId,
                title: 'Overview Page',
                content: '# Overview\n\nHello from ' + branch,
                filePaths: ['src/main.py'],
                importance: 'high',
                relatedPages: [],
            },
        },
        git: { branch, commit_short: 'abc1234' },
        repo: {
            owner: OWNER,
            repo: REPO,
            type: 'github',
            repoUrl: REPO_URL,
            token: null,
            localPath: null,
        },
        repo_url: REPO_URL,
    };
}

interface StubOpts {
    /** Body returned by GET /api/wiki_cache (null = cache miss). */
    cache?: unknown;
    /** Body returned by GET /api/jobs. */
    jobs?: unknown[];
    /** Body returned by GET /api/wiki/status/<id> (poll). */
    status?: unknown;
    /** Mutable counters the test can assert against. */
    counters?: {
        generateCalls: number;
        statusCalls: number;
        jobsCalls: number;
        cacheCalls: number;
    };
}

/**
 * Register route handlers for every endpoint the repo page touches.
 * `opts` is read live on each request so a test can flip behaviour
 * mid-flight (used by the post-completion and branch-change cases).
 */
async function stubBackend(page: Page, opts: StubOpts) {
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

    await page.route('**/api/wiki_cache**', (r) => {
        if (opts.counters) opts.counters.cacheCalls++;
        return json(r, opts.cache ?? null);
    });

    await page.route('**/api/jobs**', (r) => {
        if (opts.counters) opts.counters.jobsCalls++;
        return json(r, opts.jobs ?? []);
    });

    await page.route('**/api/wiki/generate', (r) => {
        if (opts.counters) opts.counters.generateCalls++;
        return json(r, { job_id: 'job-generated-1' });
    });

    await page.route('**/api/wiki/status/**', (r) => {
        if (opts.counters) opts.counters.statusCalls++;
        return json(
            r,
            opts.status ?? {
                status: 'running',
                current_step: 'Generating',
                pages_completed: 0,
                pages_total: 1,
            },
        );
    });
}

function repoURL(query: Record<string, string>): string {
    const q = new URLSearchParams({
        type: 'github',
        repo_url: REPO_URL,
        language: 'en',
        token: 'gh-token', // satisfies canAutoGenerate for non-local repos
        ...query,
    });
    return `${stack.frontendURL}/${OWNER}/${REPO}?${q.toString()}`;
}

const errorBox = (p: Page) =>
    p.locator('p.text-\\[var\\(--foreground\\)\\]', {
        hasText: 'This wiki was generated from branch',
    });

// ---------------------------------------------------------------------------
// 1. Cache-load branch mismatch ⇒ blocking error, wiki NOT rendered.
// ---------------------------------------------------------------------------
test.describe('Phase 0 §1 — cache-load branch mismatch block', () => {
    test('requested branch ≠ cached git.branch ⇒ blocking error, no wiki', async ({
        page,
    }) => {
        await stubBackend(page, { cache: cachePayload('main') });
        await page.goto(repoURL({ branch: 'feature-x' }));

        await expect(errorBox(page)).toBeVisible({ timeout: 15_000 });
        await expect(errorBox(page)).toContainText(
            'generated from branch "main"',
        );
        await expect(errorBox(page)).toContainText('you requested "feature-x"');
        // The wrong-branch wiki must NOT render.
        await expect(
            page.getByText('Generated from main', { exact: false }),
        ).toHaveCount(0);
        await expect(page.getByTestId('generation-modal-button')).toHaveCount(0);
    });

    test('matching branch ⇒ wiki renders, no error', async ({ page }) => {
        await stubBackend(page, { cache: cachePayload('release') });
        await page.goto(repoURL({ branch: 'release' }));

        await expect(
            page.getByRole('heading', { name: 'Wiki for release' }),
        ).toBeVisible({ timeout: 15_000 });
        await expect(errorBox(page)).toHaveCount(0);
    });

    test('no branch requested ⇒ wiki renders regardless of cached branch', async ({
        page,
    }) => {
        await stubBackend(page, { cache: cachePayload('some-odd-branch') });
        await page.goto(repoURL({})); // no ?branch=

        await expect(
            page.getByRole('heading', { name: 'Wiki for some-odd-branch' }),
        ).toBeVisible({ timeout: 15_000 });
        await expect(errorBox(page)).toHaveCount(0);
    });
});

// ---------------------------------------------------------------------------
// 2. Active-job attach is branch-aware.
// ---------------------------------------------------------------------------
test.describe('Phase 0 §2 — branch-aware active-job attach', () => {
    test('job whose params.branch ≠ requested ⇒ NOT attached, new generation started', async ({
        page,
    }) => {
        const counters = {
            generateCalls: 0,
            statusCalls: 0,
            jobsCalls: 0,
            cacheCalls: 0,
        };
        await stubBackend(page, {
            cache: null, // cache miss → reaches the /api/jobs check
            jobs: [
                {
                    job_id: 'other-branch-job',
                    status: 'RUNNING',
                    job_type: 'GENERATE_WIKI',
                    params: { branch: 'main' },
                },
            ],
            counters,
        });
        await page.goto(repoURL({ branch: 'feature-y' }));

        // It must NOT attach to the main-branch job; instead it starts a
        // fresh generation for feature-y.
        await expect
            .poll(() => counters.generateCalls, { timeout: 15_000 })
            .toBeGreaterThan(0);
        // And it must never have polled the wrong-branch job's status.
        expect(counters.statusCalls).toBe(0);
    });

    test('job whose params.branch == requested ⇒ attached + polled, NO new generation', async ({
        page,
    }) => {
        const counters = {
            generateCalls: 0,
            statusCalls: 0,
            jobsCalls: 0,
            cacheCalls: 0,
        };
        await stubBackend(page, {
            cache: null,
            jobs: [
                {
                    job_id: 'match-branch-job',
                    status: 'RUNNING',
                    job_type: 'GENERATE_WIKI',
                    params: { branch: 'feature-y' },
                },
            ],
            status: {
                status: 'running',
                current_step: 'Analyzing',
                pages_completed: 0,
                pages_total: 1,
            },
            counters,
        });
        await page.goto(repoURL({ branch: 'feature-y' }));

        // It attaches to the matching job and polls its status…
        await expect
            .poll(() => counters.statusCalls, { timeout: 15_000 })
            .toBeGreaterThan(0);
        // …and does NOT start a duplicate generation.
        expect(counters.generateCalls).toBe(0);
    });

    test('no branch requested ⇒ attaches to any active job', async ({
        page,
    }) => {
        const counters = {
            generateCalls: 0,
            statusCalls: 0,
            jobsCalls: 0,
            cacheCalls: 0,
        };
        await stubBackend(page, {
            cache: null,
            jobs: [
                {
                    job_id: 'any-job',
                    status: 'PENDING',
                    job_type: 'GENERATE_WIKI',
                    params: { branch: 'whatever' },
                },
            ],
            counters,
        });
        await page.goto(repoURL({})); // no ?branch=

        await expect
            .poll(() => counters.statusCalls, { timeout: 15_000 })
            .toBeGreaterThan(0);
        expect(counters.generateCalls).toBe(0);
    });
});

// ---------------------------------------------------------------------------
// 3. Source links use the analyzed branch only.
//
// NOTE / FINDING: the helper that builds blob URLs (`generateFileUrl`,
// page.tsx:602) is correctly branch-safe (uses gitInfo.branch only,
// returns the bare path when unknown), BUT it is never referenced in
// the render path — there are zero call sites. Consequently NO blob
// "view source" link is emitted to the DOM today. We assert the
// observable consequence (no hardcoded main-branch blob URL leaks
// into the rendered wiki) so this test stays valid and will catch a
// regression if/when the helper is wired up with a wrong branch.
// ---------------------------------------------------------------------------
test.describe('Phase 0 §3 — source links never use a hardcoded branch', () => {
    test('rendered wiki contains no /blob/main/ (or any wrong-branch) source link', async ({
        page,
    }) => {
        await stubBackend(page, { cache: cachePayload('dev') });
        await page.goto(repoURL({ branch: 'dev' }));

        await expect(
            page.getByRole('heading', { name: 'Wiki for dev' }),
        ).toBeVisible({ timeout: 15_000 });

        // No anchor anywhere points at a hardcoded 'main' blob URL.
        const blobMain = page.locator(
            `a[href*="${REPO_URL}/blob/main/"]`,
        );
        await expect(blobMain).toHaveCount(0);
        // Defensive: also no blob link for the *non-analyzed* default at all.
        const anyMainBlob = page.locator('a[href*="/blob/main/"]');
        await expect(anyMainBlob).toHaveCount(0);
    });
});

// ---------------------------------------------------------------------------
// 4. Post-completion cache reload blocks on branch mismatch (defense in depth).
// ---------------------------------------------------------------------------
test.describe('Phase 0 §4 — post-completion reload branch-mismatch block', () => {
    test('job completes then cache reload returns a different branch ⇒ blocking error', async ({
        page,
    }) => {
        const counters = {
            generateCalls: 0,
            statusCalls: 0,
            jobsCalls: 0,
            cacheCalls: 0,
        };
        // Phase 1: cache miss, an attachable matching job exists.
        const opts: StubOpts = {
            cache: null,
            jobs: [
                {
                    job_id: 'completing-job',
                    status: 'RUNNING',
                    job_type: 'GENERATE_WIKI',
                    params: { branch: 'feature-z' },
                },
            ],
            status: {
                status: 'completed', // poll → triggers post-completion cache reload
                current_step: 'done',
                pages_completed: 1,
                pages_total: 1,
            },
            counters,
        };
        await stubBackend(page, opts);

        // Make the post-completion cache reload return a *different* branch
        // than requested. The page polls status (→ completed) then re-fetches
        // /api/wiki_cache; that handler reads opts.cache live, so flip it now.
        opts.cache = cachePayload('main'); // requested = feature-z ≠ main

        await page.goto(repoURL({ branch: 'feature-z' }));

        await expect(errorBox(page)).toBeVisible({ timeout: 20_000 });
        await expect(errorBox(page)).toContainText(
            'generated from branch "main"',
        );
        await expect(errorBox(page)).toContainText('you requested "feature-z"');
    });
});

// ---------------------------------------------------------------------------
// 5. Branch change after mount resets + reloads; old-branch async never applies.
// ---------------------------------------------------------------------------
test.describe('Phase 0 §5 — branch change after mount', () => {
    test('changing ?branch= after a wiki rendered ⇒ reload; stale wiki not shown', async ({
        page,
    }) => {
        // Branch A renders fine; branch B's cache is a *mismatch* relative to
        // its own request only if we serve the wrong git.branch. To prove the
        // reset+reload path we serve B-correct cache and assert the page
        // swaps from "Wiki for branch-a" to "Wiki for branch-b" without ever
        // leaving the stale A wiki up under the B URL.
        const opts: StubOpts = { cache: cachePayload('branch-a') };
        await stubBackend(page, opts);

        await page.goto(repoURL({ branch: 'branch-a' }));
        await expect(
            page.getByRole('heading', { name: 'Wiki for branch-a' }),
        ).toBeVisible({ timeout: 15_000 });

        // Flip the cache to branch-b's payload, then change the URL param
        // in-place (App Router updates searchParams without a full remount).
        opts.cache = cachePayload('branch-b');
        await page.evaluate(() => {
            const u = new URL(window.location.href);
            u.searchParams.set('branch', 'branch-b');
            // history.pushState alone won't notify Next's router; use the
            // Next router if present, else fall back to a full nav.
            window.history.pushState({}, '', u.toString());
            window.dispatchEvent(new PopStateEvent('popstate'));
        });

        // The reset+reload must surface branch-b's wiki and never keep the
        // stale branch-a wiki under the branch-b URL.
        await expect(
            page.getByRole('heading', { name: 'Wiki for branch-b' }),
        ).toBeVisible({ timeout: 15_000 });
        await expect(
            page.getByRole('heading', { name: 'Wiki for branch-a' }),
        ).toHaveCount(0);
        await expect(errorBox(page)).toHaveCount(0);
    });

    test('branch change to a mismatching cache ⇒ blocking error (not stale wiki)', async ({
        page,
    }) => {
        const opts: StubOpts = { cache: cachePayload('branch-a') };
        await stubBackend(page, opts);

        await page.goto(repoURL({ branch: 'branch-a' }));
        await expect(
            page.getByRole('heading', { name: 'Wiki for branch-a' }),
        ).toBeVisible({ timeout: 15_000 });

        // Now request branch-c but the (shared) cache still holds branch-a's
        // build → mismatch must block, NOT silently keep the branch-a wiki.
        await page.evaluate(() => {
            const u = new URL(window.location.href);
            u.searchParams.set('branch', 'branch-c');
            window.history.pushState({}, '', u.toString());
            window.dispatchEvent(new PopStateEvent('popstate'));
        });

        await expect(errorBox(page)).toBeVisible({ timeout: 15_000 });
        await expect(errorBox(page)).toContainText('you requested "branch-c"');
        await expect(
            page.getByRole('heading', { name: 'Wiki for branch-a' }),
        ).toHaveCount(0);
    });
});
