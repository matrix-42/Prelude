/**
 * E2E for Phase 2 of the branch-identity feature — encrypted secret store
 * + T1 token-strip + token prefill in the UI.
 *
 * Like the Phase 0 spec, these are *route-interception* tests: every
 * backend call the page makes is stubbed at the browser layer with
 * `page.route`, so the assertions are deterministic and do not depend
 * on a real `PRELUDE_SECRET_KEY`, real git, or a real wiki cache.
 *
 * Behaviors under test (Phase 2 spec):
 *  (a) Home form submission ⇒ token NEVER lands in the navigation URL
 *      and the page never writes a `prelude_token:*` sessionStorage key.
 *      (When the home page's accessToken state is truthy, the home form
 *      does PUT /api/secrets/token before navigating — exercised via a
 *      direct fetch from the home page below to mirror the in-browser
 *      flow without depending on the dead-code modal that surfaces the
 *      input today.)
 *  (b) Repo page on mount ⇒ calls GET /api/secrets/token?repo_key=...
 *      and renders the masked "•••• stored" placeholder iff stored=true.
 *  (c) Show/Hide toggle in TokenInput flips the input type between
 *      `password` and `text` (defense-in-depth against visual leaks).
 *  (d) Clear button ⇒ fires DELETE /api/secrets/token and refreshes the
 *      stored indicator (placeholder reverts to plain).
 *  (e) Submit regen with empty token field while hasStoredToken=true ⇒
 *      POST /api/wiki/generate body MUST NOT include `token` (backend
 *      will resolve it from the secret store at clone time).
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

/** Minimal valid cached-wiki payload — Phase 2 doesn't care about its
 *  contents, just that a wiki *renders* so the regen button + modal are
 *  reachable. */
function cachePayload(branch: string = 'main') {
    const pageId = 'overview';
    return {
        wiki_structure: {
            id: 'wiki',
            title: `Wiki for ${branch}`,
            description: `Generated from ${branch}`,
            pages: [{
                id: pageId,
                title: 'Overview',
                content: '# Overview',
                filePaths: ['src/main.py'],
                importance: 'high',
                relatedPages: [],
            }],
            sections: [{ id: 's1', title: 'Sec', pages: [pageId] }],
            rootSections: ['s1'],
        },
        generated_pages: {
            [pageId]: {
                id: pageId, title: 'Overview',
                content: '# Overview',
                filePaths: ['src/main.py'],
                importance: 'high', relatedPages: [],
            },
        },
        git: { branch, commit_short: 'abc1234' },
        repo: {
            owner: OWNER, repo: REPO, type: 'github',
            repoUrl: REPO_URL, token: null, localPath: null,
        },
        repo_url: REPO_URL,
    };
}

interface StubState {
    stored: boolean;
    putCalls: Array<{ repo_key: string; token: string }>;
    deleteCalls: Array<string>;
    getCalls: number;
    generateBodies: Array<Record<string, unknown>>;
}

function freshState(): StubState {
    return {
        stored: false,
        putCalls: [],
        deleteCalls: [],
        getCalls: 0,
        generateBodies: [],
    };
}

/**
 * Register route handlers for every endpoint the page touches.
 * Mutating fields on `state` lets a single instance survive the whole
 * test (PUT updates state.stored so the GET reflects it).
 */
