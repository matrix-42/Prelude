/**
 * E2E for the token-expiry UI (docs/TOKEN_EXPIRY_DESIGN.md).
 *
 * Route-interception pattern (same as branch_identity_phase2.spec.ts /
 * guidance_regression.spec.ts): every backend call the page makes is
 * stubbed at the browser layer with `page.route`, so assertions are
 * deterministic and independent of real git / secret-store / probe state.
 *
 * Behaviors under test:
 *  (a) D5 — the standalone Save-token section (token-save-section) renders
 *      in the repo page's GenerationModal once the canonical 5-part key
 *      resolves; the HOME page (fresh onboarding flow up to navigation)
 *      never renders it anywhere (its only writer, the dead
 *      ConfigurationModal, was deleted).
 *  (b) D12 + banner — GET /api/secrets/token with state 'expiring' shows
 *      the amber token-expiry-banner; its Update button opens the
 *      generation modal with the save-token section visible. State
 *      'auth_failing' shows the red auth-failing wording instead.
 *  (c) Save-token flow — typing into #access-token and clicking
 *      token-save-button PUTs {repo_key, token, apply_to_siblings}; the
 *      queued-update message renders and the input clears. With siblings
 *      in the GET stub the disclosure checkbox renders; unticking it
 *      flips apply_to_siblings to false.
 *  (d) D11 — a FAILED job whose error is the stale_update AUTH message
 *      renders that message in the JobDetailDrawer.
 */
import { type Page, type Route } from '@playwright/test';
import { test, expect } from '../fixtures/routed';
import { type Stack } from '../fixtures/server';

// Shared instant_complete stack (fast-instant project). Every backend call this
// spec asserts on is stubbed in-browser; the fail-closed guard in fixtures/routed
// catches any unexpected mutating call reaching the shared backend.
let stack: Stack;

test.beforeAll(async ({ stack: s }) => {
    stack = s;
});

const OWNER = 'octo';
const REPO = 'demo';
const REPO_URL = `https://github.com/${OWNER}/${REPO}`;
const REPO_KEY = 'github__octo__demo__b-e2e0000000000001__en';

/** The exact job error emitted by stale_update on an AUTH pull with
 *  HEAD == baseline (danger zone D11 — must surface verbatim in the UI). */
const AUTH_JOB_ERROR =
    'git authentication/permission failed — the stored token is likely ' +
    'expired or revoked. Update the token on the repo page (baseline still ' +
    'deadbeef; refusing to report a false up-to-date).';

/** Minimal valid cached-wiki payload so the repo page renders a wiki and
 *  the regen modal is reachable (same shape as the phase2 spec). */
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

/** GET /api/secrets/token response — the token-expiry superset shape. */
interface TokenGetBody {
    stored: boolean;
    siblings: string[];
    expires_at: string | null;
    verified_at: string | null;
    probe_error: string | null;
    days_left: number | null;
    auth_fail_count: number;
    state: 'ok' | 'expiring' | 'expired' | 'auth_failing' | 'unknown';
}

function tokenBody(overrides: Partial<TokenGetBody> = {}): TokenGetBody {
    return {
        stored: false,
        siblings: [],
        expires_at: null,
        verified_at: null,
        probe_error: null,
        days_left: null,
        auth_fail_count: 0,
        state: 'unknown',
        ...overrides,
    };
}

interface StubState {
    tokenGet: TokenGetBody;
    putBodies: Array<Record<string, unknown>>;
    /** Body the PUT responds with (merged over a sane default). */
    putResponse: Record<string, unknown>;
}

function freshState(tokenGet: TokenGetBody): StubState {
    return {
        tokenGet,
        putBodies: [],
        putResponse: {
            ...tokenBody({ stored: true, state: 'ok' }),
            recovery_status: 'created',
            recovery_job_id: 'j1',
            sibling_recovery: [],
        },
    };
}

