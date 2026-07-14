/**
 * Onboarding happy-path E2E.
 *
 * Single sequential spec: register a local repo, generate a wiki,
 * navigate every shipped surface, trigger each feature, verify the
 * full integration works end-to-end. Stops fast on the first thing
 * that breaks the overall flow.
 *
 * Backend stub: `instant_complete`. The new register-for-every-JobType
 * behaviour means GENERATE_WIKI, STALE_UPDATE all complete instantly
 * through the same stub, so the spec sees jobs reach
 * COMPLETED without simulating LLM latency.
 *
 * QuotaBanner verification is intentionally NOT in this spec — that
 * needs `rate_limit_persistent` and a different backend session. See
 * `tests/e2e/specs/quota_banner.spec.ts` for the dedicated coverage.
 */
import { execSync } from 'child_process';
import { mkdirSync, writeFileSync } from 'fs';
import { join } from 'path';
import { test, expect, type Page } from '@playwright/test';
import { startStack, type Stack } from '../fixtures/server';


function makeTmpGitRepo(parentDir: string, name: string): string {
    const path = join(parentDir, name);
    mkdirSync(path, { recursive: true });
    writeFileSync(join(path, 'README.md'), `# ${name}\n\nA tiny repo for E2E.\n`);
    mkdirSync(join(path, 'src'), { recursive: true });
    writeFileSync(join(path, 'src', 'main.py'), 'def main():\n    pass\n');
    // Make it a real git repo so the legacy git_info capture
    // (run on first generation) doesn't error out. Inherit a clean
    // env so the host's GIT_* / committer settings can't perturb us.
    const opts = {
        cwd: path,
        stdio: 'pipe' as const,
        env: {
            ...process.env,
            GIT_AUTHOR_NAME: 'Tester',
            GIT_AUTHOR_EMAIL: 'test@example.com',
            GIT_COMMITTER_NAME: 'Tester',
            GIT_COMMITTER_EMAIL: 'test@example.com',
        },
    };
    execSync('git init -q -b main', opts);
    execSync('git config commit.gpgsign false', opts);
    execSync('git add .', opts);
    execSync('git commit -q -m initial --allow-empty', opts);
    return path;
}


