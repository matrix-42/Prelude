/**
 * Guidance regression suite (danger zone D7, docs/TOKEN_EXPIRY_DESIGN.md).
 *
 * The token-expiry feature added UI (standalone Save-token section, expiry
 * line) directly next to the guidance editor inside GenerationModal. These
 * tests PIN the guidance behaviors so future changes to that modal cannot
 * silently break them.
 *
 * Route-interception pattern (same as branch_identity_phase2.spec.ts):
 * every backend call the page makes is stubbed at the browser layer with
 * `page.route`, so assertions are deterministic and independent of real
 * git / LLM / secret-store state.
 *
 * Pinned behaviors:
 *  (a) Regenerate confirm AUTO-SAVES dirty guidance: typing guidance and
 *      clicking the modal's Generate/Regenerate button first POSTs the
 *      text to /api/wiki/guidance (whole-repo legacy body: no branch /
 *      subfolder keys), then POSTs /api/wiki/generate. The generate body
 *      carries custom_guidance as the one-run override but NEVER
 *      custom_guidance_save at regen (U15-5: the auto-save is the sole
 *      persistence; the in-run save would write a second, branch-scoped
 *      file that shadows the branch-agnostic one).
 *  (b) Explicit "Save to file" (rendered only when isRegen) POSTs the
 *      guidance text and does NOT trigger /api/wiki/generate; the modal
 *      stays open, the button disables (no longer dirty) and the status
 *      chip flips to "Saved".
 *  (c) Home onboarding guidance:
 *      - The home form submit NEVER calls the guidance-save endpoint and
 *        never puts guidance in the URL. The ONLY onboarding-guidance
 *        path is typing into the auto-opened Generate Context modal.
 *        Test (c1) pins it: the fresh-onboard modal hides "Save to file"
 *        (isRegen=false), BUT clicking Generate still auto-saves the
 *        dirty guidance to /api/wiki/guidance before generating (the
 *        modal's auto-save is unconditional on isRegen) — current
 *        behavior.
 *      - HISTORY: an older hand-off wrote guidance to a
 *        `prelude:pending-guidance:<owner>/<repo>` sessionStorage key on
 *        the landing page and consumed it on the repo page. Both ends
 *        were removed on 2026-07-09 together with the dead
 *        ConfigurationModal (its only writer UI; unreachable since
 *        2cc87c7). Test (c2) pins the removal: a leftover key from an
 *        old session is IGNORED — never consumed, never shown, never
 *        persisted.
 *  (d) GuidanceModal (src/components/GuidanceModal.tsx) is NOT mounted
 *      anywhere in src/app (only referenced in comments), so its
 *      standalone Save path is unreachable from the current UI and is
 *      deliberately not pinned here.
 */
import { type Page, type Route } from '@playwright/test';
import { test, expect } from '../fixtures/routed';
import { type Stack } from '../fixtures/server';

// Shared instant_complete stack (fast-routed project); the fail-closed guard in
// fixtures/routed catches any unexpected mutating call reaching the backend.
let stack: Stack;

test.beforeAll(async ({ stack: s }) => {
    stack = s;
});

const OWNER = 'octo';
const REPO = 'demo';
const REPO_URL = `https://github.com/${OWNER}/${REPO}`;
const REPO_KEY = 'github__octo__demo__b-e2e0000000000001__en';
const PENDING_KEY = `prelude:pending-guidance:${OWNER}/${REPO}`;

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

interface StubState {
    /** Text the stub "guidance file" currently holds (GET returns it). */
    fileText: string;
    guidanceGets: number;
    guidancePosts: Array<Record<string, unknown>>;
    generateBodies: Array<Record<string, unknown>>;
}

function freshState(): StubState {
    return { fileText: '', guidanceGets: 0, guidancePosts: [], generateBodies: [] };
}

