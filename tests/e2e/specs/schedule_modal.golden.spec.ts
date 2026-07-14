/**
 * Auto-update SCHEDULE MODAL golden E2E (backlog #15).
 *
 * Drives the redesigned AutoUpdateCard schedule-modal contract end-to-end
 * against a REAL backend (real job store / executor / scheduler / storage /
 * schedule PUT+GET) with the `instant_complete` stub LLM (zero tokens), and
 * a real local git repo created inside the spawned stack's tmpHome. It
 * mirrors golden_flow's onboarding + wiki-seed to reach a generated repo
 * page, then focuses entirely on the schedule modal:
 *
 *   1. Reach a generated repo page (onboard via home form + Generate Context
 *      modal, then seed the wiki pages the stub does not write — same
 *      POST /api/wiki_cache storage writer golden_flow uses).
 *   2. Expand the collapsed auto-update control (`auto-update-toggle`); the
 *      panel (`auto-update-card`) opens in the OFF state.
 *   3. "Enable auto-update" opens the cadence editor in a MODAL
 *      (role=dialog "Update schedule", containing `schedule-editor`). Pick a
 *      DISTINCTIVE daily time, Save; assert the modal CLOSES, the schedule is
 *      PERSISTED server-side (GET /api/schedules: enabled STALE_UPDATE row
 *      for this repo_key with the exact cron), the card flips to active, and
 *      the collapsed trigger label shows the cadence.
 *   4. Reload (fresh mount) — the persisted cadence still shows on the
 *      collapsed trigger, proving server-side persistence, not stale FE state.
 *   5. "Edit schedule" reopens the modal PREFILLED from the saved cron;
 *      MUTATE the time in the form, then Cancel — assert the modal closes and
 *      the server schedule is UNCHANGED (Cancel truly discards; this is the
 *      main anti-false-green guard).
 *   6. Escape and backdrop-click each close the modal without change.
 *
 * STUB BOUNDARY: `instant_complete` completes GENERATE_WIKI through the real
 * lifecycle but writes no pages, so step 1 seeds them via the product's own
 * legacy storage writer (POST /api/wiki_cache). Everything the modal touches
 * — schedule PUT/GET, upsert, cron validation — runs the REAL backend path;
 * no schedule state is stubbed.
 */
import { execSync } from 'child_process';
import { mkdirSync, rmSync, writeFileSync } from 'fs';
import { join } from 'path';
import { test, expect } from '@playwright/test';
import { startStack, type Stack } from '../fixtures/server';

/** Same env hygiene as golden_flow's makeTmpGitRepo. */
function gitOpts(cwd: string) {
    return {
        cwd,
        stdio: 'pipe' as const,
        env: {
            ...process.env,
            GIT_AUTHOR_NAME: 'Tester',
            GIT_AUTHOR_EMAIL: 'test@example.com',
            GIT_COMMITTER_NAME: 'Tester',
            GIT_COMMITTER_EMAIL: 'test@example.com',
        },
    };
}

function makeTmpGitRepo(parentDir: string, name: string): string {
    const path = join(parentDir, name);
    mkdirSync(path, { recursive: true });
    writeFileSync(join(path, 'README.md'), `# ${name}\n\nA tiny repo for the schedule-modal E2E.\n`);
    mkdirSync(join(path, 'src'), { recursive: true });
    writeFileSync(join(path, 'src', 'main.py'), 'def main():\n    pass\n');
    const opts = gitOpts(path);
    execSync('git init -q -b main', opts);
    execSync('git config commit.gpgsign false', opts);
    execSync('git add .', opts);
    execSync('git commit -q -m initial --allow-empty', opts);
    return path;
}

interface JobRow {
    job_id: string;
    job_type: string;
    status: string;
}

interface ScheduleRow {
    job_type: string;
    repo_key: string;
    cron: string;
    enabled: boolean;
}