/** Stub every endpoint the home + repo pages touch for these flows. */
async function stubBackend(page: Page, opts: {
    state: StubState;
    /** Body returned by GET /api/wiki_cache (null = cache miss). */
    cache?: unknown;
}) {
    const json = (route: Route, body: unknown, status = 200) =>
        route.fulfill({
            status,
            contentType: 'application/json',
            body: JSON.stringify(body ?? null),
        });

    await page.route('**/api/auth/status', (r) => json(r, { auth_required: false }));
    await page.route('**/api/wiki_cache**', (r) => json(r, opts.cache ?? null));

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
            repo_key: REPO_KEY,
            initial_page: first && gen[first.id]
                ? { id: first.id, content: gen[first.id].content ?? '' }
                : null,
        });
    });

    await page.route('**/api/jobs**', (r) => json(r, []));
    await page.route('**/api/wiki/status/**', (r) =>
        json(r, {
            status: 'running', current_step: 'Generating',
            pages_completed: 0, pages_total: 1,
        }),
    );
    await page.route('**/api/wiki/guidance**', (r) =>
        json(r, { text: '', exists: false, path: null }),
    );
    // Deterministic canonical-branch resolve (the real endpoint would try
    // git ls-remote against a nonexistent repo).
    await page.route('**/api/branch/canonical', (r) =>
        json(r, { branch: 'main', repo_key: REPO_KEY }),
    );

    // /api/secrets/token — the surface under test. GET serves the armed
    // token state; PUT records the body and answers with putResponse.
    await page.route('**/api/secrets/token**', async (route) => {
        const req = route.request();
        if (req.method() === 'GET') {
            return json(route, opts.state.tokenGet);
        }
        if (req.method() === 'PUT') {
            const body = req.postDataJSON() as Record<string, unknown>;
            opts.state.putBodies.push(body);
            return json(route, opts.state.putResponse);
        }
        if (req.method() === 'DELETE') {
            return json(route, { deleted: true });
        }
        return route.fallback();
    });

    await page.route('**/api/wiki/generate', (r) =>
        json(r, { job_id: 'job-token-expiry-spec', status: 'pending' }),
    );
}

function repoURL(query: Record<string, string> = {}): string {
    const q = new URLSearchParams({
        type: 'github',
        repo_url: REPO_URL,
        language: 'en',
        branch: 'main',
        ...query,
    });
    return `${stack.frontendURL}/${OWNER}/${REPO}?${q.toString()}`;
}

async function openRegenModal(page: Page) {
    await expect(
        page.getByRole('heading', { name: 'Wiki for main' }),
    ).toBeVisible({ timeout: 15_000 });
    await page.getByTestId('generation-modal-button').click();
    await expect(page.getByTestId('generation-modal')).toBeVisible();
}

// ---------------------------------------------------------------------------
// (a) D5 — save-token section: repo page yes (once key resolves), home never.
// ---------------------------------------------------------------------------
test.describe('Token expiry (a) — D5 save-token section placement', () => {
    test('repo page modal renders token-save-section once the canonical key resolves', async ({
        page,
    }) => {
        const state = freshState(tokenBody({ stored: true, state: 'unknown' }));
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL());
        await openRegenModal(page);

        // The section is gated on the resolved 5-part repoKey (stubbed
        // /api/branch/canonical), so it must appear inside the modal.
        await expect(page.getByTestId('token-save-section')).toBeVisible();
        await expect(page.getByTestId('token-save-button')).toBeVisible();
    });

    test('home page never renders token-save-section during onboarding (up to navigation)', async ({
        page,
    }) => {
        const state = freshState(tokenBody());
        await stubBackend(page, { state, cache: null });

        await page.goto(stack.frontendURL);
        // Fresh home page: no modal, no save-token UI anywhere.
        await expect(page.getByTestId('token-save-section')).toHaveCount(0);
        await expect(page.getByTestId('generation-modal')).toHaveCount(0);

        // Typing a parseable repo URL into the home's always-open add form
        // (U17) still renders no save-token UI.
        await page.getByTestId('add-context-repo-input').fill(REPO_URL);
        await expect(page.getByTestId('token-save-section')).toHaveCount(0);
    });
});

