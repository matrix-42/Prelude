/**
 * Golden Flow E2E — "a wiki's whole life".
 *
 * One sequential spec that drives every golden flow against a REAL
 * backend (real job store / executor / scheduler / storage) with the
 * `instant_complete` stub LLM and a real local git repo created inside
 * the spawned stack's tmpHome:
 *
 *   1. onboard via the home-page form (golden flow #1)
 *   2. regenerate with new guidance (golden flow #2)
 *   3. STALE_UPDATE after a real commit (golden flow #3)
 *   4. conflict report -> summary -> reconcile job (golden flow #4)
 *   5. bound skill package download (golden flow #5)
 *   6. delete + cascade (schedules/conflicts/listing)
 *
 * STUB BOUNDARY (applies to every step; each step's comment repeats the
 * relevant part): `instant_complete` replaces the handler for EVERY
 * JobType (api/jobs/_test_stubs.py install_from_env), so jobs reach
 * COMPLETED through the real lifecycle, but the handlers' side effects
 * never happen: no pages/manifest/git block are written by GENERATE_WIKI,
 * no pull/diff/baseline advance by STALE_UPDATE, no conflict resolution
 * by CONFLICT_RECONCILE. Where the flow needs pages on disk (wiki render,
 * conflict intake page check, project listing) this spec seeds them via
 * the backend's own legacy save endpoint (POST /api/wiki_cache) — the
 * same storage-layout writer the product ships — and says so loudly.
 */
import { execSync } from 'child_process';
import { appendFileSync, mkdirSync, rmSync, writeFileSync } from 'fs';
import { join } from 'path';
import { test, expect } from '@playwright/test';
import { startStack, type Stack } from '../fixtures/server';

// Arming the diag gate is part of the test: with PRELUDE_DIAG_TOKEN set on
// BOTH processes (the fixture spreads opts.env into backend AND frontend),
// a naked backend read of /api/wiki/conflicts/* must 403 while the same
// read through the Next proxy (which injects X-Prelude-Diag-Token
// server-side, src/utils/diagProxy.ts) must succeed.
const DIAG_TOKEN = 'golden-flow-e2e-diag-token';

/** Same env hygiene as onboarding_happy_path's makeTmpGitRepo. */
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
    writeFileSync(join(path, 'README.md'), `# ${name}\n\nA tiny repo for the golden-flow E2E.\n`);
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

