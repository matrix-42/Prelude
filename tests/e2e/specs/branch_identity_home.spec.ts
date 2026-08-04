/**
 * E2E for the /new onboarding form's branch-as-identity affordances
 * (Step L, 2026-07-13: the legacy home probe/fork/pivot UI is retired — this
 * file MIGRATES those contracts onto the in-pane /new flow).
 *
 * Contracts:
 *  1. Existing (repo, default-branch) wiki → the stage-1 probe offers
 *     "Open it" (the collision affordance); opening never POSTs.
 *  2. Clean slate → Continue → Generate POSTs exactly ONCE and navigates to
 *     the canonical URL WITHOUT ?onboard=1.
 *  3. Branch-awareness (the old "pivot"): an existing default-branch wiki
 *     does NOT block onboarding another branch.
 *  4. Exact-scope completeness: a COMPLETE wiki blocks with "already exists"
 *     (no POST); PARTIAL artifacts do NOT count as a collision.
 *  5. Canonical resolve failure surfaces an inline error; no navigation.
 *
 * /api/branch/canonical and /api/wiki/bootstrap are route-stubbed so the test
 * is deterministic and needs no reachable git remote. (Perf canary, U14e:
 * the form's existence/completeness probes consume the structure-first
 * bootstrap endpoint — is_complete is the server verdict — instead of
 * downloading the full wiki_cache payload.)
 */
import { type Route, type Page } from '@playwright/test';
import { test, expect } from '../fixtures/routed';
import { type Stack } from '../fixtures/server';

// Shared instant_complete stack (fast-instant project); the fail-closed guard in
// fixtures/routed catches any unexpected mutating call reaching the backend.
let stack: Stack;

test.beforeAll(async ({ stack: s }) => {
    stack = s;
});

type StubState = { generateBodies: Array<Record<string, unknown>> };

type Probe = {
    canonical: { branch: string; repo_key: string } | { detail: string; _status?: number };
    /** null = no wiki; 'partial' = manifest declares more than disk holds
     *  (is_complete=false); 'complete' = is_complete=true. */
    wikiCache: null | 'partial' | 'complete';
};

/** GET /api/wiki/bootstrap shape — structure WITHOUT page bodies; the form
 *  only consults is_complete. */
function cacheBody(complete: boolean): string {
    return JSON.stringify({
        wiki_structure: {
            id: 'w', title: 'T', description: 'd',
            pages: [{ id: 'p', title: 'P', importance: 'high', content: '' }],
            sections: [], rootSections: [],
        },
        is_complete: complete,
        revision: '2026-07-13T00:00:00Z',
        completed_page_ids: ['p'],
        initial_page: complete ? { id: 'p', content: '# P' } : null,
        repo_key: 'github__octo__demo__b-deadbeefcafebabe__en',
        repo: { owner: 'octo', repo: 'demo', type: 'github', localPath: null, repoUrl: null },
        git: { branch: 'main' },
        language: 'en',
        provider: 'claude-code-subscription',
        model: 'sonnet',
    });
}

async function installCommonStubs(page: Page, state: StubState) {
    await page.route('**/api/jobs**', (r) =>
        r.fulfill({ status: 200, contentType: 'application/json', body: '[]' }));
    await page.route('**/api/wiki/generate', async (route: Route) => {
        state.generateBodies.push(route.request().postDataJSON() as Record<string, unknown>);
        await route.fulfill({
            status: 200, contentType: 'application/json',
            body: JSON.stringify({ job_id: 'job-1', status: 'PENDING' }),
        });
    });
    await page.route('**/api/auth/status', (r) =>
        r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ enabled: false }) }));
    await page.route('**/api/lang/config', (r) =>
        r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ default: 'en', supported_languages: ['en'] }) }));
}

async function installStubs(page: Page, probe: Probe, state: StubState) {
    await page.route('**/api/branch/canonical', async (route: Route) => {
        if ('repo_key' in probe.canonical) {
            await route.fulfill({
                status: 200, contentType: 'application/json',
                body: JSON.stringify(probe.canonical),
            });
        } else {
            await route.fulfill({
                status: probe.canonical._status ?? 400,
                contentType: 'application/json',
                body: JSON.stringify({ detail: probe.canonical.detail }),
            });
        }
    });
    await page.route('**/api/wiki/bootstrap?**', async (route: Route) => {
        if (probe.wikiCache === null) {
            await route.fulfill({ status: 200, contentType: 'application/json', body: 'null' });
            return;
        }
        await route.fulfill({
            status: 200, contentType: 'application/json',
            body: cacheBody(probe.wikiCache === 'complete'),
        });
    });
    await installCommonStubs(page, state);
}

const REPO_URL = 'https://github.com/octo/demo';

test('U16 contract: /new is DELETED (404, no alias) — home owns onboarding', async ({ page }) => {
    const resp = await page.goto(`${stack.frontendURL}/new`);
    expect(resp?.status()).toBe(404);
});

test('home add-form: existing default-branch wiki → stage-1 offers "Open it" (no POST)', async ({ page }) => {
    const state: StubState = { generateBodies: [] };
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__demo__b-deadbeefcafebabe__en' },
        wikiCache: 'complete',
    }, state);

    await page.goto(`${stack.frontendURL}/`);
    await page.getByTestId('add-context-repo-input').fill(REPO_URL);
    await expect(page.getByTestId('add-context-open-existing')).toBeVisible({ timeout: 10_000 });
    await page.getByTestId('add-context-open-existing').click();
    await page.waitForURL(/\/octo\/demo\?.*branch=main/, { timeout: 15_000 });
    expect(page.url()).not.toContain('onboard=1');
    expect(state.generateBodies).toHaveLength(0);
});

