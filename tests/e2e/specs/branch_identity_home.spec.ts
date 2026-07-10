/**
 * E2E for the home page's branch-as-identity affordances.
 *
 * Covers the regression set surfaced May 2026:
 *  1. Same-repo-existing-wiki detection: typing a URL whose
 *     (repo, default-branch) pair already has a wiki must show a
 *     notice under the input AND grey out the Generate button.
 *  2. Clean-slate URL must leave the button enabled.
 *  3. The notice is branch-aware: an existing wiki for the
 *     `main` branch must NOT block onboarding `release/7.6`
 *     of the same repo (the user can switch in the regen modal).
 *
 * The home page chains two real backend calls
 * (/api/branch/canonical → /api/wiki_cache?branch=…). Both are
 * route-stubbed here so the test is deterministic and doesn't
 * depend on a real git remote being reachable.
 */
import { test, expect, type Route } from '@playwright/test';
import { startStack, type Stack } from '../fixtures/server';

let stack: Stack;

test.beforeAll(async () => {
    stack = await startStack({ stub: 'instant_complete' });
});
test.afterAll(async () => {
    if (stack) await stack.stop();
});


type Probe = {
    canonical: { branch: string; repo_key: string } | { detail: string; _status?: number };
    wikiCacheExists: boolean;
};

/** Install route stubs simulating both probe responses the home
 *  page's existence-detection chains. */
async function installStubs(page: import('@playwright/test').Page, probe: Probe) {
    // /api/branch/canonical: success or error.
    await page.route('**/api/branch/canonical', async (route: Route) => {
        if ('repo_key' in probe.canonical) {
            await route.fulfill({
                status: 200,
                contentType: 'application/json',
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
    // /api/wiki_cache?owner=…&branch=…: returns either the wiki body
    // (existence detected) or null (no wiki).
    await page.route('**/api/wiki_cache?**', async (route: Route) => {
        if (probe.wikiCacheExists) {
            await route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify({
                    wiki_structure: { id: 'w', title: 'T', description: 'd', pages: [] },
                    generated_pages: { p: { id: 'p', title: 'P', content: '#' } },
                    repo: { owner: 'octo', repo: 'demo', type: 'github', localPath: null, repoUrl: null },
                    language: 'en',
                    provider: 'claude-code-subscription',
                    model: 'sonnet',
                }),
            });
        } else {
            await route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: 'null',
            });
        }
    });
    // Other backend calls the home page may fire — return empty so
    // they don't pollute the test (auth, processed-projects, etc.).
    await page.route('**/api/auth/status', async (route: Route) => {
        await route.fulfill({
            status: 200, contentType: 'application/json',
            body: JSON.stringify({ enabled: false }),
        });
    });
    await page.route('**/api/processed_projects', async (route: Route) => {
        await route.fulfill({
            status: 200, contentType: 'application/json', body: '[]',
        });
    });
    await page.route('**/api/lang/config', async (route: Route) => {
        await route.fulfill({
            status: 200, contentType: 'application/json',
            body: JSON.stringify({ default: 'en', supported_languages: ['en'] }),
        });
    });
}


test('home page: existing wiki → collision-fork shows two action buttons', async ({ page }) => {
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__demo__b-deadbeefcafebabe__en' },
        wikiCacheExists: true,
    });
    await page.goto(stack.frontendURL);

    const input = page.locator('input[type="text"]').first();

    // Type a URL that simulates an already-onboarded repo. The
    // existence probe runs after a 400ms debounce.
    await input.fill('https://github.com/octo/demo');

    // Wait for the collision fork (notice + two action buttons).
    const fork = page.locator('text=/already onboarded/i');
    await expect(fork).toBeVisible({ timeout: 5000 });
    // Copy updated by the subfolder-scoped-wiki feature: subfolders joined
    // branches as identity dimensions ("Branches and subfolders are
    // separate wikis."). Pre-existing spec drift, repaired 2026-07-09.
    await expect(fork).toContainText(/branches and subfolders are separate wikis/i);

    // Both actions present.
    const viewBtn = page.getByRole('button', { name: /open existing wiki/i });
    const onboardBtn = page.getByRole('button', { name: /onboard another branch/i });
    await expect(viewBtn).toBeVisible();
    await expect(onboardBtn).toBeVisible();

    // "Onboard another branch" no longer navigates with
    // intent=generate + focus=branch: the committed pivot-mode redesign
    // (present at HEAD) reveals an INLINE branch input on the home page
    // instead (setPivotMode(true) → #home-pivot-branch, Enter submits via
    // handleGenerateWiki with the typed branch). Pre-existing spec drift,
    // repaired 2026-07-09. The full pivot NAVIGATION is not pinned here —
    // it needs a branch-aware canonical/wiki_cache stub (this spec's stub
    // always returns the same repo_key + cache hit, which re-collides).
    await onboardBtn.click();
    const pivotInput = page.locator('#home-pivot-branch');
    await expect(pivotInput).toBeVisible();
    await expect(pivotInput).toBeFocused();          // autoFocus contract
    await expect(page.locator('text=/new branch name/i')).toBeVisible();
    // Still on the home page — pivot mode is inline, not a navigation.
    expect(page.url()).not.toContain('/octo/demo');
});


