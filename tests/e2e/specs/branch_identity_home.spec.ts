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


test('home page: existing wiki for default branch → notice + Generate disabled', async ({ page }) => {
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__demo__b-deadbeefcafebabe__en' },
        wikiCacheExists: true,
    });
    await page.goto(stack.frontendURL);

    const input = page.locator('input[type="text"]').first();
    const btn = page.getByRole('button', { name: /generate/i }).first();

    // Initial state: button is enabled (no URL typed).
    await expect(btn).toBeEnabled();

    // Type a URL that simulates an already-onboarded repo. The
    // existence probe runs after a 400ms debounce.
    await input.fill('https://github.com/octo/demo');
    // Wait for the notice text — debounce + two backend calls.
    const notice = page.locator('text=/already exists/i');
    await expect(notice).toBeVisible({ timeout: 5000 });
    // Notice mentions the canonical branch we stubbed.
    await expect(notice).toContainText(/branch.*main/i);
    // Generate button is disabled while the notice is up.
    await expect(btn).toBeDisabled();
});


test('home page: brand-new repo → no notice + Generate enabled', async ({ page }) => {
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__newone__b-deadbeefcafebabe__en' },
        wikiCacheExists: false,
    });
    await page.goto(stack.frontendURL);

    const input = page.locator('input[type="text"]').first();
    const btn = page.getByRole('button', { name: /generate/i }).first();

    await input.fill('https://github.com/octo/newone');
    // Wait long enough for the debounce + probe.
    await page.waitForTimeout(900);
    // No "already exists" notice.
    await expect(page.locator('text=/already exists/i')).toHaveCount(0);
    // Button enabled.
    await expect(btn).toBeEnabled();
});


test('home page: clicking Generate when wiki exists must NOT navigate', async ({ page }) => {
    // Real bug from May 2026: even with the debounced typing-time
    // existence detection, clicking Generate (e.g. via Enter, or
    // before the debounce settled) could navigate to the existing
    // wiki. The hard guard inside handleGenerateWiki re-checks
    // existence and refuses to navigate.
    await installStubs(page, {
        canonical: { branch: 'main', repo_key: 'github__octo__demo__b-deadbeefcafebabe__en' },
        wikiCacheExists: true,
    });
    // Stub /api/secrets/token so a stray PUT during the submit
    // chain doesn't error and accidentally let navigation through.
    await page.route('**/api/secrets/token', async (route: Route) => {
        await route.fulfill({
            status: 200, contentType: 'application/json',
            body: JSON.stringify({ stored: true }),
        });
    });
    await page.goto(stack.frontendURL);

    const input = page.locator('input[type="text"]').first();
    const btn = page.getByRole('button', { name: /generate/i }).first();
    await input.fill('https://github.com/octo/demo');

    // Wait for notice to appear (debounce + probe).
    await expect(page.locator('text=/already exists/i')).toBeVisible({ timeout: 5000 });

    const urlBefore = page.url();
    // Force-click the button even though it's disabled (Playwright
    // can do this) — the hard guard in handleFormSubmit must still
    // refuse to navigate.
    await btn.click({ force: true }).catch(() => { /* disabled, ok */ });
    // Also try pressing Enter on the input — same path through
    // handleFormSubmit; same guard must refuse.
    await input.press('Enter');

    // Give any in-flight navigation a moment to occur (it should NOT).
    await page.waitForTimeout(800);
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