test('home add-form: clean slate → one click, ONE generate POST, canonical navigation', async ({ page }) => {
    const state: StubState = { generateBodies: [] };
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__demo__b-deadbeefcafebabe__en' },
        wikiCache: null,
    }, state);

    await page.goto(`${stack.frontendURL}/`);
    await page.getByTestId('add-context-repo-input').fill(REPO_URL);
    await page.getByTestId('add-context-continue').click();
    await expect(page.getByTestId('add-context-generate')).toBeVisible();
    await Promise.all([
        page.waitForURL(/\/octo\/demo\?.*branch=main/, { timeout: 15_000 }),
        page.getByTestId('add-context-generate').click(),
    ]);
    expect(page.url()).not.toContain('onboard=1');
    expect(state.generateBodies).toHaveLength(1);
    expect(state.generateBodies[0]).toMatchObject({
        owner: 'octo', repo: 'demo', repo_type: 'github', branch: 'main',
    });
});

test('home add-form: existing default wiki does NOT block another branch (pivot)', async ({ page }) => {
    const state: StubState = { generateBodies: [] };
    // Branch-aware stubs: canonical echoes the requested branch; the cache is
    // complete ONLY for main, so the pivot branch is a clean slate.
    await page.route('**/api/branch/canonical', async (route: Route) => {
        const body = route.request().postDataJSON() as { branch?: string | null };
        const branch = (body.branch ?? '').trim() || 'main';
        await route.fulfill({
            status: 200, contentType: 'application/json',
            body: JSON.stringify({
                branch,
                repo_key: `github__octo__demo__b-${branch === 'main' ? 'deadbeef' : 'feedface'}__en`,
            }),
        });
    });
    await page.route('**/api/wiki/bootstrap?**', async (route: Route) => {
        const url = new URL(route.request().url());
        const isMain = url.searchParams.get('branch') === 'main';
        await route.fulfill({
            status: 200, contentType: 'application/json',
            body: isMain ? cacheBody(true) : 'null',
        });
    });
    await installCommonStubs(page, state);

    await page.goto(`${stack.frontendURL}/`);
    await page.getByTestId('add-context-repo-input').fill(REPO_URL);
    // The probe notice appears, but Continue is NOT blocked.
    await expect(page.getByTestId('add-context-open-existing')).toBeVisible({ timeout: 10_000 });
    await page.getByTestId('add-context-continue').click();
    await page.getByTestId('add-context-branch').fill('release/7.6');
    await Promise.all([
        page.waitForURL(/\/octo\/demo\?.*branch=release/, { timeout: 15_000 }),
        page.getByTestId('add-context-generate').click(),
    ]);
    expect(state.generateBodies).toHaveLength(1);
    expect(state.generateBodies[0]).toMatchObject({ branch: 'release/7.6' });
});

test('home add-form: COMPLETE exact-scope wiki blocks with "already exists" (no POST)', async ({ page }) => {
    const state: StubState = { generateBodies: [] };
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__demo__b-deadbeefcafebabe__en' },
        wikiCache: 'complete',
    }, state);

    await page.goto(`${stack.frontendURL}/`);
    await page.getByTestId('add-context-repo-input').fill(REPO_URL);
    await page.getByTestId('add-context-continue').click();
    await page.getByTestId('add-context-generate').click();
    await expect(page.getByTestId('add-context-exact-existing')).toBeVisible({ timeout: 10_000 });
    expect(state.generateBodies).toHaveLength(0);
});

test('home add-form: PARTIAL artifacts are NOT a completed collision — generate proceeds', async ({ page }) => {
    const state: StubState = { generateBodies: [] };
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__demo__b-deadbeefcafebabe__en' },
        wikiCache: 'partial',
    }, state);

    await page.goto(`${stack.frontendURL}/`);
    await page.getByTestId('add-context-repo-input').fill(REPO_URL);
    await page.getByTestId('add-context-continue').click();
    await Promise.all([
        page.waitForURL(/\/octo\/demo\?/, { timeout: 15_000 }),
        page.getByTestId('add-context-generate').click(),
    ]);
    expect(state.generateBodies).toHaveLength(1);
});

test('home add-form: canonical resolve failure → inline error, no navigation, no POST', async ({ page }) => {
    const state: StubState = { generateBodies: [] };
    await installStubs(page, {
        canonical: { detail: 'auth required', _status: 400 },
        wikiCache: null,
    }, state);

    await page.goto(`${stack.frontendURL}/`);
    await page.getByTestId('add-context-repo-input').fill('https://private.example.com/x/y');
    await page.getByTestId('add-context-continue').click();
    await page.getByTestId('add-context-generate').click();
    await expect(page.getByTestId('add-context-error')).toBeVisible({ timeout: 10_000 });
    await expect(page.getByTestId('add-context-error')).toContainText(/auth required/i);
    expect(new URL(page.url()).pathname).toBe('/');
    expect(state.generateBodies).toHaveLength(0);
});