test.describe('golden: auto-update schedule modal (enable -> save -> persist -> edit -> cancel)', () => {
    let stack: Stack;
    let repoPath: string;
    /** Canonical 5-part repo_key, resolved in step 1 via /api/branch/canonical. */
    let repoKey = '';

    // Home form parses an absolute path as owner='local', repo=<basename>.
    const owner = 'local';
    const repo = 'schedule-repo';
    const language = 'en';
    const branchName = 'main';
    const pageContent = '# Schedule Architecture\n\nThe service reads from the ORDERS queue.\n';

    // A distinctive daily time — NOT the modal's off-state default of 02:00
    // (initialCron "0 2 * * *"), so a save that silently kept the default
    // instead of our choice would be caught.
    const DAILY_TIME = '09:15';
    const EXPECTED_CRON = '15 9 * * *';           // compose(): "m h * * *"
    // U45/U48: cadence renders in the drawer's status line ('Daily at
    // 09:15 · next run …'); the old 'Auto-update ·' prefix is gone.
    const EXPECTED_LABEL = /Daily at 09:15/;
    // A second time used only to MUTATE the form before Cancel/Escape/backdrop,
    // to prove those paths discard without persisting.
    const MUTATED_TIME = '11:30';

    const repoViewURL = () =>
        `${stack.frontendURL}/${owner}/${repo}` +
        `?type=local&local_path=${encodeURIComponent(repoPath)}` +
        `&language=${language}`;

    async function listJobs(): Promise<JobRow[]> {
        const r = await fetch(
            `${stack.backendURL}/api/jobs?repo_key=${encodeURIComponent(repoKey)}&limit=50`,
        );
        expect(r.ok).toBe(true);
        return (await r.json()) as JobRow[];
    }

    async function countJobs(jobType: string, status: string): Promise<number> {
        return (await listJobs())
            .filter((j) => j.job_type === jobType && j.status === status).length;
    }

    /** The STALE_UPDATE schedule for this repo_key, straight from the backend. */
    async function staleSchedule(): Promise<ScheduleRow | undefined> {
        const r = await fetch(`${stack.backendURL}/api/schedules`);
        expect(r.ok).toBe(true);
        const rows = (await r.json()) as ScheduleRow[];
        return rows.find((s) => s.job_type === 'STALE_UPDATE' && s.repo_key === repoKey);
    }

    /**
     * Seed the wiki PAGES on disk via the backend's own legacy save endpoint
     * (POST /api/wiki_cache) — the exact storage-layout writer the product
     * ships. The AutoUpdateCard only mounts once pages exist and the canonical
     * key is resolved, and instant_complete writes none.
     */
    async function seedWikiPages(): Promise<void> {
        const pageObj = {
            id: 'page-1',
            title: 'Schedule Architecture',
            content: pageContent,
            filePaths: ['README.md'],
            importance: 'high',
            relatedPages: [],
        };
        const res = await fetch(`${stack.backendURL}/api/wiki_cache`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                repo: { owner, repo, type: 'local', token: null, localPath: repoPath, repoUrl: null },
                language,
                branch: branchName,
                wiki_structure: {
                    id: 'schedule-wiki',
                    title: 'Schedule Repo Wiki',
                    description: 'Seeded by the schedule-modal E2E (stub LLM writes no pages)',
                    pages: [pageObj],
                    sections: [],
                    rootSections: [],
                },
                generated_pages: { 'page-1': pageObj },
                provider: 'claude-code-subscription',
                model: 'sonnet',
            }),
        });
        expect(res.ok).toBe(true);
    }

    test.beforeAll(async () => {
        stack = await startStack({ stub: 'instant_complete' });
        const reposParent = join(stack.tmpHome, 'prelude-e2e-repos');
        mkdirSync(reposParent, { recursive: true });
        repoPath = makeTmpGitRepo(reposParent, repo);
    });

    test.afterAll(async () => {
        if (stack) await stack.stop();
        // fixtures/server.ts stop() leaves tmpHome behind on purpose; this
        // spec owns its stack, so clean up its temp HOME here.
        if (stack?.tmpHome) {
            rmSync(stack.tmpHome, { recursive: true, force: true });
        }
    });

    test('enable via modal -> save persists -> edit reopens prefilled -> cancel/escape/backdrop discard', async ({ page }) => {
        test.setTimeout(240_000);

        // ================================================================
        // ---- 1. REACH A GENERATED REPO PAGE (onboard + seed)
        // ================================================================
        // Step L flow: composer -> /new -> Generate (POST-then-navigate).
        await page.goto(stack.frontendURL);
        // U17: the home form is ALWAYS open — fill it directly (no /new).
        await page.getByTestId('add-context-repo-input').fill(repoPath);
        await page.getByTestId('add-context-continue').click();
        await page.getByTestId('add-context-generate').click();
        await page.waitForURL(new RegExp(`/${owner}/${repo}\\?.*[?&]branch=`), { timeout: 30_000 });
        expect(page.url()).not.toContain('onboard=1');
        await expect(page.getByTestId('generation-modal')).toHaveCount(0, { timeout: 30_000 });

        // Resolve the canonical 5-part repo_key exactly as the FE does.
        const canonRes = await fetch(`${stack.frontendURL}/api/branch/canonical`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                repo_type: 'local', owner, repo, language,
                branch: null, repo_url: null, local_path: repoPath, token: null,
            }),
        });
        expect(canonRes.ok).toBe(true);
        const canon = await canonRes.json();
        expect(canon.branch).toBe(branchName);
        expect(canon.repo_key).toMatch(
            new RegExp(`^local__${owner}__${repo}__b-[0-9a-f]+__${language}$`),
        );
        repoKey = canon.repo_key;

        await expect.poll(async () => countJobs('GENERATE_WIKI', 'COMPLETED'), {
            message: 'GENERATE_WIKI job did not reach COMPLETED',
            timeout: 30_000,
        }).toBeGreaterThanOrEqual(1);

        // STUB BOUNDARY: seed the pages the stub did not write, then load the
        // repo page (canonicalize effect re-adds ?branch=).
        await seedWikiPages();
        await page.goto(repoViewURL());
        // U1 (2026-07-13): repo pages run the sidebar in CONTEXT MODE — the
        // top-nav is hidden there; assert the shell via the sidebar root.
        await expect(page.getByTestId('app-sidebar')).toBeVisible({ timeout: 30_000 });
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });
        await expect(
            page.getByRole('heading', { name: 'Schedule-repo' }).first(),
        ).toBeVisible({ timeout: 30_000 });

        // No schedule should exist yet — the modal will CREATE it (upsert).
        expect(await staleSchedule()).toBeUndefined();

        // ================================================================
        // ---- 2. EXPAND THE COLLAPSED AUTO-UPDATE CONTROL (off state)
        // ================================================================
        const toggle = page.getByTestId('auto-update-toggle');
        await expect(toggle).toBeVisible({ timeout: 15_000 });
        // U45/U48: the toggle is now the compact "Update" button; the ON/OFF
        // verdict + cadence live in the drawer it opens.
        await expect(toggle).toContainText(/Update/);

        const card = page.getByTestId('auto-update-card');
        if (!(await card.isVisible())) {
            await toggle.click();
        }
        await expect(card).toBeVisible({ timeout: 15_000 });
        // Off state: the drawer label says so.
        await expect(card).toContainText(/AUTO-UPDATE · OFF/i);
        await expect(card).toHaveAttribute('data-state', 'off');
        // Off panel exposes "Enable auto-update", NOT the active 2x2 actions.
        await expect(page.getByTestId('enable-auto-update')).toBeVisible();
        await expect(page.getByTestId('edit-schedule')).toHaveCount(0);

        // ================================================================
        // ---- 3. ENABLE -> MODAL -> PICK DAILY TIME -> SAVE -> PERSIST
        // ================================================================
        await page.getByTestId('enable-auto-update').click();

        // The cadence editor opens in a MODAL (role=dialog "Update schedule").
        const dialog = page.getByRole('dialog', { name: 'Update schedule' });
        await expect(dialog).toBeVisible({ timeout: 10_000 });
        await expect(dialog.getByRole('heading', { name: 'Update schedule' })).toBeVisible();
        const editor = page.getByTestId('schedule-editor');
        await expect(editor).toBeVisible();

        // Pick a DISTINCTIVE daily cadence + time.
        await page.getByTestId('cadence-daily').check();
        await expect(page.getByTestId('cadence-daily')).toBeChecked();
        await page.getByTestId('daily-time').fill(DAILY_TIME);
        // The editor previews the composed cron — sanity-check before saving.
        await expect(dialog.getByText(EXPECTED_CRON)).toBeVisible();

        await page.getByTestId('schedule-save').click();

        // Modal CLOSES on save.
        await expect(page.getByTestId('schedule-editor')).toHaveCount(0, { timeout: 15_000 });
        await expect(dialog).toHaveCount(0);

        // Schedule PERSISTED server-side (the real anti-false-green check).
        await expect.poll(async () => (await staleSchedule()) ?? null, {
            message: 'STALE_UPDATE schedule was not persisted after Save',
            timeout: 15_000,
        }).not.toBeNull();
        const saved = await staleSchedule();
        expect(saved?.cron).toBe(EXPECTED_CRON);
        expect(saved?.enabled).toBe(true);

        // Card flips to active; the collapsed trigger shows the cadence.
        await expect(card).toHaveAttribute('data-state', 'active', { timeout: 15_000 });
        await expect(page.getByTestId('auto-update-card')).toContainText(EXPECTED_LABEL, { timeout: 15_000 });

        // ================================================================
        // ---- 4. RELOAD: persisted cadence survives a fresh mount
        // ================================================================
        await page.goto(repoViewURL());
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });
        const toggleAfterReload = page.getByTestId('auto-update-toggle');
        await expect(toggleAfterReload).toBeVisible({ timeout: 15_000 });
        if (!(await page.getByTestId('auto-update-card').isVisible())) {
            await toggleAfterReload.click();
        }
        await expect(page.getByTestId('auto-update-card')).toHaveAttribute('data-state', 'active');
        // The drawer reflects the PERSISTED cadence (server truth, not stale
        // in-memory FE state).
        await expect(page.getByTestId('auto-update-card')).toContainText(EXPECTED_LABEL, { timeout: 15_000 });

        // ================================================================
        // ---- 5. EDIT reopens the modal PREFILLED; MUTATE + CANCEL discards
        // ================================================================
        await page.getByTestId('edit-schedule').click();
        const editDialog = page.getByRole('dialog', { name: 'Update schedule' });
        await expect(editDialog).toBeVisible({ timeout: 10_000 });
        await expect(page.getByTestId('schedule-editor')).toBeVisible();
        // Prefilled from the SAVED cron.
        await expect(page.getByTestId('cadence-daily')).toBeChecked();
        await expect(page.getByTestId('daily-time')).toHaveValue(DAILY_TIME);

        // Mutate the form, then Cancel — the change must NOT persist.
        await page.getByTestId('daily-time').fill(MUTATED_TIME);
        await expect(editDialog.getByText('30 11 * * *')).toBeVisible();
        await page.getByTestId('schedule-cancel-edit').click();

        await expect(page.getByTestId('schedule-editor')).toHaveCount(0, { timeout: 10_000 });
        await expect(editDialog).toHaveCount(0);
        // Server schedule UNCHANGED — Cancel discarded the edit.
        const afterCancel = await staleSchedule();
        expect(afterCancel?.cron).toBe(EXPECTED_CRON);
        expect(afterCancel?.enabled).toBe(true);
        // Card still active; drawer label unchanged.
        await expect(page.getByTestId('auto-update-card')).toContainText(EXPECTED_LABEL);

        // ================================================================
        // ---- 6. ESCAPE and BACKDROP close the modal without change
        // ================================================================
        // 6a. Escape: reopen prefilled from the saved cron, MUTATE the form
        //     (so a close path that wrongly saved would be caught), then bail
        //     via Escape. Assert BOTH the editor and the dialog shell are gone
        //     (an empty-shell regression must not false-green), and that the
        //     server schedule is unchanged.
        await page.getByTestId('edit-schedule').click();
        const escDialog = page.getByRole('dialog', { name: 'Update schedule' });
        await expect(escDialog).toBeVisible({ timeout: 10_000 });
        await expect(page.getByTestId('schedule-editor')).toBeVisible();
        await expect(page.getByTestId('daily-time')).toHaveValue(DAILY_TIME); // prefilled from saved
        await page.getByTestId('daily-time').fill(MUTATED_TIME);
        await expect(escDialog.getByText('30 11 * * *')).toBeVisible();
        await page.keyboard.press('Escape');
        await expect(page.getByTestId('schedule-editor')).toHaveCount(0, { timeout: 10_000 });
        await expect(page.getByRole('dialog', { name: 'Update schedule' })).toHaveCount(0);
        const afterEsc = await staleSchedule();
        expect(afterEsc?.cron).toBe(EXPECTED_CRON);
        expect(afterEsc?.enabled).toBe(true);

        // 6b. Backdrop click: the fixed inset-0 overlay is the dialog's parent;
        //     the dialog itself stops propagation, so a corner click hits the
        //     backdrop and closes it. MUTATE first (same as Escape) so this
        //     path proves DISCARD and not merely closure — a broken backdrop
        //     that saved the shown value would otherwise false-green.
        await page.getByTestId('edit-schedule').click();
        const backdropDialog = page.getByRole('dialog', { name: 'Update schedule' });
        await expect(backdropDialog).toBeVisible({ timeout: 10_000 });
        await expect(page.getByTestId('daily-time')).toHaveValue(DAILY_TIME); // prefilled from saved
        await page.getByTestId('daily-time').fill(MUTATED_TIME);
        await expect(backdropDialog.getByText('30 11 * * *')).toBeVisible();
        await backdropDialog.locator('xpath=..').click({ position: { x: 5, y: 5 } });
        await expect(page.getByTestId('schedule-editor')).toHaveCount(0, { timeout: 10_000 });
        await expect(page.getByRole('dialog', { name: 'Update schedule' })).toHaveCount(0);

        // Settle then re-read. The close paths fire NO PUT, but a regression
        // that fired a fire-and-forget write on close would land within this
        // window and be caught here — proving the absence of a side-effect
        // needs a bounded wait, not an instant assert (codex review 2026-07-10).
        await page.waitForTimeout(750);
        const afterBackdrop = await staleSchedule();
        expect(afterBackdrop?.cron).toBe(EXPECTED_CRON);
        expect(afterBackdrop?.enabled).toBe(true);
    });
});