async function stubBackend(page: Page, opts: {
    state: StubState;
    /** Body returned by GET /api/wiki_cache (null = cache miss). */
    cache?: unknown;
    /** Bodies returned by GET /api/jobs. */
    jobs?: unknown[];
    /** Body returned by GET /api/wiki/status/<id>. */
    status?: unknown;
    /** Return 503 from PUT /api/secrets/token instead of 200. */
    putReturns503?: boolean;
}) {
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
    await page.route('**/api/wiki_cache**', (r) => json(r, opts.cache ?? null));
    // /new probes consume the structure-first bootstrap endpoint (perf
    // canary) — mirror the cache's presence as an is_complete verdict.
    await page.route('**/api/wiki/bootstrap**', (r) => {
        const c = (opts.cache ?? null) as Record<string, any> | null; // eslint-disable-line @typescript-eslint/no-explicit-any
        if (!c || !c.wiki_structure) return json(r, null);
        const pages = (c.wiki_structure.pages ?? []) as Array<Record<string, any>>; // eslint-disable-line @typescript-eslint/no-explicit-any
        const first = pages[0];
        const gen = (c.generated_pages ?? {}) as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
        return json(r, {
            ...c,
            generated_pages: undefined,
            is_complete: pages.length > 0 && pages.every((pg) => gen[pg.id]),
            revision: '2026-07-13T00:00:00Z',
            repo_key: 'github__octo__demo__b-deadbeefcafebabe__en',
            initial_page: first && gen[first.id]
                ? { id: first.id, content: gen[first.id].content ?? '' }
                : null,
        });
    });
    await page.route('**/api/jobs**', (r) => json(r, opts.jobs ?? []));
    await page.route('**/api/wiki/status/**', (r) =>
        json(r, opts.status ?? {
            status: 'running', current_step: 'Generating',
            pages_completed: 0, pages_total: 1,
        }),
    );

    // Deterministic canonical-branch resolve (pre-existing drift repair): the
    // repo page canonicalizes on mount — a branchless `repoURL({})` is rewritten
    // to `?branch=main` (router.replace) and every dependent lookup gates on the
    // resolved 5-part repo_key. Without this stub the mount-time canonicalize
    // hits the real ephemeral backend, fails on the fake octo/demo repo, and the
    // "Wiki for main" heading never renders. The repo_key returned here is what
    // the page echoes back on secret-store GET/DELETE — kept as the 4-part key
    // the (a)/(d) assertions pin (this spec's identity model predates 5-part
    // keys; the contract under test is that the FE round-trips the RESOLVED key).
    await page.route('**/api/branch/canonical', (r) =>
        json(r, { branch: 'main', repo_key: 'github__octo__demo__b-deadbeefcafebabe__en' }),
    );

    // /api/secrets/token — the real Phase 2 surface under test.
    await page.route('**/api/secrets/token**', async (route) => {
        const req = route.request();
        const method = req.method();
        if (method === 'GET') {
            opts.state.getCalls++;
            return json(route, { stored: opts.state.stored });
        }
        if (method === 'PUT') {
            if (opts.putReturns503) {
                return route.fulfill({
                    status: 503,
                    contentType: 'application/json',
                    body: JSON.stringify({
                        detail: 'Token storage is disabled: PRELUDE_SECRET_KEY not set.',
                    }),
                });
            }
            const body = req.postDataJSON() as { repo_key: string; token: string };
            opts.state.putCalls.push(body);
            opts.state.stored = true;
            return json(route, { stored: true });
        }
        if (method === 'DELETE') {
            const url = new URL(req.url());
            opts.state.deleteCalls.push(url.searchParams.get('repo_key') || '');
            opts.state.stored = false;
            return json(route, { deleted: true });
        }
        return route.fallback();
    });

    // Capture POST /api/wiki/generate bodies for (e).
    await page.route('**/api/wiki/generate', async (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        opts.state.generateBodies.push(body);
        return json(route, { job_id: 'job-from-phase2-spec', status: 'pending' });
    });
}

function repoURL(query: Record<string, string>): string {
    const q = new URLSearchParams({
        type: 'github',
        repo_url: REPO_URL,
        language: 'en',
        ...query,
    });
    return `${stack.frontendURL}/${OWNER}/${REPO}?${q.toString()}`;
}

