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
    // Global worker cap = how many PROJECTS run concurrently (each project pins
    // workers:1, so it never splits its own specs across workers → one shared
    // stack per project). Safe to exceed 1 now that every project has a distinct
    // NEXT_DIST_DIR (`.next-e2e/<distKey>`); the old workers:1 existed only because
    // all frontends shared one `.next-e2e` and concurrent writers corrupted it.
    // Measured on 10 cores: 3 is the sweet spot (74 fast tests 208s serial → 106s);
    // 5 simultaneous cold turbopack compiles over-contend and land slower (120s).
    workers: 3,
    reporter: [['list'], ['html', { open: 'never', outputFolder: '../playwright-report' }]],
    use: {
        // NO default baseURL. Specs navigate to their own `stack.frontendURL`
        // (an ephemeral per-project port); a stray relative `page.goto('/x')`
        // must FAIL LOUDLY rather than silently resolve against a developer's
        // :3000 dev stack (test-arch: the gate must never touch dev-owned ports).
        // Set PLAYWRIGHT_BASE_URL explicitly only for ad-hoc manual runs.
        baseURL: process.env.PLAYWRIGHT_BASE_URL || undefined,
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
    //   - fast-idempotency / fast-drawer: one spec each on a dedicated
    //                   slow_running worker stack (they need an ACTIVE long job and
    //                   accumulate job state, so they are never shared).
    //   - fast-stats:   stats_page on its own stack (PRELUDE_DIAG_TOKEN env, asserts
    //                   exactly two seeded interactions → needs a fresh backend).
    //   - fast-quota:   quota_banner only — still the per-spec startStack model (it
    //                   drives quota_state directly + uses two stubs across its two
    //                   describe blocks, so it keeps its own stacks). Splitting it is
    //                   a later optimization (docs/DEAD_CODE_TO_CLEAN.md).
    //   Separate projects (each workers:1) let the global cap run them CONCURRENTLY.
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
                '**/routed_guard_meta.spec.ts',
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
            name: 'fast-idempotency',
            workers: 1,
            testMatch: '**/idempotency_modal.spec.ts',
            use: {
                ...devices['Desktop Chrome'],
                stackConfig: { opts: { stub: 'slow_running' }, distKey: 'fast-idempotency' },
            },
        },
        {
            name: 'fast-drawer',
            workers: 1,
            testMatch: '**/job_detail_drawer.spec.ts',
            use: {
                ...devices['Desktop Chrome'],
                stackConfig: { opts: { stub: 'slow_running' }, distKey: 'fast-drawer' },
            },
        },
        {
            name: 'fast-stats',
            workers: 1,
            testMatch: '**/stats_page.spec.ts',
            use: {
                ...devices['Desktop Chrome'],
                stackConfig: {
                    opts: { env: { PRELUDE_DIAG_TOKEN: 'e2estats' } },
                    distKey: 'fast-stats',
                },
            },
        },
        {
            // quota_banner still uses per-spec startStack (two stubs across its two
            // describe blocks); it does not consume stackConfig.
            name: 'fast-quota',
            workers: 1,
            testMatch: '**/quota_banner.spec.ts',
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
