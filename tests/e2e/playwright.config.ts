import { defineConfig, devices } from '@playwright/test';
import type { StackConfig } from './fixtures/test';

/**
 * Prelude end-to-end tests.
 *
 * Single-browser (chromium) per docs/TEST_COVERAGE.md §12. The test runner
 * starts the backend + frontend via `start.sh` with a tmp .env.local that
 * points at an isolated wiki cache dir and a stubbed LLM (the python-side
 * stub is set via PRELUDE_TEST_STUB_LLM=1, see tests/e2e/fixtures/).
 */
export default defineConfig<object, { stackConfig: StackConfig }>({
    testDir: './specs',
    timeout: 60_000,
    // Stack startup (Python uvicorn + Next.js dev) takes ~30-45s; give
    // beforeAll a generous window so cold starts don't flake.
    expect: { timeout: 10_000 },
    retries: 0,
    fullyParallel: false,
    workers: 1,
    reporter: [['list'], ['html', { open: 'never', outputFolder: '../playwright-report' }]],
    use: {
        baseURL: process.env.PLAYWRIGHT_BASE_URL || 'http://localhost:3000',
        trace: 'retain-on-failure',
        video: 'retain-on-failure',
    },
    // Fast tier is split by BACKEND BEHAVIOR into per-project worker-scoped
    // stacks (Phase 2e): each project pins workers:1, so Playwright starts ONE
    // shared stack per project instead of one per spec (~18 cold `next dev`
    // compiles → a handful). Projects PARTITION the fast spec set; `golden` is
    // the separate real-backend journey tier. A bare `npx playwright test` runs
    // every spec exactly once across all projects.
    //   - fast-instant: every spec that runs against one shared instant_complete
    //                   backend. The six FULLY route-intercepted specs import
    //                   fixtures/routed (fail-closed mutation guard); the
    //                   real-backend specs (_smoke, jobs_page, settings_toggle)
    //                   import the base fixtures/test and share the SAME worker
    //                   `stack` (routed extends test). One cold `next dev` compile
    //                   for the whole group.
    //   - fast-legacy:  the not-yet-migrated fast specs (idempotency_modal,
    //                   job_detail_drawer, quota_banner, stats_page) — still the
    //                   per-spec beforeAll/startStack model. Migrated to their own
    //                   behavior-specific worker stacks in step 4.
    //   - golden:       *.golden.spec.ts only (full-lifecycle, real backend + LLM
    //                   stub; `make test-e2e-golden`).
    projects: [
        {
            name: 'fast-instant',
            workers: 1,
            testMatch: [
                '**/branch_identity_e2e.spec.ts',
                '**/branch_identity_home.spec.ts',
                '**/branch_identity_phase0.spec.ts',
                '**/branch_identity_phase2.spec.ts',
                '**/guidance_regression.spec.ts',
                '**/token_expiry_ui.spec.ts',
                '**/_smoke.spec.ts',
                '**/jobs_page.spec.ts',
                '**/settings_toggle.spec.ts',
            ],
            use: {
                ...devices['Desktop Chrome'],
                stackConfig: {
                    opts: { stub: 'instant_complete' },
                    distKey: 'fast-instant',
                },
            },
        },
        {
            name: 'fast-legacy',
            workers: 1,
            testIgnore: [
                '**/*.golden.spec.ts',
                '**/branch_identity_e2e.spec.ts',
                '**/branch_identity_home.spec.ts',
                '**/branch_identity_phase0.spec.ts',
                '**/branch_identity_phase2.spec.ts',
                '**/guidance_regression.spec.ts',
                '**/token_expiry_ui.spec.ts',
                '**/_smoke.spec.ts',
                '**/jobs_page.spec.ts',
                '**/settings_toggle.spec.ts',
            ],
            use: { ...devices['Desktop Chrome'] },
        },
        {
            name: 'golden',
            workers: 1,
            testMatch: '**/*.golden.spec.ts',
            use: { ...devices['Desktop Chrome'] },
        },
    ],
    // Optional: spin up start.sh automatically. For now we expect the dev
    // to start the stack manually so they can watch logs.
    // webServer: {
    //   command: './start.sh',
    //   port: 3000,
    //   reuseExistingServer: !process.env.CI,
    //   timeout: 120_000,
    // },
});