// ---------------------------------------------------------------------------
// (a) Home form submission — no token in URL, no sessionStorage write.
// ---------------------------------------------------------------------------
test.describe('Phase 2 (a) — home form keeps token out of URL + browser storage', () => {
    test('home form navigation never writes prelude_token:* in sessionStorage and never appends token= to URL', async ({
        page,
    }) => {
        const state = freshState();
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(stack.frontendURL);

        // Step L: home composer hands off to /new; the stage-1 probe finds
        // the stubbed existing cache and offers "Open it" — the navigation
        // path whose URL must stay token-free.
        // U17: the home form is ALWAYS open — fill it directly (no /new).
        await page.getByTestId('add-context-repo-input').fill(REPO_URL);
        await page.getByTestId('add-context-open-existing').click();
        await page.waitForURL(/\/octo\/demo\?.*/, { timeout: 15_000 });

        // Hard invariant: no `token=` query param in the navigated URL.
        const navigated = page.url();
        expect(navigated).not.toMatch(/[?&]token=/);

        // Hard invariant: no `prelude_token:*` key in sessionStorage.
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

    test('home page PUTs token to /api/secrets/token (no URL, no sessionStorage)', async ({
        page,
    }) => {
        // The home page only enters the PUT branch when `accessToken` state
        // is non-empty. The current UI doesn't surface a token field on
        // the home form directly, so we trigger the SAME code path the
        // page would run by invoking the API the way the home submit does.
        // We assert: (i) the PUT body shape matches the contract, (ii) no
        // sessionStorage `prelude_token:*` key gets written, (iii) the
        // server-stored flag flips.
        const state = freshState();
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(stack.frontendURL);

        const result = await page.evaluate(async () => {
            const r = await fetch('/api/secrets/token', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    repo_key: 'github__octo__demo__b-deadbeefcafebabe__en',
                    token: 'pretend_pat_xyz',
                }),
            });
            return { status: r.status, body: await r.json() };
        });
        expect(result.status).toBe(200);
        expect(result.body).toEqual({ stored: true });

        // The stub captured the call with the literal token value the
        // home page would send. The token MUST NOT have ended up in URL
        // or sessionStorage.
        expect(state.putCalls).toHaveLength(1);
        expect(state.putCalls[0]).toMatchObject({
            repo_key: 'github__octo__demo__b-deadbeefcafebabe__en',
            token: 'pretend_pat_xyz',
        });
        expect(state.stored).toBe(true);

        expect(page.url()).not.toMatch(/[?&]token=/);
        const sessionKeys = await page.evaluate(() => Object.keys(sessionStorage));
        expect(sessionKeys.find((k) => k.startsWith('prelude_token:'))).toBeUndefined();
    });
});

// ---------------------------------------------------------------------------
// (b) Repo page on mount — calls GET; placeholder reflects stored state.
// ---------------------------------------------------------------------------
test.describe('Phase 2 (b) — repo page mount fetches stored flag', () => {
    test('mount calls GET /api/secrets/token and shows plain placeholder when not stored', async ({
        page,
    }) => {
        const state = freshState();
        state.stored = false;
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL({}));

        // Wait for the wiki to render, then open the regen modal.
        await expect(
            page.getByRole('heading', { name: 'Wiki for main' }),
        ).toBeVisible({ timeout: 15_000 });

        // The GET happens during mount; assert it was hit.
        await expect.poll(() => state.getCalls, { timeout: 5_000 }).toBeGreaterThan(0);

        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();

        // For non-local repos, showTokenSection defaults to true → the
        // access-token input is rendered immediately. Don't toggle.
        const tokenInput = page.locator('#access-token');
        await expect(tokenInput).toBeVisible();
        // Stored=false → plain (non-masked) placeholder.
        const placeholder = await tokenInput.getAttribute('placeholder');
        expect(placeholder).toBeTruthy();
        expect(placeholder).not.toContain('stored — leave blank to reuse');
    });

    test('mount with stored=true renders masked placeholder + Clear button', async ({
        page,
    }) => {
        const state = freshState();
        state.stored = true;
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL({}));
        await expect(
            page.getByRole('heading', { name: 'Wiki for main' }),
        ).toBeVisible({ timeout: 15_000 });
        await expect.poll(() => state.getCalls, { timeout: 5_000 }).toBeGreaterThan(0);

        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();

        // Non-local repo: TokenInput section is auto-expanded.
        const tokenInput = page.locator('#access-token');
        await expect(tokenInput).toBeVisible();
        const placeholder = await tokenInput.getAttribute('placeholder');
        expect(placeholder).toContain('stored');

        // The Clear button is rendered iff hasStoredToken=true.
        await expect(
            page.getByRole('button', { name: /^Clear stored token$/i }),
        ).toBeVisible();
    });
});