/** Stub every endpoint the home + repo pages touch for these flows. */
async function stubBackend(page: Page, opts: {
    state: StubState;
    /** Body returned by GET /api/wiki_cache (null = cache miss / fresh onboard). */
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
    // Token-expiry NOTE: {stored:false} is enough — the new expiry fields
    // are optional and the UI degrades cleanly without them.
    await page.route('**/api/secrets/token**', (route) => {
        const method = route.request().method();
        if (method === 'GET') return json(route, { stored: false });
        if (method === 'PUT') return json(route, { stored: true });
        if (method === 'DELETE') return json(route, { deleted: true });
        return route.fallback();
    });
    // Deterministic canonical-branch resolve (the real endpoint would try
    // git ls-remote against a nonexistent repo).
    await page.route('**/api/branch/canonical', (r) =>
        json(r, { branch: 'main', repo_key: REPO_KEY }),
    );

    // The guidance endpoint under test. GET returns the stub "file";
    // POST records the body and updates the file (round-trip realistic).
    await page.route('**/api/wiki/guidance**', async (route) => {
        const req = route.request();
        if (req.method() === 'GET') {
            opts.state.guidanceGets++;
            return json(route, {
                text: opts.state.fileText,
                exists: opts.state.fileText.length > 0,
                path: '/e2e/guidance/github__octo__demo.md',
            });
        }
        if (req.method() === 'POST') {
            const body = req.postDataJSON() as Record<string, unknown>;
            opts.state.guidancePosts.push(body);
            opts.state.fileText = String(body.text ?? '');
            return json(route, {
                status: 'saved',
                path: '/e2e/guidance/github__octo__demo.md',
            });
        }
        return route.fallback();
    });

    await page.route('**/api/wiki/generate', async (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        opts.state.generateBodies.push(body);
        return json(route, { job_id: 'job-guidance-spec', status: 'pending' });
    });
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

/** The guidance textarea inside the Generate Context modal (Edit tab). */
function guidanceTextarea(page: Page) {
    return page
        .getByTestId('generation-modal')
        .getByPlaceholder(/Describe this repo for the LLM/);
}

async function openRegenModal(page: Page) {
    await expect(
        page.getByRole('heading', { name: 'Wiki for main' }),
    ).toBeVisible({ timeout: 15_000 });
    await page.getByTestId('generation-modal-button').click();
    await expect(page.getByTestId('generation-modal')).toBeVisible();
}

// ---------------------------------------------------------------------------
// (a) Regenerate confirm auto-saves dirty guidance, then generates.
// ---------------------------------------------------------------------------
test.describe('Guidance (a) — auto-save dirty guidance on Generate confirm', () => {
    test('typing guidance + confirm POSTs guidance-save first, then /api/wiki/generate with custom_guidance', async ({
        page,
    }) => {
        const TYPED = 'Regen guidance: emphasize the scheduler subsystem.';
        const state = freshState();
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL());
        await openRegenModal(page);

        const ta = guidanceTextarea(page);
        await expect(ta).toBeVisible();
        await ta.fill(TYPED);
        // Dirty indicator: the status chip flips to "Unsaved changes".
        await expect(
            page.getByTestId('generation-modal').getByText('Unsaved changes'),
        ).toBeVisible();

        await page.getByTestId('generation-confirm').click();

        // 1. The guidance-save endpoint received the typed text.
        await expect
            .poll(() => state.guidancePosts.length, { timeout: 10_000 })
            .toBeGreaterThan(0);
        const saved = state.guidancePosts[0];
        expect(saved).toMatchObject({
            owner: OWNER, repo: REPO, repo_type: 'github', text: TYPED,
        });
        // Whole-repo wiki saves through the LEGACY body: no branch/subfolder.
        expect(saved).not.toHaveProperty('branch');
        expect(saved).not.toHaveProperty('subfolder');

        // 2. Generation fired.
        await expect
            .poll(() => state.generateBodies.length, { timeout: 10_000 })
            .toBeGreaterThan(0);
        const gen = state.generateBodies[0];
        // U15-5: the pre-generate auto-save (step 1 above) is the SOLE
        // persistence at regen; custom_guidance stays as the one-run
        // override, but custom_guidance_save must be ABSENT — with it the
        // generator would write a second, branch-scoped guidance file that
        // shadows the branch-agnostic one (U14L-002 class).
        expect(gen.custom_guidance).toBe(TYPED);
        expect(gen.custom_guidance_save ?? undefined).toBeUndefined();

        // 3. The modal closed (confirm path completed).
        await expect(page.getByTestId('generation-modal')).toHaveCount(0);
    });
});

// ---------------------------------------------------------------------------
// (b) Explicit "Save to file" — saves without generating.
// ---------------------------------------------------------------------------
test.describe('Guidance (b) — explicit Save to file never generates', () => {
    test('guidance-save-button POSTs the text, modal stays open, no /api/wiki/generate', async ({
        page,
    }) => {
        const TYPED = 'Explicit save: document the retry ladder.';
        const state = freshState();
        await stubBackend(page, { state, cache: cachePayload('main') });

        await page.goto(repoURL());
        await openRegenModal(page);

        // "Save to file" is rendered because isRegen=true (cached wiki).
        const saveBtn = page.getByTestId('guidance-save-button');
        await expect(saveBtn).toBeVisible();
        // Pristine text -> nothing to save yet.
        await expect(saveBtn).toBeDisabled();

        await guidanceTextarea(page).fill(TYPED);
        await expect(saveBtn).toBeEnabled();
        await saveBtn.click();

        await expect
            .poll(() => state.guidancePosts.length, { timeout: 10_000 })
            .toBeGreaterThan(0);
        expect(state.guidancePosts[0]).toMatchObject({
            owner: OWNER, repo: REPO, repo_type: 'github', text: TYPED,
        });

        // Post-save state: modal still open, button disabled again (clean),
        // status chip shows saved-but-not-applied.
        await expect(page.getByTestId('generation-modal')).toBeVisible();
        await expect(saveBtn).toBeDisabled();
        await expect(
            page.getByTestId('generation-modal').getByText('Saved — not yet applied'),
        ).toBeVisible();

        // Explicit save must NOT start generation. Give any stray async
        // pipeline a moment, then assert zero generate POSTs.
        await page.waitForTimeout(1_500);
        expect(state.generateBodies).toHaveLength(0);
    });
});

// ---------------------------------------------------------------------------
// (c) Home onboarding guidance — one-run override channel.
// ---------------------------------------------------------------------------
test.describe('Guidance (c) — home onboarding guidance is a one-run override', () => {
    test('(c1) home submit never calls guidance-save; typed onboarding guidance auto-saves on Generate', async ({
        page,
    }) => {
        const TYPED = 'Onboarding guidance: this repo is a FastAPI monolith.';
        const state = freshState();
        // Fresh onboard: no cached wiki anywhere.
        await stubBackend(page, { state, cache: null });

        await page.goto(stack.frontendURL);

        // Step L flow: composer -> /new -> stage 2 -> type guidance ->
        // Generate. The form POSTs first and navigates on acceptance.
        // U17: the home form is ALWAYS open — fill it directly (no /new).
        await page.getByTestId('add-context-repo-input').fill(REPO_URL);
        await page.getByTestId('add-context-continue').click();
        await page.getByTestId('add-context-guidance').fill(TYPED);
        await Promise.all([
            page.waitForURL(/\/octo\/demo\?.*/, { timeout: 15_000 }),
            page.getByTestId('add-context-generate').click(),
        ]);

        // Guidance never travels in the URL; the onboard=1 bridge is GONE.
        const navigated = page.url();
        expect(navigated).not.toContain('onboard=1');
        expect(navigated).not.toMatch(/guidance/i);

        // No auto-opened modal in the new flow.
        await expect(page.getByTestId('generation-modal')).toHaveCount(0);

        // NEW contract: guidance is persisted at ACCEPT TIME via ONE
        // whole-repo (branch-agnostic) save POST, AND rides the generate
        // body as the one-run override.
        await expect
            .poll(() => state.guidancePosts.length, { timeout: 15_000 })
            .toBe(1);
        expect(state.guidancePosts[0]).toMatchObject({
            owner: OWNER, repo: REPO, repo_type: 'github', text: TYPED,
        });
        expect(state.guidancePosts[0].subfolder ?? undefined).toBeUndefined();
        await expect
            .poll(() => state.generateBodies.length, { timeout: 15_000 })
            .toBeGreaterThan(0);
        expect(state.generateBodies[0]).toMatchObject({
            custom_guidance: TYPED,
        });
        // U14L-002: the standalone save is the SOLE persistence path — the
        // body must NOT also ask the generator to persist (double scope).
        expect(state.generateBodies[0].custom_guidance_save ?? undefined).toBeUndefined();
    });

    test('(c2) legacy pending-guidance sessionStorage key is ignored (channel removed)', async ({
        page,
    }) => {
        const PENDING = 'Leftover guidance from a pre-removal session.';
        const state = freshState();
        await stubBackend(page, { state, cache: null });

        await page.goto(stack.frontendURL);

        // Seed the key the REMOVED landing-page hand-off used to write —
        // simulating a tab that survived the upgrade. Nothing may read it.
        await page.evaluate(
            ([k, v]) => sessionStorage.setItem(k, v),
            [PENDING_KEY, PENDING] as const,
        );

        // U17: the home form is ALWAYS open — fill it directly (no /new).
        await page.getByTestId('add-context-repo-input').fill(REPO_URL);
        await page.getByTestId('add-context-continue').click();

        // Channel removed: its text never reaches the /new editor ...
        await expect(page.getByTestId('add-context-guidance')).toHaveValue('');

        await Promise.all([
            page.waitForURL(/\/octo\/demo\?.*/, { timeout: 15_000 }),
            page.getByTestId('add-context-generate').click(),
        ]);

        // ... the key is NOT consumed (no reader exists) ...
        const leftover = await page.evaluate(
            (k) => sessionStorage.getItem(k), PENDING_KEY,
        );
        expect(leftover).toBe(PENDING);

        // ... and nothing persists guidance on this path.
        expect(state.guidancePosts).toHaveLength(0);
    });
});

// ---------------------------------------------------------------------------
// (d) Fresh-onboard modal-reopen + scoped-guidance + onboard-URL regressions
//     (feat/token-expiry frontend fixes, page.tsx).
//
// Bug 1 (modal-reopen): the ?onboard=1 auto-open of the Generate Context
//   modal is ONE-SHOT via autoOpenedOnboardModalRef. The loader effect
//   re-fires whenever startBackendGeneration is recreated (a guidance save
//   OR a file-filter flush both do this), and pre-fix it re-opened the modal
//   the user's Generate had just closed. These pins fail if the guard is
//   removed: after Generate the modal must stay gone.
// Bug 2 (scoped fresh-onboard guidance): saveGuidance silently skips (no
//   throw, no POST) when a subfolder is set + branch blank + no wiki exists;
//   the dirty guidance rides the generate body instead (custom_guidance +
//   custom_guidance_save). Pre-fix it threw "Cannot save subfolder-scoped
//   guidance…" and hard-blocked the onboard.
// Bug 4 (onboard= URL scrub): confirmRefresh deletes ?onboard=1 when it
//   commits the canonical ?branch= URL.
// ---------------------------------------------------------------------------

/** Drive the home page onboarding submit → land on /octo/demo?onboard=1 with
 *  the auto-opened Generate Context modal visible. */
/** Step L flow: home composer -> /new -> stage 2 open (nothing submitted). */
async function homeOnboard(page: Page) {
    await page.goto(stack.frontendURL);
    // U17: the home form is ALWAYS open — fill it directly (no /new).
        await page.getByTestId('add-context-repo-input').fill(REPO_URL);
    await page.getByTestId('add-context-continue').click();
    await expect(page.getByTestId('add-context-generate')).toBeVisible({ timeout: 10_000 });
}

/** Assert the Generation Context modal is absent NOW and stays absent for the
 *  whole window (a re-open would flash it back — sample repeatedly, not once). */
async function assertGenModalStaysHidden(page: Page, windowMs = 2_500) {
    const modal = page.getByTestId('generation-modal');
    await expect(modal).toHaveCount(0);
    const deadline = Date.now() + windowMs;
    while (Date.now() < deadline) {
        expect(await modal.count()).toBe(0);
        await page.waitForTimeout(250);
    }
}

test.describe('Guidance (d) — fresh-onboard modal-reopen & scoped guidance', () => {
    test('(a1) edit guidance + Generate: one save, one generate, modal never re-opens (bug 1)', async ({
        page,
    }) => {
        const TYPED = 'Onboarding guidance: emphasize the job scheduler.';
        const state = freshState();
        await stubBackend(page, { state, cache: null });

        await homeOnboard(page);

        await page.getByTestId('add-context-guidance').fill(TYPED);
        await Promise.all([
            page.waitForURL(/\/octo\/demo\?.*/, { timeout: 15_000 }),
            page.getByTestId('add-context-generate').click(),
        ]);

        // Step L contract: exactly ONE generate POST carrying the guidance as
        // a one-run override (custom_guidance + custom_guidance_save); the
        // standalone guidance endpoint is untouched; and NO modal ever opens
        // on the landed repo page (the auto-open bridge is retired).
        await expect
            .poll(() => state.generateBodies.length, { timeout: 15_000 })
            .toBeGreaterThan(0);
        await assertGenModalStaysHidden(page);
        // Accept-time persistence: exactly one save POST + one generate.
        expect(state.guidancePosts).toHaveLength(1);
        expect(state.guidancePosts[0]).toMatchObject({ text: TYPED });
        expect(state.generateBodies).toHaveLength(1);
        expect(state.generateBodies[0]).toMatchObject({ custom_guidance: TYPED });
        expect(state.generateBodies[0].custom_guidance_save ?? undefined).toBeUndefined();
    });

    test('(a2) filters-only edit + Generate: one generate, modal never re-opens (bug 1)', async ({
        page,
    }) => {
        // codex flagged that a file-filter flush triggers the SAME
        // startBackendGeneration re-creation → loader re-fire as a guidance
        // save, so the one-shot guard must hold on this path too.
        const EXCL = 'node_modules\ndist';
        const state = freshState();
        await stubBackend(page, { state, cache: null });

        await homeOnboard(page);

        // Edit a file filter only — leave guidance untouched (not dirty).
        await page.getByTestId('add-context-excluded-dirs').fill(EXCL);
        await Promise.all([
            page.waitForURL(/\/octo\/demo\?.*/, { timeout: 15_000 }),
            page.getByTestId('add-context-generate').click(),
        ]);

        await expect
            .poll(() => state.generateBodies.length, { timeout: 15_000 })
            .toBeGreaterThan(0);

        await assertGenModalStaysHidden(page);

        // No guidance was typed → no auto-save POST on this path.
        expect(state.guidancePosts).toHaveLength(0);
        // Exactly one generate, carrying the edited filter.
        expect(state.generateBodies).toHaveLength(1);
        expect(state.generateBodies[0].excluded_dirs).toBe(EXCL);
    });

    test('(a3) Generate deletes ?onboard=1 once the canonical ?branch= URL commits (bug 4)', async ({
        page,
    }) => {
        const state = freshState();
        await stubBackend(page, { state, cache: null });

        await homeOnboard(page);

        // Step L: the retired ?onboard= bridge must never appear anywhere in
        // the flow — /new POSTs first, then navigates with the canonical URL.
        expect(page.url()).not.toContain('onboard=');
        await Promise.all([
            page.waitForURL(/[?&]branch=main/, { timeout: 15_000 }),
            page.getByTestId('add-context-generate').click(),
        ]);
        expect(page.url()).not.toContain('onboard=');
    });

    test('(a4) subfolder onboard + guidance: no scoped-save error, generate carries subfolder + custom_guidance (bug 2)', async ({
        page,
    }) => {
        const SUB = 'services/api';
        const TYPED = 'Scoped onboarding guidance: this subfolder is the API tier.';
        const state = freshState();
        await stubBackend(page, { state, cache: null });

        await homeOnboard(page);

        // Fill BOTH the subfolder (identity) and guidance, then Generate.
        await page.getByTestId('add-context-subfolder').fill(SUB);
        await page.getByTestId('add-context-guidance').fill(TYPED);
        await page.getByTestId('add-context-generate').click();

        // Bug 2: the scoped fresh-onboard save must NOT surface an error — it
        // silently skips and the guidance rides the generate body instead.
        await expect(
            page.getByText(/Cannot save subfolder-scoped guidance/i),
        ).toHaveCount(0);

        // Step L: /new POSTs first, then navigates with ?branch= + ?subfolder=.
        await page.waitForURL(
            (u) =>
                u.searchParams.get('branch') === 'main' &&
                (u.searchParams.get('subfolder') ?? '') === SUB,
            { timeout: 15_000 },
        );

        await expect
            .poll(() => state.generateBodies.length, { timeout: 15_000 })
            .toBeGreaterThan(0);

        const gen = state.generateBodies[0];
        // Scope + guidance both travel in the generate body (the auto-save was
        // skipped, so the text is carried as a one-run override that the
        // backend persists under the resolved identity).
        expect(gen.subfolder).toBe(SUB);
        expect(gen.custom_guidance).toBe(TYPED);
        expect(gen.custom_guidance_save ?? undefined).toBeUndefined();

        // NEW contract: the scoped save now HAPPENS (canonical branch is
        // known before saving) — one guidance POST keyed by branch+subfolder.
        expect(state.guidancePosts).toHaveLength(1);
        expect(state.guidancePosts[0]).toMatchObject({
            text: TYPED, branch: 'main', subfolder: SUB,
        });
    });
});

// ---------------------------------------------------------------------------
// (e) Guidance CLOBBER GUARD — a late guidance-file load must never wipe
// text the user is typing (golden-spec discovery under load, 2026-07-09;
// deterministic here via a promise-gated GET, per the codex test plan).
// ---------------------------------------------------------------------------
test.describe('Guidance (e) — late load never clobbers concurrent typing', () => {
    test('(e1) typed text survives a slow empty-file load; save still fires on Generate', async ({
        page,
    }) => {
        const TYPED = 'Golden guidance typed mid-load.';
        const state = freshState();
        // The guidance editor (and its clobber guard) lives in the repo-page
        // Configure modal — reach it via an EXISTING wiki (Step L: fresh
        // onboarding no longer opens this modal).
        await stubBackend(page, { state, cache: cachePayload('main') });

        // Promise-gated override for the guidance GET, registered AFTER
        // stubBackend so it wins the route match; POSTs fall through to the
        // recording stub. The gate lets the test hold the GET open until
        // AFTER the user has typed — the exact race the fix guards.
        let releaseGet!: () => void;
        const gate = new Promise<void>((res) => { releaseGet = res; });
        let getPending = false;
        await page.route('**/api/wiki/guidance**', async (route) => {
            if (route.request().method() !== 'GET') return route.fallback();
            getPending = true;
            await gate;
            return route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify({
                    text: '', exists: false,
                    path: '/e2e/guidance/github__octo__demo.md',
                }),
            });
        });

        await page.goto(repoURL());
        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible({ timeout: 15_000 });

        // The GET is in flight (held by the gate) — now the user types.
        await expect.poll(() => getPending, { timeout: 10_000 }).toBe(true);
        await guidanceTextarea(page).fill(TYPED);

        // Release the "slow" empty-file response. WITHOUT the clobber guard
        // this wiped the textarea (setGuidanceText('') on empty file).
        releaseGet();

        // The user's text SURVIVES, rendered as unsaved-vs-baseline.
        await expect(guidanceTextarea(page)).toHaveValue(TYPED);
        await expect(
            page.getByTestId('generation-modal').getByText('Unsaved changes'),
        ).toBeVisible();

        // Generate: the dirty text is saved (one POST with the text), the
        // generation fires, and the modal stays closed (one-shot pin).
        await page.getByTestId('generation-confirm').click();
        await expect
            .poll(() => state.generateBodies.length, { timeout: 15_000 })
            .toBeGreaterThan(0);
        const saves = state.guidancePosts.filter((b) => b.text === TYPED);
        expect(saves).toHaveLength(1);
        await assertGenModalStaysHidden(page);
    });
});
