/**
 * Auto Correction settings toggle (frontend ↔ backend).
 *
 * Verifies the SettingsMenu in the top nav: the gear opens the dropdown, the
 * Auto Correction toggle renders, clicking it PUTs /api/settings/auto-correction
 * and flips aria-checked, and the change persists when the menu is reopened
 * (i.e. the GET reflects the new value). See docs/CONFLICT_FEEDBACK_DESIGN.md.
 */
import { test, expect } from '../fixtures/test';
import { type Stack } from '../fixtures/server';

test.describe('Auto Correction settings toggle', () => {
    // Shared instant_complete worker stack (fast-instant project). Real-backend
    // spec (no route interception) → base fixtures/test (no API guard).
    let stack: Stack;
    test.beforeAll(async ({ stack: s }) => {
        stack = s;
    });

    // The toggle mutates a GLOBAL backend setting; on a shared stack we must
    // restore it so a later spec never inherits the flipped value. fetch does
    // NOT throw on 4xx/5xx, so validate explicitly and FAIL CLOSED — keep
    // `original` set until a restore actually succeeds (codex CR-003).
    let original: boolean | null = null;
    test.afterEach(async () => {
        if (original === null) return;
        const res = await fetch(`${stack.backendURL}/api/settings/auto-correction`, {
            method: 'PUT',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ enabled: original }),
        });
        expect(res.ok, `restore of auto-correction failed (HTTP ${res.status})`).toBeTruthy();
        const body = await res.json();
        expect(body.enabled).toBe(original);
        original = null;
    });

    test('gear opens panel, toggle PUTs + flips + persists', async ({ page }) => {
        // Capture the pre-test value so afterEach can restore it — validate the
        // GET so a bad capture can't silently disable the restore.
        const getRes = await fetch(`${stack.backendURL}/api/settings/auto-correction`);
        expect(getRes.ok, `initial GET failed (HTTP ${getRes.status})`).toBeTruthy();
        const cur = (await getRes.json()).enabled;
        expect(typeof cur).toBe('boolean');
        original = cur;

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
