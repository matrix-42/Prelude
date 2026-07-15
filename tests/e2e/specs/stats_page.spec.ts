/**
 * E2E for /stats — the four-tab statistics dashboard over real seeded
 * analytics data (docs/STATISTICS_SPEC.md §6; real-env e2e coverage-review
 * must-fix: the UI itself, not just the /api/stats payloads).
 *
 * Stack: real backend + Next.js dev with PRELUDE_DIAG_TOKEN set on both
 * sides (the browser never holds the token — the Next proxy injects it).
 * Seeds two interactions through the REAL intake API, then walks every tab,
 * the interaction drawer, and URL tab persistence.
 */
import { test, expect } from '../fixtures/test';
import { randomUUID } from 'crypto';
import { type Stack } from '../fixtures/server';

let stack: Stack;

const IDENTITY = {
    repo_key: 'github__acme__shop__b-deadbeef__en',
    repo_name: 'shop', branch: 'main',
    installation_id: 'inst-ui-1', actor_id: 'actor-ui-1',
    git_name: 'Pat Dev', git_email: 'pat@acme.com',
    session_id: 'sess-ui-1', session_provenance: 'best_effort_local',
    skill_version: '2.0.0',
};

const Q1 = 'How does checkout tax get computed?';
const Q2 = 'Which service owns refunds?';

function ev(event_type: string, detail: object = {}) {
    return {
        event_id: randomUUID(), event_type,
        occurred_at: new Date().toISOString(),
        identity: IDENTITY, detail,
    };
}

async function post(url: string, body: object): Promise<void> {
    const res = await fetch(url, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body),
    });
    if (![200, 201, 202].includes(res.status)) {
        throw new Error(`${url} -> ${res.status}: ${await res.text()}`);
    }
}

async function seedInteraction(base: string, question: string,
                               outcome: string, answer: string) {
    const iid = randomUUID();
    await post(`${base}/api/analytics/interactions/start`, {
        event_id: randomUUID(), interaction_id: iid,
        occurred_at: new Date().toISOString(),
        identity: IDENTITY, question,
    });
    await post(`${base}/api/analytics/interactions/${iid}/events`, {
        events: [
            ev('sync.finished', { sync_outcome: 'refreshed' }),
            ev('context.used', { page_ids: ['billing__tax'] }),
        ],
    });
    await post(`${base}/api/analytics/interactions/${iid}/finish`, {
        event_id: randomUUID(),
        occurred_at: new Date().toISOString(),
        identity: IDENTITY, outcome,
        final_answer: answer,
        summary: { context_assisted: true },
    });
    return iid;
}

// Dedicated worker stack (fast-stats project) with PRELUDE_DIAG_TOKEN; asserts
// EXACTLY two seeded interactions, so it must own a fresh backend (not shared).
test.beforeAll(async ({ stack: s }) => {
    stack = s;
    await seedInteraction(stack.backendURL, Q1, 'completed',
        'Tax comes from the TaxService rate table.');
    await seedInteraction(stack.backendURL, Q2, 'conflict_found',
        'RefundService, but the wiki disagrees with source.');
});

test.describe('/stats — statistics dashboard', () => {
    test('overview renders headline metrics from real data', async ({ page }) => {
        await page.goto(`${stack.frontendURL}/stats`);
        await expect(page.getByTestId('stats-page')).toBeVisible();
        await expect(page.getByTestId('stats-range')).toBeVisible();
        const cards = page.getByTestId('headline-cards');
        await expect(cards).toBeVisible();
        // Data resolved (no placeholder ellipsis) and the seeded facts show.
        await expect(cards).not.toContainText('…', { timeout: 15_000 });
        await expect(cards).toContainText('Interactions');
        // Activity chart renders bars + legend from the seeded interactions.
        const chart = page.getByTestId('activity-chart');
        await expect(chart).toBeVisible();
        await expect(chart).toContainText('Interactions');
        await expect(chart).toContainText('peak');
        // Sync outcomes panel reflects the two seeded refreshed syncs.
        await expect(page.getByText('refreshed').first()).toBeVisible();
    });

    test('adoption tab: actors, installations, repos tables', async ({ page }) => {
        await page.goto(`${stack.frontendURL}/stats`);
        await page.getByTestId('stats-tab-adoption').click();
        for (const tid of ['actors-table', 'installations-table', 'repos-table']) {
            const table = page.getByTestId(tid);
            await expect(table).toBeVisible();
            await expect(table.locator('tbody tr').first())
                .toBeVisible({ timeout: 15_000 });
        }
        await expect(page.getByTestId('repos-table')).toContainText('shop');
    });

    test('delivery tab: interactions table opens the event-chain drawer',
         async ({ page }) => {
        await page.goto(`${stack.frontendURL}/stats?tab=delivery`);
        const table = page.getByTestId('interactions-table');
        await expect(table).toBeVisible();
        await expect(table.locator('tbody tr')).toHaveCount(2, {
            timeout: 15_000 });
        await table.locator('tbody tr').first().click();
        const drawer = page.getByTestId('interaction-drawer');
        await expect(drawer).toBeVisible();
        // The raw question lives in the drawer (one of the two seeds).
        await expect(drawer.getByText(/checkout tax|owns refunds/))
            .toBeVisible({ timeout: 15_000 });
        await expect(drawer).toContainText('Pages used');
    });

    test('questions tab renders captured questions; tab survives reload',
         async ({ page }) => {
        await page.goto(`${stack.frontendURL}/stats`);
        await page.getByTestId('stats-tab-questions').click();
        const table = page.getByTestId('questions-table');
        await expect(table).toBeVisible();
        await expect(table.locator('tbody tr').first())
            .toBeVisible({ timeout: 15_000 });
        // URL carries the tab (history.replaceState) and survives reload.
        await expect.poll(() => page.url()).toContain('tab=questions');
        await page.reload();
        await expect(page.getByTestId('questions-table')).toBeVisible();
    });
});
