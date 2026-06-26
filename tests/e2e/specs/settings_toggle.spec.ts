/**
 * Auto Correction settings toggle (frontend ↔ backend).
 *
 * Verifies the SettingsMenu in the top nav: the gear opens the dropdown, the
 * Auto Correction toggle renders, clicking it PUTs /api/settings/auto-correction
 * and flips aria-checked, and the change persists when the menu is reopened
 * (i.e. the GET reflects the new value). See docs/CONFLICT_FEEDBACK_DESIGN.md.
 */
import { test, expect } from '@playwright/test';
import { startStack, type Stack } from '../fixtures/server';

test.describe('Auto Correction settings toggle', () => {
    let stack: Stack;
    test.beforeAll(async () => {
        // startStack uses an isolated distDir (.next-e2e-<port>), so the first
        // run cold-compiles via turbopack — give the hook room beyond the 60s
        // default or it flakes on a cold cache.
        test.setTimeout(180_000);
        stack = await startStack({ stub: 'instant_complete' });
    });
    test.afterAll(async () => {
        if (stack) await stack.stop();
    });

    test('gear opens panel, toggle PUTs + flips + persists', async ({ page }) => {
        await page.goto(stack.frontendURL);

        const gear = page.getByRole('button', { name: 'Settings' });
        await expect(gear).toBeVisible();

        // The initial GET must be SAME-ORIGIN (relative `/api/...` proxied by
        // next.config rewrites), NOT cross-origin via backendHttpUrl(). A
        // cross-origin call bakes NEXT_PUBLIC_BACKEND_PORT into the client
        // bundle and dies with ERR_CONNECTION_REFUSED on a stale port — the
        // "Could not load settings" bug. `includes()` alone would pass for the
        // old cross-origin URL too, so assert the origin explicitly.
        const [getResp] = await Promise.all([
            page.waitForResponse(r =>
                r.url().includes('/api/settings/auto-correction')
                && r.request().method() === 'GET'),
            gear.click(),
        ]);
        expect(getResp.ok()).toBeTruthy();
        expect(getResp.url().startsWith(stack.frontendURL)).toBeTruthy();

        const panel = page.getByTestId('settings-panel');
        await expect(panel).toBeVisible();
        await expect(page.getByText('Auto Correction')).toBeVisible();

        const toggle = page.getByTestId('auto-correction-toggle');
        await expect(toggle).toBeVisible();
        // Wait for the initial GET to settle the toggle out of its loading state.
        await expect(toggle).toBeEnabled();
        const before = await toggle.getAttribute('aria-checked');

        // Clicking the toggle must PUT the new value and flip aria-checked.
        const [putResp] = await Promise.all([
            page.waitForResponse(r =>
                r.url().includes('/api/settings/auto-correction')
                && r.request().method() === 'PUT'),
            toggle.click(),
        ]);
        expect(putResp.ok()).toBeTruthy();
        // Same-origin guard (see the GET note above): regress to cross-origin
        // and this fails even though the PUT still "works" in the test stack.
        expect(putResp.url().startsWith(stack.frontendURL)).toBeTruthy();
        const after = before === 'true' ? 'false' : 'true';
        await expect(toggle).toHaveAttribute('aria-checked', after);

        // Close (outside click), reopen — the GET must reflect the persisted value.
        await page.mouse.click(8, 400);
        await expect(panel).toBeHidden();
        await gear.click();
        await expect(page.getByTestId('auto-correction-toggle'))
            .toHaveAttribute('aria-checked', after);
    });
});