// ---------------------------------------------------------------------------
// (b) D12 + banner — expiring shows amber banner; auth_failing shows red text.
// ---------------------------------------------------------------------------
test.describe('Token expiry (b) — repo page banner', () => {
    test('expiring token shows the amber banner; Update opens the modal with the save section', async ({
        page,
    }) => {
        const state = freshState(tokenBody({
            stored: true,
            state: 'expiring',
            expires_at: '2026-07-20',
            days_left: 5,
        }));
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL());
        await expect(
            page.getByRole('heading', { name: 'Wiki for main' }),
        ).toBeVisible({ timeout: 15_000 });

        const banner = page.getByTestId('token-expiry-banner');
        await expect(banner).toBeVisible();
        await expect(banner).toContainText('expires 2026-07-20');
        await expect(banner).toContainText('5 days left');
        // Warning (amber) tier for the not-yet-dead state. The reskin
        // (B6) moved color to semantic design tokens, so the tier is now
        // asserted via data-tier rather than a literal Tailwind class.
        await expect(banner).toHaveAttribute('data-tier', 'warning');

        // The banner's Update button opens the generation modal, where the
        // standalone save-token section is available.
        await page.getByTestId('token-expiry-banner-update').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();
        await expect(page.getByTestId('token-save-section')).toBeVisible();
    });

    test('auth_failing token shows the auth-failure wording (red tier)', async ({
        page,
    }) => {
        const state = freshState(tokenBody({
            stored: true,
            state: 'auth_failing',
            auth_fail_count: 3,
        }));
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL());
        await expect(
            page.getByRole('heading', { name: 'Wiki for main' }),
        ).toBeVisible({ timeout: 15_000 });

        const banner = page.getByTestId('token-expiry-banner');
        await expect(banner).toBeVisible();
        await expect(banner).toContainText('failing with authentication errors');
        // Count deliberately absent from user copy (user feedback
        // 2026-07-10) — it stays in the API payload for diagnostics.
        await expect(banner).not.toContainText('3\u00d7');
        await expect(banner).toContainText('likely expired or revoked');
        // Danger tier — auth_failing renders like expired (not warning).
        // Tier is semantic (data-tier) after the B6 token reskin.
        await expect(banner).toHaveAttribute('data-tier', 'danger');
    });
});

// ---------------------------------------------------------------------------
// (c) Save-token flow — PUT body, result message, input clear, siblings.
// ---------------------------------------------------------------------------
test.describe('Token expiry (c) — standalone save-token flow', () => {
    test('Save token PUTs {repo_key, token, apply_to_siblings}, shows the queued message, clears the input', async ({
        page,
    }) => {
        const state = freshState(tokenBody({ stored: true, state: 'unknown' }));
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL());
        await openRegenModal(page);
        await expect(page.getByTestId('token-save-section')).toBeVisible();

        await page.locator('#access-token').fill('glpat-e2eNewToken42');
        await page.getByTestId('token-save-button').click();

        await expect.poll(() => state.putBodies.length, { timeout: 10_000 })
            .toBeGreaterThan(0);
        expect(state.putBodies[0]).toEqual({
            repo_key: REPO_KEY,
            token: 'glpat-e2eNewToken42',
            apply_to_siblings: true,   // no siblings known, default stays on
        });

        // recovery_status 'created' → the queued-update message.
        const result = page.getByTestId('token-save-result');
        await expect(result).toBeVisible();
        await expect(result).toContainText('update job was queued');

        // The input clears so the masked "stored" sentinel takes over.
        await expect(page.locator('#access-token')).toHaveValue('');
    });

    test('sibling checkbox renders from GET siblings; unticking sends apply_to_siblings=false', async ({
        page,
    }) => {
        const state = freshState(tokenBody({
            stored: true,
            state: 'unknown',
            siblings: ['k1', 'k2'],
        }));
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL());
        await openRegenModal(page);
        await expect(page.getByTestId('token-save-section')).toBeVisible();

        // Disclosure before any multi-wiki write: the checkbox names the
        // sibling count and defaults to checked.
        const sectionText = page.getByTestId('token-save-section');
        await expect(sectionText).toContainText('Also update the 2 other wikis');
        const checkbox = page
            .getByTestId('token-save-section')
            .locator('input[type="checkbox"]');
        await expect(checkbox).toBeChecked();

        // Untick → this save must NOT touch the siblings.
        await checkbox.uncheck();
        await page.locator('#access-token').fill('glpat-thisWikiOnly');
        await page.getByTestId('token-save-button').click();

        await expect.poll(() => state.putBodies.length, { timeout: 10_000 })
            .toBeGreaterThan(0);
        expect(state.putBodies[0]).toEqual({
            repo_key: REPO_KEY,
            token: 'glpat-thisWikiOnly',
            apply_to_siblings: false,
        });
    });
});

