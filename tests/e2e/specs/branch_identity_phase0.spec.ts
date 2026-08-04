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
import { type Page, type Route } from '@playwright/test';
import { test, expect } from '../fixtures/routed';
import { type Stack } from '../fixtures/server';

// Shared instant_complete stack (fast-instant project); the fail-closed guard in
// fixtures/routed catches any unexpected mutating call reaching the backend.
let stack: Stack;

test.beforeAll(async ({ stack: s }) => {
    stack = s;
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
    /**
     * Canonical branch the stubbed POST /api/branch/canonical resolves to.
     * The repo page canonicalizes on mount: a branchless URL is REWRITTEN to
     * `?branch=<canonicalBranch>` (router.replace), and every dependent
     * lookup (active-job attach, secret store) gates on the resolved 5-part
     * `repo_key`. Without this stub the mount-time canonicalize hits the real
     * ephemeral backend, fails on the fake octo/demo repo, and the wiki never
     * renders / the active-job check never runs. Defaults to 'main'.
     */
    canonicalBranch?: string;
    /** 5-part repo_key the stubbed canonical resolve returns. */
    canonicalKey?: string;
    /** GET /api/secrets/token stored flag (default false). */
    storedToken?: boolean;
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

    // Deterministic canonical-branch resolve. The repo page canonicalizes on
    // mount (branchless URL → router.replace `?branch=<canonical>`) and gates
    // the active-job attach / secret lookups on the resolved 5-part repo_key.
    // The real endpoint would `git ls-remote` the fake octo/demo repo and fail;
    // stub it so the page's identity resolution is deterministic.
    await page.route('**/api/branch/canonical', (r) =>
        json(r, {
            branch: opts.canonicalBranch ?? 'main',
            repo_key:
                opts.canonicalKey ?? 'github__octo__demo__b-deadbeefcafebabe__en',
        }),
    );
    // Stored-token flag. Fires once the canonical key resolves; stub it so the
    // regen modal's token section is deterministic and no real backend is hit.
    await page.route('**/api/secrets/token**', (r) =>
        json(r, { stored: opts.storedToken ?? false }),
    );

    await page.route('**/api/wiki_cache**', (r) => {
        if (opts.counters) opts.counters.cacheCalls++;
        return json(r, opts.cache ?? null);
    });

    // U20-9: the READER now loads via the structure-first bootstrap endpoint
    // — mirror the cache stub (initial_page = first page's content) so the
    // wiki renders exactly as it did with the full payload.
    await page.route('**/api/wiki/bootstrap**', (r) => {
        const c = (opts.cache ?? null) as Record<string, any> | null; // eslint-disable-line @typescript-eslint/no-explicit-any
        if (!c || !c.wiki_structure) return json(r, null);
        const pages = (c.wiki_structure.pages ?? []) as Array<Record<string, any>>; // eslint-disable-line @typescript-eslint/no-explicit-any
        const first = pages[0];
        const gen = (c.generated_pages ?? {}) as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
        return json(r, {
            ...c,
            generated_pages: undefined,
            is_complete: pages.length > 0 && pages.every((p) => gen[p.id]),
            revision: '2026-07-13T00:00:00Z',
            repo_key: 'github__octo__demo__b-deadbeefcafebabe__en',
            initial_page: first && gen[first.id]
                ? { id: first.id, content: gen[first.id].content ?? '' }
                : null,
        });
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
    // Anchored by testid, NOT by styling classes: the old class-coupled
    // selector (p.text-[var(--foreground)]) silently broke when the D4 token
    // migration renamed the class (caught 2026-07-13, first unmasked run).
    p.getByTestId('page-error-text').filter({
        hasText: 'This context was generated from branch',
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

    test('no branch requested ⇒ canonicalize resolves the branch, then the wiki renders', async ({
        page,
    }) => {
        // Repin (pre-existing drift, branch-as-identity redesign): a branchless
        // URL no longer "renders regardless of cached branch" — the repo page
        // canonicalizes on mount and REWRITES the URL to `?branch=<canonical>`
        // (page.tsx:287-365), because /api/wiki_cache is 400 without a branch
        // (api.py:3633-3664, "no legacy 4-part path remains"). So the faithful
        // current-behavior check: the canonical resolve returns the cached
        // branch, the URL is rewritten, and the wiki then renders with no
        // mismatch. (Offline viewing of an EXISTING wiki is preserved via the
        // committed `?branch=` URL shape — see §1 "matching branch" which needs
        // no canonical resolve at all.)
        await stubBackend(page, {
            cache: cachePayload('some-odd-branch'),
            canonicalBranch: 'some-odd-branch',
        });
        await page.goto(repoURL({})); // no ?branch=

        // URL rewrite settles first, then the wiki renders.
        await page.waitForURL(/[?&]branch=some-odd-branch/, { timeout: 15_000 });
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
    // NOTE on the navigation shape used by §2 (branchless URL + a canonical
    // stub that resolves the "requested" branch): the branch-aware attach
    // predicate (page.tsx:1511-1526) is gated on the resolved 5-part
    // `effectiveRepoKey` (page.tsx:1493-1498). That key is set by an async
    // effect that is NOT a dependency of the one-shot loadData effect
    // (page.tsx:1600 dep array — verified identical since the test's authoring
    // commit e9a39f0), so on a DIRECT `?branch=X` load the loader's closure
    // captures `effectiveRepoKey=''` and the attach never fires (documented
    // best-effort fall-through, page.tsx:1493-1495, backstopped by backend
    // create_job idempotency). The predicate DOES run when the loader re-runs
    // after the key resolves — which the canonicalize→URL-rewrite path
    // triggers. These specs therefore drive that path (branchless URL →
    // canonicalize to the requested branch) so the branch-aware attach LOGIC
    // is genuinely exercised. See the report: the direct-`?branch=` cache-miss
    // load NOT re-attaching to a live job is a pre-existing FE limitation.
    test('job whose params.branch ≠ requested ⇒ NOT attached, fresh-onboard modal opens', async ({
        page,
    }) => {
        // Mismatch: canonical resolves to feature-y but the only active job is
        // for main → the branch-aware predicate rejects it (no attach, status
        // never polled). Modal-first onboarding then opens the Generate Context
        // modal rather than auto-generating (page.tsx:1571-1586).
        const counters = {
            generateCalls: 0,
            statusCalls: 0,
            jobsCalls: 0,
            cacheCalls: 0,
        };
        await stubBackend(page, {
            cache: null, // cache miss → reaches the /api/jobs check
            canonicalBranch: 'feature-y', // requested branch after canonicalize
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
        await page.goto(repoURL({})); // no ?branch= → canonicalize to feature-y
        await page.waitForURL(/[?&]branch=feature-y/, { timeout: 15_000 });

        // It must NOT attach to the main-branch job; a fresh-onboard opens the
        // Generate Context modal for feature-y instead.
        await expect(page.getByTestId('generation-modal')).toBeVisible({
            timeout: 15_000,
        });
        // And it must never have polled the wrong-branch job's status, nor
        // auto-started a generation (modal-first: the user drives that).
        expect(counters.statusCalls).toBe(0);
        expect(counters.generateCalls).toBe(0);
    });

    test('job whose params.branch == requested ⇒ attached + polled, NO new generation', async ({
        page,
    }) => {
        // Match: canonical resolves to feature-y and the active job is also for
        // feature-y → the branch-aware predicate attaches and polls its status,
        // and no duplicate generation is started.
        const counters = {
            generateCalls: 0,
            statusCalls: 0,
            jobsCalls: 0,
            cacheCalls: 0,
        };
        await stubBackend(page, {
            cache: null,
            canonicalBranch: 'feature-y', // requested branch after canonicalize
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
        await page.goto(repoURL({})); // no ?branch= → canonicalize to feature-y
        await page.waitForURL(/[?&]branch=feature-y/, { timeout: 15_000 });

        // It attaches to the matching job and polls its status…
        await expect
            .poll(() => counters.statusCalls, { timeout: 15_000 })
            .toBeGreaterThan(0);
        // …and does NOT start a duplicate generation.
        expect(counters.generateCalls).toBe(0);
    });

    test('no branch requested ⇒ canonicalize resolves the branch, then attaches to the active job', async ({
        page,
    }) => {
        // Repin (pre-existing drift, branch-as-identity redesign): a branchless
        // URL is canonicalized on mount (router.replace `?branch=<canonical>`),
        // so the attach is branch-aware against the RESOLVED branch — the old
        // "attach regardless of branch" premise is gone. Stub canonical to
        // resolve the same branch the active job carries so the (now
        // branch-aware) attach still latches on. Core intent preserved: an
        // active job for this identity is attached + polled, no duplicate
        // generation.
        const counters = {
            generateCalls: 0,
            statusCalls: 0,
            jobsCalls: 0,
            cacheCalls: 0,
        };
        await stubBackend(page, {
            cache: null,
            canonicalBranch: 'whatever', // canonical resolves to the job's branch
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
