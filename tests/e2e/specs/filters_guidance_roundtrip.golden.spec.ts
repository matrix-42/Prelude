/**
 * Filters + Guidance round-trip E2E — the ONBOARD -> CONFIG -> EDIT -> PERSIST seam.
 *
 * One sequential golden spec that proves the file-filter + guidance values a
 * user types survive every hop of the life-cycle against a REAL backend (real
 * job store / executor / scheduler / storage) with the `instant_complete` stub
 * LLM and a real local git repo created inside the spawned stack's tmpHome:
 *
 *   1. ONBOARD via the home form filling ALL filter fields + guidance, with
 *      `included-files` LEFT EMPTY on purpose (both-poles: one filter empty,
 *      the rest set).
 *   2. Assert the GENERATE_WIKI job completes and guidance persisted server-side.
 *   3. Seed pages (stub writes none) + open the reader.
 *   4. CONFIGURE MODAL shows the ONBOARDED values verbatim — the two-form-seam
 *      regression guard: if the onboarding form and the Configure modal ever
 *      drift, the four #gen-* inputs + guidance textarea diverge here.
 *   5. EDIT every field (now SETTING the previously-empty included-files —
 *      both-poles the other direction) + Regenerate -> a SECOND completed job.
 *   6. Re-seed (force_rebuild purged the pages) + reopen the reader.
 *   7. Assert the edits PERSISTED, both in the modal (client newline-strings)
 *      AND in server truth: /api/wiki/guidance text + /api/wiki_cache
 *      file_filters.
 *
 * STUB BOUNDARY: `instant_complete` replaces the GENERATE_WIKI handler, so
 * jobs reach COMPLETED through the real lifecycle but write NO pages/manifest.
 * Where the flow needs pages on disk (wiki render, Configure reopen) this spec
 * seeds them via the backend's own legacy save endpoint (POST /api/wiki_cache)
 * — the same storage-layout writer the product ships. save_wiki_cache merges
 * only the `init` block into generation.yaml, so it preserves the file_filters
 * that /api/wiki/generate persisted (verified in api/api.py save_wiki_cache).
 *
 * DISCOVERED SERVER SHAPE (api/wiki_storage.py save/load_file_filters +
 * api/api.py get_cached_wiki): file_filters is a dict of NEWLINE-STRINGS
 *   { excluded_dirs, excluded_files, included_dirs, included_files }
 * each value the raw textarea text (or "" when the field was left empty).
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
    writeFileSync(join(path, 'README.md'), `# ${name}\n\nA tiny repo for the filters+guidance round-trip E2E.\n`);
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

test.describe('golden: filters + guidance ONBOARD -> CONFIG -> EDIT -> PERSIST round-trip', () => {
    let stack: Stack;
    let repoPath: string;
    /** Canonical 5-part repo_key, resolved in step 1 via /api/branch/canonical. */
    let repoKey = '';

    // The home form parses an absolute path as owner='local', repo=<basename>
    // (src/app/page.tsx parseRepositoryInput), so the repo route is /local/<repo>.
    const owner = 'local';
    const repo = 'roundtrip-repo';
    const language = 'en';
    const branchName = 'main';
    // GET /api/wiki_cache namespaces page ids module-wise:
    // modules/<repo>/pages/page-1.md -> "<repo>__page-1".
    const pageId = `${repo}__page-1`;
    const pageContent = '# Roundtrip Architecture\n\nThe service reads from the ORDERS queue.\n';

    // ---- Onboarded (v1) filter + guidance values ---------------------------
    // included-files is EMPTY on purpose (both-poles: one field empty, rest set).
    const v1 = {
        exclDirs: 'node_modules\ndist',
        exclFiles: '*.test.ts\n*.snap',
        inclDirs: 'src\napi',
        inclFiles: '',
        guidance: 'Roundtrip guidance v1',
    };
    // ---- Edited (v2) values — every field changed; included-files now SET ---
    const v2 = {
        exclDirs: 'node_modules\nbuild',
        exclFiles: '*.spec.ts',
        inclDirs: 'src',
        inclFiles: '*.py',
        guidance: 'Roundtrip guidance v2',
    };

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
     * Seed the wiki PAGES on disk via the backend's legacy save endpoint —
     * the product's own storage writer (api.api.save_wiki_cache). It writes
     * init{owner,repo,repo_type,language,branch} into generation.yaml
     * (MERGE, so the persisted file_filters survive) plus
     * modules/<repo>/manifest.json and pages/page-1.md.
     */
    async function seedWikiPages(): Promise<void> {
        const pageObj = {
            id: 'page-1',
            title: 'Roundtrip Architecture',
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
                    id: 'roundtrip-wiki',
                    title: 'Roundtrip Repo Wiki',
                    description: 'Seeded by the filters+guidance round-trip E2E (stub LLM writes no pages)',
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

    /** GET /api/wiki/guidance text through the frontend proxy. */
    async function serverGuidance(): Promise<string> {
        const r = await fetch(
            `${stack.frontendURL}/api/wiki/guidance?owner=${owner}&repo=${repo}&repo_type=local`,
        );
        expect(r.ok).toBe(true);
        return (await r.json()).text;
    }

    /** GET /api/wiki_cache file_filters straight from the backend. */
    async function serverFileFilters(): Promise<Record<string, string | null> | null> {
        const r = await fetch(
            `${stack.backendURL}/api/wiki_cache?owner=${owner}&repo=${repo}` +
            `&repo_type=local&language=${language}&branch=${branchName}`,
        );
        expect(r.ok).toBe(true);
        return (await r.json())?.file_filters ?? null;
    }

    test.beforeAll(async () => {
        stack = await startStack({ stub: 'instant_complete' });
        // Repo lives INSIDE the backend's tmpHome so PRELUDE_LOCAL_REPO_ROOTS
        // covers it (fixture sets the allow-list to tmpHome).
        const reposParent = join(stack.tmpHome, 'prelude-e2e-repos');
        mkdirSync(reposParent, { recursive: true });
        repoPath = makeTmpGitRepo(reposParent, repo);
    });

    test.afterAll(async () => {
        if (stack) await stack.stop();
        // fixtures/server.ts stop() leaves tmpHome behind; this spec cleans up
        // after itself (golden-tier hygiene: kill the stack AND its temp HOME).
        if (stack?.tmpHome) {
            rmSync(stack.tmpHome, { recursive: true, force: true });
        }
    });

    test('filters + guidance survive onboard -> configure -> edit -> regenerate -> reopen', async ({ page }) => {
        test.setTimeout(240_000);

        // ================================================================
        // ---- 1. ONBOARD VIA UI — fill ALL filters + guidance
        // ================================================================
        await page.goto(stack.frontendURL);
        // The home form is ALWAYS open — fill the repo path directly.
        await page.getByTestId('add-context-repo-input').fill(repoPath);
        await expect(page.getByTestId('add-context-view')).toBeVisible({ timeout: 30_000 });

        // Stage 1 -> Stage 2 (identity parsed as local).
        await page.getByTestId('add-context-continue').click();
        await expect(page.getByTestId('add-context-generate')).toBeVisible({ timeout: 10_000 });
        // LOCAL repos get NO token surface in the form.
        await expect(page.getByTestId('add-context-token')).toHaveCount(0);

        // Fill ALL four filter fields (included-files LEFT EMPTY on purpose)
        // + guidance, then generate.
        await page.getByTestId('add-context-excluded-dirs').fill(v1.exclDirs);
        await page.getByTestId('add-context-excluded-files').fill(v1.exclFiles);
        await page.getByTestId('add-context-included-dirs').fill(v1.inclDirs);
        await page.getByTestId('add-context-included-files').fill(v1.inclFiles); // '' — both-poles empty
        await page.getByTestId('add-context-guidance').fill(v1.guidance);
        await page.getByTestId('add-context-generate').click();

        // /new POSTs FIRST (canonicalize -> exact-scope check -> generate) and
        // navigates to the CANONICAL URL only on acceptance — no ?onboard=1.
        await page.waitForURL(new RegExp(`/${owner}/${repo}\\?.*[?&]branch=`), { timeout: 30_000 });
        expect(page.url()).not.toContain('onboard=1');
        // No auto-opened modal in the new flow.
        await expect(page.getByTestId('generation-modal')).toHaveCount(0, { timeout: 10_000 });

        // Resolve the canonical 5-part repo_key the same way the FE does.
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

        // ================================================================
        // ---- 2. Job completes + guidance persisted server-side
        // ================================================================
        await expect.poll(async () => countJobs('GENERATE_WIKI', 'COMPLETED'), {
            message: 'first GENERATE_WIKI job did not reach COMPLETED',
            timeout: 30_000,
        }).toBeGreaterThanOrEqual(1);

        expect(await serverGuidance()).toBe(v1.guidance);

        // ================================================================
        // ---- 3. Seed pages (stub wrote none) + open the reader
        // ================================================================
        // NOTE (discovered behavior): GET /api/wiki_cache returns null — and
        // therefore no file_filters — until a wiki EXISTS on disk, even though
        // /api/wiki/generate already persisted file_filters to generation.yaml.
        // So the server-side filter assertions can only run AFTER seeding. The
        // seed (POST /api/wiki_cache) merges only the `init` block, preserving
        // the onboarding file_filters.
        await seedWikiPages();

        // Server truth for the ONBOARDED filters — proves the empty field
        // round-trips as "" (both-poles empty pole, server layer).
        const ffOnboard = await serverFileFilters();
        console.log(`[roundtrip] onboarded server file_filters = ${JSON.stringify(ffOnboard)}`);
        expect(ffOnboard).toEqual({
            excluded_dirs: v1.exclDirs,
            excluded_files: v1.exclFiles,
            included_dirs: v1.inclDirs,
            included_files: '', // left empty on purpose
        });

        await page.goto(repoViewURL());
        await expect(page.getByTestId('app-sidebar')).toBeVisible({ timeout: 30_000 });
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });
        // Wiki title heading renders (repo name capitalized by read_full_wiki_multi).
        await expect(
            page.getByRole('heading', { name: 'Roundtrip-repo' }).first(),
        ).toBeVisible({ timeout: 30_000 });

        // ================================================================
        // ---- 4. CONFIGURE MODAL shows the ONBOARDED values verbatim
        //         (the two-form-seam regression guard)
        // ================================================================
        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();

        const guidanceBox = page.getByPlaceholder(/Describe this repo for the LLM/);
        await expect(guidanceBox).toHaveValue(v1.guidance);
        await expect(page.locator('#gen-excl-dirs')).toHaveValue(v1.exclDirs);
        await expect(page.locator('#gen-excl-files')).toHaveValue(v1.exclFiles);
        await expect(page.locator('#gen-incl-dirs')).toHaveValue(v1.inclDirs);
        await expect(page.locator('#gen-incl-files')).toHaveValue(v1.inclFiles); // '' — empty

        // ================================================================
        // ---- 5. EDIT every field + Regenerate
        // ================================================================
        // included-files goes EMPTY -> SET here (both-poles the other way).
        await page.locator('#gen-excl-dirs').fill(v2.exclDirs);
        await page.locator('#gen-excl-files').fill(v2.exclFiles);
        await page.locator('#gen-incl-dirs').fill(v2.inclDirs);
        await page.locator('#gen-incl-files').fill(v2.inclFiles);
        await guidanceBox.fill(v2.guidance);

        await expect(page.getByTestId('generation-confirm')).toHaveText('Regenerate');
        const completedBefore = await countJobs('GENERATE_WIKI', 'COMPLETED');
        await page.getByTestId('generation-confirm').click();
        await expect(page.getByTestId('generation-modal')).toHaveCount(0, { timeout: 30_000 });

        await expect.poll(async () => countJobs('GENERATE_WIKI', 'COMPLETED'), {
            message: 'regenerate did not produce a second COMPLETED GENERATE_WIKI job',
            timeout: 60_000,
        }).toBeGreaterThan(completedBefore);

        // ================================================================
        // ---- 6. Re-seed (force_rebuild purged the pages) + reopen reader
        // ================================================================
        await seedWikiPages();
        await page.goto(repoViewURL());
        await page.waitForURL(/[?&]branch=/, { timeout: 30_000 });
        await expect(
            page.getByRole('heading', { name: 'Roundtrip-repo' }).first(),
        ).toBeVisible({ timeout: 30_000 });

        // ================================================================
        // ---- 7. Edits PERSISTED — modal (client) + server truth
        // ================================================================
        await page.getByTestId('generation-modal-button').click();
        await expect(page.getByTestId('generation-modal')).toBeVisible();
        const guidanceBox2 = page.getByPlaceholder(/Describe this repo for the LLM/);
        await expect(guidanceBox2).toHaveValue(v2.guidance);
        await expect(page.locator('#gen-excl-dirs')).toHaveValue(v2.exclDirs);
        await expect(page.locator('#gen-excl-files')).toHaveValue(v2.exclFiles);
        await expect(page.locator('#gen-incl-dirs')).toHaveValue(v2.inclDirs);
        await expect(page.locator('#gen-incl-files')).toHaveValue(v2.inclFiles);
        // Inspect-and-close only — do NOT regenerate again.
        await page.getByRole('button', { name: /Cancel/ }).click();
        await expect(page.getByTestId('generation-modal')).toHaveCount(0);

        // Server truth: guidance v2 (lives OUTSIDE the wikicache dir, so the
        // force_rebuild purge must not have eaten it).
        expect(await serverGuidance()).toBe(v2.guidance);

        // Server truth: file_filters reflect the EDITED values (newline-strings).
        const ffEdited = await serverFileFilters();
        console.log(`[roundtrip] edited server file_filters = ${JSON.stringify(ffEdited)}`);
        expect(ffEdited).toEqual({
            excluded_dirs: v2.exclDirs,
            excluded_files: v2.exclFiles,
            included_dirs: v2.inclDirs,
            included_files: v2.inclFiles,
        });
    });
});