// ---------------------------------------------------------------------------
// (d) D11 — the AUTH job error renders in the JobDetailDrawer.
// ---------------------------------------------------------------------------
test.describe('Token expiry (d) — D11 AUTH error in the job drawer', () => {
    test('FAILED STALE_UPDATE with the AUTH message renders it in the drawer', async ({
        page,
    }) => {
        const failedJob = {
            job_id: 'j-auth-1',
            job_type: 'STALE_UPDATE',
            repo_key: REPO_KEY,
            status: 'FAILED',
            trigger: 'SCHEDULED',
            priority: 2,
            provider: 'claude-code-subscription',
            retry_count: 3,
            requeue_count: 0,
            error: AUTH_JOB_ERROR,
            created_at: '2026-07-09T00:00:00+00:00',
            started_at: '2026-07-09T00:00:10+00:00',
            completed_at: '2026-07-09T00:00:20+00:00',
            retry_at: null,
            progress: {
                steps_total: 1, steps_done: 0, current_step: '',
                pages_total: 0, pages_completed: 0, pct: 0,
            },
            params: { branch: 'main' },
        };

        // One dispatcher for list + detail + events (glob `?` is a wildcard
        // in Playwright route patterns, so match on the parsed pathname).
        await page.route('**/api/jobs**', async (route) => {
            const url = new URL(route.request().url());
            const json = (body: unknown) => route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify(body),
            });
            if (url.pathname.endsWith('/api/jobs')) return json([failedJob]);
            if (url.pathname.endsWith(`/api/jobs/${failedJob.job_id}/events`))
                return json([]);
            if (url.pathname.endsWith(`/api/jobs/${failedJob.job_id}`))
                return json(failedJob);
            return json([]);
        });

        await page.goto(`${stack.frontendURL}/activity?tab=jobs`);
        await page.getByTestId('job-row').first().waitFor({ timeout: 10_000 });
        await page.getByTestId('job-row').first().click();

        const drawer = page.getByTestId('job-detail-drawer');
        await expect(drawer).toBeVisible();
        const errorMsg = page.getByTestId('drawer-error-message');
        await expect(errorMsg).toBeVisible();
        // The actionable AUTH wording surfaces verbatim: cause + fix + the
        // refuse-false-up-to-date guarantee with the pinned baseline.
        await expect(errorMsg).toContainText(
            'git authentication/permission failed');
        await expect(errorMsg).toContainText('Update the token on the repo page');
        await expect(errorMsg).toContainText('baseline still deadbeef');
        await expect(errorMsg).toContainText(
            'refusing to report a false up-to-date');
    });
});
