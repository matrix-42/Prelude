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
        stack = await startStack({ stub: 'instant_complete' });
    });
    test.afterAll(async () => {
        if (stack) await stack.stop();
    });

    test('gear opens panel, toggle PUTs + flips + persists', async ({ page }) => {
        await page.goto(stack.frontendURL);

        const gear = page.getByRole('button', { name: 'Settings' });
        await expect(gear).toBeVisible();
        await gear.click();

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