test.describe('golden flow: a wiki whole life (onboard -> regen -> stale-update -> conflict -> skill -> delete)', () => {
    let stack: Stack;
    let repoPath: string;
    /** Canonical 5-part repo_key, resolved in step 1 via /api/branch/canonical. */
    let repoKey = '';

    // The home form parses an absolute path as owner='local',
    // repo=<basename> (src/app/page.tsx parseRepositoryInput), so the
    // repo page route is /local/golden-repo.
    const owner = 'local';
    const repo = 'golden-repo';
    const language = 'en';
    const branchName = 'main';
    // Page IDs served by GET /api/wiki_cache are module-namespaced:
    // modules/<repo>/pages/page-1.md -> "<repo>__page-1"
    // (wiki_storage.read_full_wiki_multi). The conflict report must use
    // this namespaced id — _resolve_multi_page_path splits on "__".
    const pageId = `${repo}__page-1`;
    const pageContent =
        '# Golden Architecture\n\nThe service reads from the ORDERS queue.\n';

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

    /**
     * Seed the wiki PAGES on disk via the backend's legacy save endpoint.
     *
     * Why: the instant_complete stub completes the GENERATE_WIKI job but
     * writes no pages (see file header). POST /api/wiki_cache is the
     * product's own storage writer (api.api.save_wiki_cache): it writes
     * init{owner,repo,repo_type,language,branch} into generation.yaml plus
     * modules/<repo>/manifest.json and pages/page-1.md — the exact layout
     * the orchestrator produces — into the SAME identity dir the generate
     * flow created (which already holds the persisted file_filters).
     */
    async function seedWikiPages(): Promise<void> {
        const pageObj = {
            id: 'page-1',
            title: 'Golden Architecture',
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
                    id: 'golden-wiki',
                    title: 'Golden Repo Wiki',
                    description: 'Seeded by the golden-flow E2E (stub LLM writes no pages)',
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
        stack = await startStack({
            stub: 'instant_complete',
            env: { PRELUDE_DIAG_TOKEN: DIAG_TOKEN },
        });
        // Repo lives INSIDE the backend's tmpHome so PRELUDE_LOCAL_REPO_ROOTS
        // covers it (fixture sets the allow-list to tmpHome).
        const reposParent = join(stack.tmpHome, 'prelude-e2e-repos');
        mkdirSync(reposParent, { recursive: true });
        repoPath = makeTmpGitRepo(reposParent, repo);
    });

    test.afterAll(async () => {
        if (stack) await stack.stop();
        // fixtures/server.ts stop() deliberately leaves tmpHome behind so
        // OTHER specs keep their debugging artifacts. This spec cleans up
        // after itself here instead of changing the fixture (brief step 7).
        if (stack?.tmpHome) {
            rmSync(stack.tmpHome, { recursive: true, force: true });
        }
    });

    test('whole life: onboard, regenerate, stale-update, conflict loop, skill package, delete cascade', async ({ page }) => {
        test.setTimeout(240_000);

        // ================================================================
        // ---- 1. ONBOARD VIA UI (golden flow #1)
        // ================================================================
        // Home page -> type the LOCAL PATH into the repo input -> submit.
        await page.goto(stack.frontendURL);
        await page.getByPlaceholder(/owner\/repo/i).fill(repoPath);
        await page.getByRole('button', { name: 'Generate Context' }).click();

        // Modal-first onboarding: navigation to /local/<repo>?onboard=1&...
        // and the Generate Context modal auto-opens (no branch resolve yet —
        // the repo page skips the unauthenticated resolve for ?onboard=1).
        await page.waitForURL(new RegExp(`/${owner}/${repo}\\?`), { timeout: 30_000 });
        expect(page.url()).toContain('onboard=1');
        await expect(page.getByTestId('generation-modal')).toBeVisible({ timeout: 30_000 });

        // D5 pin: LOCAL repos get NO token surface — neither the TokenInput
        // (#access-token) nor the standalone save section.
        await expect(page.locator('#access-token')).toHaveCount(0);
        await expect(page.getByTestId('token-save-section')).toHaveCount(0);

        // Fresh onboard: branch + subfolder are EDITABLE identity choices.
        await expect(page.locator('#gen-branch')).toBeEnabled();
        await expect(page.getByTestId('gen-subfolder')).toBeEnabled();

        // Fill excluded dirs + guidance, then confirm.
        await page.locator('#gen-excl-dirs').fill('node_modules');
        const guidanceBox = page.getByPlaceholder(/Describe this repo for the LLM/);
        await guidanceBox.fill('Golden guidance v1');
        await page.getByTestId('generation-confirm').click();

        // confirmRefresh resolves the canonical branch and navigates
        // (?branch=main) with the pending-generate intent; the reloaded
        // state machine POSTs /api/wiki/generate. Settle-wait on the URL
        // rewrite before anything else (proven onboarding pattern).
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });

        // FIXED PRODUCT BUG (this spec's run-1 discovery, 2026-07-09): the
        // fresh-onboard modal used to RE-OPEN itself after Generate whenever
        // guidance/filters were edited (loader-effect re-fire through the
        // recreated startBackendGeneration dep). Fixed with the one-shot
        // autoOpenedOnboardModalRef. Pin the FIXED behavior on the real
        // backend: the modal the user's Generate closed STAYS closed — the
        // old conditional Cancel-dismissal is gone on purpose; if this
        // assertion ever fails, the one-shot guard regressed. (Route-stub
        // pins of the same contract: guidance_regression (a1)/(a2).)
        await expect(page.getByTestId('generation-modal')).toHaveCount(0, { timeout: 10_000 });

        // Resolve the canonical 5-part repo_key the same way the FE does
        // (POST /api/branch/canonical through the frontend proxy; local_path
        // set, token null).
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

        // The GENERATE_WIKI job runs through the REAL store/executor and
        // completes (instant_complete).
        await expect.poll(async () => countJobs('GENERATE_WIKI', 'COMPLETED'), {
            message: 'first GENERATE_WIKI job did not reach COMPLETED',
            timeout: 30_000,
        }).toBeGreaterThanOrEqual(1);

        // Guidance was persisted server-side by the modal confirm (the
        // dirty-guidance save runs BEFORE the generate POST).
        const g1 = await fetch(
            `${stack.frontendURL}/api/wiki/guidance?owner=${owner}&repo=${repo}&repo_type=local`,
        );
        expect(g1.ok).toBe(true);
        expect((await g1.json()).text).toBe('Golden guidance v1');

        // STUB BOUNDARY: the stub wrote no pages, so seed them via the
        // product's own storage writer, then reload the repo page (URL
        // without onboard=1; the canonicalize effect re-adds ?branch=).
        await seedWikiPages();
        await page.goto(repoViewURL());
        await expect(page.getByTestId('top-nav')).toBeVisible({ timeout: 30_000 });
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });

        // Wiki renders: sidebar wiki title (repo name capitalized by
        // read_full_wiki_multi) + the page content heading (H1-derived).
        await expect(
            page.getByRole('heading', { name: 'Golden-repo' }).first(),
        ).toBeVisible({ timeout: 30_000 });
        await expect(
            page.getByRole('heading', { name: 'Golden Architecture' }).first(),
        ).toBeVisible();

        // Jobs view (Activity hub -> Jobs tab, the default) shows the
        // COMPLETED GENERATE_WIKI row.
        await page.getByTestId('top-nav-activity').click();
        await expect(page).toHaveURL(/\/activity/);
        const genRow = page.getByTestId('job-row').filter({ hasText: 'GENERATE_WIKI' }).first();
        await expect(genRow).toBeVisible({ timeout: 15_000 });
        await expect(genRow).toContainText(/completed/i);

        // Reopen the modal: guidance + excluded dirs persisted; branch and
        // subfolder are now DISABLED (isRegen identity lock).
        await page.goto(repoViewURL());
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });
        await expect(
            page.getByRole('heading', { name: 'Golden-repo' }).first(),
        ).toBeVisible({ timeout: 30_000 });
        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();
        await expect(guidanceBox).toHaveValue('Golden guidance v1');
        await expect(page.locator('#gen-excl-dirs')).toHaveValue('node_modules');
        await expect(page.locator('#gen-branch')).toBeDisabled();
        await expect(page.locator('#gen-branch')).toHaveValue(branchName);
        await expect(page.getByTestId('gen-subfolder')).toBeDisabled();

        // ================================================================
        // ---- 2. REGENERATE (golden flow #2)
        // ================================================================
        // In the reopened modal: new guidance, confirm (label Regenerate).
        // The regen path force-rebuilds (purges the wiki dir) and creates a
        // SECOND GENERATE_WIKI job.
        await expect(page.getByTestId('generation-confirm')).toHaveText('Regenerate');
        await guidanceBox.fill('Golden guidance v2');
        const completedBefore = await countJobs('GENERATE_WIKI', 'COMPLETED');
        await page.getByTestId('generation-confirm').click();
        await expect(page.getByTestId('generation-modal')).toHaveCount(0, { timeout: 30_000 });

        await expect.poll(async () => countJobs('GENERATE_WIKI', 'COMPLETED'), {
            message: 'regenerate did not produce a second COMPLETED GENERATE_WIKI job',
            timeout: 60_000,
        }).toBeGreaterThan(completedBefore);

        // Guidance v2 persisted (guidance lives OUTSIDE the wikicache dir —
        // ~/.prelude/guidance/ — so the force-rebuild purge must not eat it).
        const g2 = await fetch(
            `${stack.frontendURL}/api/wiki/guidance?owner=${owner}&repo=${repo}&repo_type=local`,
        );
        expect((await g2.json()).text).toBe('Golden guidance v2');

        // STUB BOUNDARY: force_rebuild purged the seeded pages and the stub
        // wrote none back — re-seed for the rest of the life-cycle, reload,
        // and verify the modal now shows guidance v2.
        await seedWikiPages();
        await page.goto(repoViewURL());
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });
        await expect(
            page.getByRole('heading', { name: 'Golden-repo' }).first(),
        ).toBeVisible({ timeout: 30_000 });
        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();
        await expect(guidanceBox).toHaveValue('Golden guidance v2');
        await page.getByRole('button', { name: 'Cancel' }).click();
        await expect(page.getByTestId('generation-modal')).toHaveCount(0);

        // ================================================================
        // ---- 3. STALE_UPDATE with a REAL commit (golden flow #3)
        // ================================================================
        // Append + commit for real (same env hygiene as makeTmpGitRepo).
        appendFileSync(join(repoPath, 'README.md'), '\nThe service reads from the INVOICES queue now.\n');
        const opts = gitOpts(repoPath);
        execSync('git add README.md', opts);
        execSync('git commit -q -m "golden-flow: update README"', opts);
        const newShortSha = execSync('git rev-parse --short HEAD', opts).toString().trim();
        expect(newShortSha.length).toBeGreaterThanOrEqual(7);

        // Enable auto-update on the repo page (AutoUpdateCard renders once
        // pages exist and the canonical key is resolved).
        // The card now sits behind a collapsed trigger button — expand it
        // first (idempotent — only clicks when the panel isn't already open).
        const autoUpdateToggle = page.getByTestId('auto-update-toggle');
        await expect(autoUpdateToggle).toBeVisible({ timeout: 15_000 });
        const card = page.getByTestId('auto-update-card');
        if (!(await card.isVisible())) {
            await autoUpdateToggle.click();
        }
        await expect(card).toBeVisible({ timeout: 15_000 });
        await page.getByTestId('enable-auto-update').click();
        await page.getByTestId('cadence-daily').check();
        await page.getByTestId('schedule-save').click();
        await expect(card).toHaveAttribute('data-state', 'active', { timeout: 15_000 });

        // /schedules shows the STALE_UPDATE row for exactly this repo_key.
        await page.getByTestId('top-nav-schedules').click();
        await expect(page).toHaveURL(/\/schedules$/);
        const schedRow = page.getByTestId('schedule-row').first();
        await expect(schedRow).toBeVisible({ timeout: 15_000 });
        await expect(schedRow).toHaveAttribute('data-job-type', 'STALE_UPDATE');
        await expect(schedRow).toHaveAttribute('data-repo-key', repoKey);

        // Back on the repo page: Run now -> STALE_UPDATE job -> COMPLETED.
        await page.goto(repoViewURL());
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });
        // The reload remounts the AutoUpdateCard collapsed — re-expand
        // before reaching the Run now button inside the panel.
        if (!(await page.getByTestId('auto-update-card').isVisible())) {
            await page.getByTestId('auto-update-toggle').click();
        }
        await expect(page.getByTestId('run-now')).toBeVisible({ timeout: 15_000 });
        await page.getByTestId('run-now').click();
        await expect.poll(async () => countJobs('STALE_UPDATE', 'COMPLETED'), {
            message: 'run-now STALE_UPDATE did not reach COMPLETED',
            timeout: 60_000,
        }).toBeGreaterThanOrEqual(1);

        // Baseline-advance signal — SHALLOW PIN, documented:
        // The brief asks to assert the GitBanner / wiki_cache git.commit_short
        // advanced to the new sha. Under instant_complete that is UNREACHABLE
        // BY DESIGN: the stub replaces the STALE_UPDATE handler, and the git
        // block in generation.yaml is only ever written by the real handlers
        // (wiki_generator capture_git_info / stale_update). The strongest
        // observable signals here are (a) the schedule -> run-now -> job
        // lifecycle completing against the real executor (asserted above),
        // and (b) the wiki surviving the update intact (asserted below).
        // The git block stays absent — recorded, not asserted as "advanced".
        const cacheRes = await fetch(
            `${stack.frontendURL}/api/wiki_cache?owner=${owner}&repo=${repo}` +
            `&repo_type=local&language=${language}&branch=${branchName}`,
        );
        expect(cacheRes.ok).toBe(true);
        const cacheBody = await cacheRes.json();
        expect(cacheBody?.wiki_structure?.title).toBe('Golden-repo');
        expect(Object.keys(cacheBody?.generated_pages ?? {})).toContain(pageId);
        console.log(
            `[golden-flow] baseline signal after STALE_UPDATE: git=${JSON.stringify(cacheBody?.git ?? null)} ` +
            `(real new sha ${newShortSha}; git block requires the real handler — stub boundary)`,
        );

        // ================================================================
        // ---- 4. CONFLICT LOOP (golden flow #4)
        // ================================================================
        // 4a. Report a conflict the way the skill client does: POST through
        // the frontend proxy (open intake, no token), body carries the
        // 5-part key + namespaced page_id (tests/api/test_conflict_e2e.py
        // body shape).
        const reportRes = await fetch(`${stack.frontendURL}/api/wiki/conflicts`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                key: repoKey,
                page_id: pageId,
                wiki_claim: 'The service reads from the ORDERS queue.',
                source_truth: 'README.md now says the service reads from the INVOICES queue.',
                source_ref: 'README.md:3',
            }),
        });
        expect(reportRes.status).toBe(200);
        const report = await reportRes.json();
        expect(report.was_new).toBe(true);
        expect(report.status).toBe('pending');
        expect(report.key).toBe(repoKey);

        // 4b. Diag gate, both poles: a naked backend read must 403 (the
        // token is armed via the fixture env), while the frontend proxy
        // route injects X-Prelude-Diag-Token server-side and succeeds.
        const naked = await fetch(
            `${stack.backendURL}/api/wiki/conflicts/summary?key=${encodeURIComponent(repoKey)}`,
        );
        expect(naked.status).toBe(403);
        const viaProxy = await fetch(
            `${stack.frontendURL}/api/wiki/conflicts/summary?key=${encodeURIComponent(repoKey)}`,
        );
        expect(viaProxy.status).toBe(200);
        const summary = await viaProxy.json();
        expect(summary.counts?.pending ?? 0).toBeGreaterThanOrEqual(1);

        // 4c. Trigger the reconcile job for this repo_key (same route/body
        // as the api tests use for manual triggers: POST
        // /api/jobs/trigger/<JOB_TYPE> {repo_key}) and wait for COMPLETED.
        const trigRes = await fetch(
            `${stack.frontendURL}/api/jobs/trigger/CONFLICT_RECONCILE`,
            {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ repo_key: repoKey }),
            },
        );
        expect(trigRes.ok).toBe(true);
        const trig = await trigRes.json();
        expect(trig.job_id).toBeTruthy();
        await expect.poll(async () => {
            const jobs = await listJobs();
            return jobs.find((j) => j.job_id === trig.job_id)?.status ?? 'MISSING';
        }, {
            message: 'CONFLICT_RECONCILE job did not reach COMPLETED',
            timeout: 60_000,
        }).toBe('COMPLETED');

        // 4d. SHALLOW PIN, documented: resolution ("conflict no longer
        // open") is UNREACHABLE under instant_complete — the stub replaces
        // the CONFLICT_RECONCILE handler, and only the real handler
        // (api/jobs/conflict_reconcile.py, which consults the LLM against
        // the source repo) transitions conflicts to resolved/dismissed.
        // Deepest reachable point pinned here: report created -> visible in
        // the (token-gated) summary -> reconcile job COMPLETED through the
        // real trigger/executor path -> the conflict row still exists as
        // 'pending' with the reconcile boundary untouched.
        const afterRes = await fetch(
            `${stack.frontendURL}/api/wiki/conflicts/${encodeURIComponent(repoKey)}`,
        );
        expect(afterRes.status).toBe(200);
        const after = await afterRes.json();
        expect(after.count).toBe(1);
        expect(after.conflicts[0].page_id).toBe(pageId);
        expect(after.conflicts[0].status).toBe('pending'); // stub boundary — see above

        // ================================================================
        // ---- 5. SKILL PACKAGE (golden flow #5)
        // ================================================================
        // Same URL shape the repo page builds (page.tsx skill modal):
        // /api/wiki/skill-package/<key>?server_url=<origin>, via the
        // frontend origin (single-ingress path agents actually use).
        const skillRes = await fetch(
            `${stack.frontendURL}/api/wiki/skill-package/${encodeURIComponent(repoKey)}` +
            `?server_url=${encodeURIComponent(stack.frontendURL)}`,
        );
        expect(skillRes.status).toBe(200);
        expect(skillRes.headers.get('content-type') ?? '').toContain('application/zip');
        const zipBytes = Buffer.from(await skillRes.arrayBuffer());
        expect(zipBytes.length).toBeGreaterThan(200);
        expect(zipBytes.subarray(0, 2).toString('latin1')).toBe('PK');

        // ================================================================
        // ---- 6. DELETE + CASCADE (cleanup as a tested feature)
        // ================================================================
        await page.goto(stack.frontendURL);
        const deleteBtn = page.locator('button[title="Delete project"]').first();
        await expect(deleteBtn).toBeVisible({ timeout: 15_000 });
        page.once('dialog', (d) => d.accept()); // window.confirm(...)
        await deleteBtn.click();
        // Card disappears from the live list...
        await expect(page.locator('button[title="Delete project"]')).toHaveCount(0, {
            timeout: 15_000,
        });
        // ...and stays gone after a hard reload (server-side truth).
        await page.reload();
        await expect(page.locator('button[title="Delete project"]')).toHaveCount(0);

        // Backend listing is empty.
        const ppRes = await fetch(`${stack.backendURL}/api/processed_projects`);
        expect(ppRes.ok).toBe(true);
        expect(await ppRes.json()).toEqual([]);

        // Schedule cascade: the STALE_UPDATE schedule died with the wiki.
        await page.goto(`${stack.frontendURL}/schedules`);
        await expect(page.getByTestId('schedules-empty-state')).toBeVisible({
            timeout: 15_000,
        });

        // Conflict cascade: the pending conflict died with the wiki too.
        const sumAfterDelete = await fetch(
            `${stack.frontendURL}/api/wiki/conflicts/summary?key=${encodeURIComponent(repoKey)}`,
        );
        expect(sumAfterDelete.status).toBe(200);
        const sumBody = await sumAfterDelete.json();
        expect(sumBody.counts?.pending ?? 0).toBe(0);
    });
});