test('home page: brand-new repo → no collision fork + Generate enabled', async ({ page }) => {
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__newone__b-deadbeefcafebabe__en' },
        wikiCacheExists: false,
    });
    await page.goto(stack.frontendURL);

    const input = page.locator('input[type="text"]').first();
    const btn = page.getByRole('button', { name: /^generate/i }).first();

    await input.fill('https://github.com/octo/newone');
    // Wait long enough for the debounce + probe.
    await page.waitForTimeout(900);
    // No collision fork.
    await expect(page.locator('text=/already onboarded/i')).toHaveCount(0);
    // Button enabled (never disabled by collision fork now).
    await expect(btn).toBeEnabled();
});


test('home page: clicking Generate when wiki exists surfaces the fork (no auto-nav)', async ({ page }) => {
    // Real bug: even with the debounced typing-time detection,
    // clicking Generate (e.g. before debounce settled, or after the
    // probe silently bailed on a private remote) used to navigate
    // straight to the existing wiki. The hard guard inside
    // handleGenerateWiki re-checks existence and surfaces the fork
    // affordance instead.
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__demo__b-deadbeefcafebabe__en' },
        wikiCacheExists: true,
    });
    await page.route('**/api/secrets/token', async (route: Route) => {
        await route.fulfill({
            status: 200, contentType: 'application/json',
            body: JSON.stringify({ stored: true }),
        });
    });
    await page.goto(stack.frontendURL);

    const input = page.locator('input[type="text"]').first();
    const btn = page.getByRole('button', { name: /^generate/i }).first();
    await input.fill('https://github.com/octo/demo');

    const urlBefore = page.url();
    await btn.click();
    // Fork should appear (re-hydrated by the submit-time guard) and
    // no navigation occurred.
    await expect(page.locator('text=/already onboarded/i')).toBeVisible({ timeout: 5000 });
    expect(page.url()).toBe(urlBefore);
});


test('home page: canonical resolve fails (private repo, no token) → no notice, button enabled', async ({ page }) => {
    // When canonical resolve returns non-ok (e.g., private remote
    // without auth), the existence-detection effect bails out
    // silently — the user can still click Generate and provide
    // a token / branch downstream.
    await installStubs(page, {
        canonical: { detail: 'auth required', _status: 400 },
        wikiCacheExists: false,
    });
    await page.goto(stack.frontendURL);

    const input = page.locator('input[type="text"]').first();
    const btn = page.getByRole('button', { name: /generate/i }).first();

    await input.fill('https://private.example.com/x/y');
    await page.waitForTimeout(900);
    await expect(page.locator('text=/already exists/i')).toHaveCount(0);
    await expect(btn).toBeEnabled();
});