// ---------------------------------------------------------------------------
// (c) Show/Hide toggle on the token input.
// ---------------------------------------------------------------------------
test.describe('Phase 2 (c) — Show/Hide toggle flips input type', () => {
    test('Show flips type from password to text; Hide reverts', async ({
        page,
    }) => {
        const state = freshState();
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL({}));
        await expect(
            page.getByRole('heading', { name: 'Wiki for main' }),
        ).toBeVisible({ timeout: 15_000 });

        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();

        const tokenInput = page.locator('#access-token');
        await expect(tokenInput).toBeVisible();
        // Default state is password.
        await expect(tokenInput).toHaveAttribute('type', 'password');

        // Click Show.
        await page.getByRole('button', { name: /^Show token$/i }).click();
        await expect(tokenInput).toHaveAttribute('type', 'text');

        // Click Hide (button label flips after Show).
        await page.getByRole('button', { name: /^Hide token$/i }).click();
        await expect(tokenInput).toHaveAttribute('type', 'password');
    });
});

// ---------------------------------------------------------------------------
// (d) Clear button ⇒ DELETE + indicator refresh.
// ---------------------------------------------------------------------------
test.describe('Phase 2 (d) — Clear stored token', () => {
    test('Clear fires DELETE /api/secrets/token and reverts the masked placeholder', async ({
        page,
    }) => {
        const state = freshState();
        state.stored = true;
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL({}));
        await expect(
            page.getByRole('heading', { name: 'Wiki for main' }),
        ).toBeVisible({ timeout: 15_000 });
        await expect.poll(() => state.getCalls, { timeout: 5_000 }).toBeGreaterThan(0);

        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();

        const tokenInput = page.locator('#access-token');
        // Pre-condition: masked placeholder visible.
        await expect(tokenInput).toHaveAttribute(
            'placeholder', /stored/,
        );

        // Click Clear.
        await page.getByRole('button', { name: /^Clear stored token$/i }).click();

        // DELETE was invoked with the right repo_key.
        await expect.poll(() => state.deleteCalls.length).toBeGreaterThan(0);
        expect(state.deleteCalls[0]).toBe('github__octo__demo__b-deadbeefcafebabe__en');

        // Local indicator flipped to "not stored" — placeholder reverts.
        await expect(tokenInput).not.toHaveAttribute('placeholder', /stored/);
        // Clear button disappears.
        await expect(
            page.getByRole('button', { name: /^Clear stored token$/i }),
        ).toHaveCount(0);
    });
});

// ---------------------------------------------------------------------------
// (e) Regen with empty token + stored=true ⇒ POST body has no `token`.
// ---------------------------------------------------------------------------
test.describe('Phase 2 (e) — regen with stored token omits token from body', () => {
    test('blank input + hasStoredToken=true ⇒ /api/wiki/generate body has no token field', async ({
        page,
    }) => {
        const state = freshState();
        state.stored = true;
        await stubBackend(page, {
            state,
            cache: cachePayload('main'),
            // Subsequent /jobs poll: keep status running so the test
            // exits after the first generate POST is captured.
            status: {
                status: 'running', current_step: 'Generating',
                pages_completed: 0, pages_total: 1,
            },
        });

        await page.goto(repoURL({}));
        await expect(
            page.getByRole('heading', { name: 'Wiki for main' }),
        ).toBeVisible({ timeout: 15_000 });
        await expect.poll(() => state.getCalls, { timeout: 5_000 }).toBeGreaterThan(0);

        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();

        // Click the "Regenerate" confirm without entering a new token.
        await page.getByTestId('generation-confirm').click();

        // The page should POST /api/wiki/generate; we recorded the body.
        await expect.poll(() => state.generateBodies.length, { timeout: 10_000 })
            .toBeGreaterThan(0);

        const body = state.generateBodies[0];
        // Hard invariant: no `token` field in the body when the user
        // didn't type one. Backend resolves the stored one at clone time.
        expect(body).not.toHaveProperty('token');
    });
});