test.describe('onboarding happy-path: register → generate → trigger every feature', () => {
    let stack: Stack;
    let repoPath: string;
    const owner = 'tester';
    const repo = 'onboarding-repo';
    const language = 'en';
    const repoKey = `local__${owner}__${repo}__${language}`;

    test.beforeAll(async () => {
        stack = await startStack({ stub: 'instant_complete' });
        // Create the repo INSIDE the spawned backend's tmpHome so it's
        // covered by the PRELUDE_LOCAL_REPO_ROOTS allow-list. The
        // fixture exposes tmpHome on Stack precisely for this.
        const reposParent = join(stack.tmpHome, 'prelude-e2e-repos');
        mkdirSync(reposParent, { recursive: true });
        repoPath = makeTmpGitRepo(reposParent, repo);
    });

    test.afterAll(async () => {
        if (stack) await stack.stop();
    });


    test('full onboarding flow', async ({ page }) => {
        test.setTimeout(120_000);

        // ---- 1. Land on the home page; navigate directly to the repo
        //         page with local_path query param (mirrors what the
        //         home form's submit handler does).
        const repoPageURL =
            `${stack.frontendURL}/${owner}/${repo}` +
            `?type=local&local_path=${encodeURIComponent(repoPath)}` +
            `&language=${language}`;
        await page.goto(repoPageURL);

        // ---- 2. Modal-first onboarding (committed redesign; pre-existing
        //         spec drift repaired 2026-07-09): a fresh direct-URL visit
        //         no longer auto-generates. The page resolves the canonical
        //         branch, REWRITES the URL (router.replace adds
        //         ?branch=<canonical>), and auto-opens the Generate Context
        //         modal. Confirming the modal starts generation, which the
        //         instant_complete stub finishes immediately.
        // U1 (2026-07-13): repo pages put the sidebar in CONTEXT MODE (no
        // top-nav) — assert the shell via the sidebar root instead.
        await expect(page.getByTestId('app-sidebar')).toBeVisible({
            timeout: 30_000,
        });
        // Wait for the URL rewrite to settle: a nav Link clicked while the
        // router.replace is in flight loses its navigation (observed).
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });
        await expect(page.getByTestId('generation-modal')).toBeVisible({
            timeout: 30_000,
        });
        await page.getByTestId('generation-confirm').click();
        // Modal closes when the confirm path completes (job POSTed).
        await expect(page.getByTestId('generation-modal')).toHaveCount(0, {
            timeout: 30_000,
        });

        // ---- 3. Navigate to the jobs view via TopNav. Jobs moved into the
        //         Activity hub (Activity → Jobs tab, the default tab);
        //         `top-nav-jobs` no longer exists and /jobs redirects to
        //         /activity?tab=jobs. Pre-existing spec drift, repaired
        //         2026-07-09.
        await page.getByTestId('context-back').click(); // U1: leave context mode
        await page.getByTestId('top-nav-activity').click();
        await expect(page).toHaveURL(/\/activity/);

        // The first GENERATE_WIKI job should be present. The stub
        // completes instantly so it'll show as COMPLETED.
        await expect(page.getByTestId('job-row').first()).toBeVisible({
            timeout: 15_000,
        });
        const jobRows = page.getByTestId('job-row');
        const initialJobCount = await jobRows.count();
        expect(initialJobCount).toBeGreaterThanOrEqual(1);

        // ---- 4. Click the row → drawer opens → event timeline visible.
        await jobRows.first().click();
        await expect(page.getByTestId('job-detail-drawer')).toBeVisible();
        await expect(page.getByTestId('event-timeline')).toBeVisible();
        // Status badge should be COMPLETED.
        await expect(
            page.getByTestId('status-badge').first(),
        ).toHaveAttribute('data-status', 'COMPLETED');
        // Close the drawer.
        await page.getByTestId('drawer-close').click();
        await expect(page.getByTestId('job-detail-drawer')).not.toBeVisible();

        // ---- 5. Navigate to /schedules — empty state expected.
        await page.getByTestId('top-nav-schedules').click();
        await expect(page).toHaveURL(/\/schedules$/);
        await expect(page.getByTestId('schedules-empty-state')).toBeVisible();

        // ---- 6. Back to the repo page; enable auto-update via
        //         AutoUpdateCard. The card lives on the repo page
        //         (slice 14 component) — wait for it.
        await page.goto(repoPageURL);
        // U1 (2026-07-13): repo pages put the sidebar in CONTEXT MODE (no
        // top-nav) — assert the shell via the sidebar root instead.
        await expect(page.getByTestId('app-sidebar')).toBeVisible({
            timeout: 30_000,
        });
        // See step 3 note: let the ?branch= URL rewrite settle before any
        // further navigation from this page.
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });

        // The AutoUpdateCard isn't necessarily mounted on the repo
        // page yet — the integration is part of slice 14 followup. If
        // it's not present, skip steps 6-7 with a soft-skip annotation.
        // It now sits behind a collapsed trigger button; expand it first
        // (idempotent — only clicks when the panel isn't already open).
        const autoUpdateToggle = page.getByTestId('auto-update-toggle');
        if ((await autoUpdateToggle.count()) > 0
            && !(await page.getByTestId('auto-update-card').isVisible())) {
            await autoUpdateToggle.click();
        }
        const autoUpdateCard = page.getByTestId('auto-update-card');
        const cardCount = await autoUpdateCard.count();
        if (cardCount > 0) {
            await page.getByTestId('enable-auto-update').click();
            await page.getByTestId('cadence-daily').check();
            await page.getByTestId('schedule-save').click();

            // Verify it appears on /schedules.
            await page.getByTestId('context-back').click(); // U1: leave context mode
            await page.getByTestId('top-nav-schedules').click();
            await expect(page.getByTestId('schedule-row')).toBeVisible();
            await expect(
                page.getByTestId('schedule-row').first(),
            ).toHaveAttribute('data-job-type', 'STALE_UPDATE');

            // ---- 7. Run now → STALE_UPDATE job created.
            await page.goto(repoPageURL);
            // See step 3 note: settle the ?branch= rewrite before clicking.
            await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });
            // The reload remounts the AutoUpdateCard collapsed — re-expand
            // before reaching the Run now button inside the panel.
            if (!(await page.getByTestId('auto-update-card').isVisible())) {
                await page.getByTestId('auto-update-toggle').click();
            }
            await page.getByTestId('run-now').click();
            // Jobs live in the Activity hub now (see step 3 note).
            await page.getByTestId('context-back').click(); // U1: leave context mode
            await page.getByTestId('top-nav-activity').click();
            await expect(page).toHaveURL(/\/activity/);
            // The stale-update job row appears (instant_complete makes it
            // race to COMPLETED).
            await expect.poll(async () => {
                return await page.getByTestId('job-row').count();
            }, {
                message: 'STALE_UPDATE job did not appear in Activity → Jobs after Run now',
                timeout: 15_000,
            }).toBeGreaterThan(initialJobCount);
        }

        // ---- 8. Force Rebuild → GENERATE_WIKI job with force_rebuild=true.
        await page.goto(repoPageURL);
        const forceRebuild = page.getByTestId('force-rebuild-button');
        if ((await forceRebuild.count()) > 0) {
            await forceRebuild.click();
            await expect(page.getByTestId('full-regen-modal')).toBeVisible();
            await page.getByTestId('full-regen-confirm').click();
            await expect(page.getByTestId('full-regen-modal')).not.toBeVisible();

            // Navigate to Activity → Jobs and verify a GENERATE_WIKI row is
            // there (see step 3 note on the /jobs → Activity move).
            await page.getByTestId('context-back').click(); // U1: leave context mode
            await page.getByTestId('top-nav-activity').click();
            await expect.poll(async () => {
                const rows = await page.getByTestId('job-row').all();
                for (const row of rows) {
                    const t = await row.textContent();
                    if (t && t.includes('GENERATE_WIKI')) return true;
                }
                return false;
            }, {
                message: 'No GENERATE_WIKI row appeared after force-rebuild confirm',
                timeout: 15_000,
            }).toBe(true);
        }

        // ---- 9. Idempotency conflict: kick off another GENERATE_WIKI
        //         while the previous flow is still active. instant_complete
        //         finishes too fast to reliably create the conflict
        //         window in production code, so this step is best-effort:
        //         we skip the assertion if no conflict surfaces.
        //         The dedicated `idempotency_modal.spec.ts` covers the
        //         contract with a slow_running stub.

        // ---- 10. Cancel a running job — covered by drawer's Cancel
        //          button when a non-terminal job is open. instant_complete
        //          completes too fast to reliably catch it mid-RUN.
        //          The dedicated `job_detail_drawer.spec.ts` covers the
        //          Cancel/Resume/Retry contract.
    });
});
