import { defineConfig, devices } from '@playwright/test';

/**
 * Prelude end-to-end tests.
 *
 * Single-browser (chromium) per docs/TEST_COVERAGE.md §12. The test runner
 * starts the backend + frontend via `start.sh` with a tmp .env.local that
 * points at an isolated wiki cache dir and a stubbed LLM (the python-side
 * stub is set via PRELUDE_TEST_STUB_LLM=1, see tests/e2e/fixtures/).
 */
export default defineConfig({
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
    // Two-tier split (both chromium). `fast` and `golden` PARTITION the spec
    // set — a bare `npx playwright test` still runs every spec exactly once:
    //   - fast:   everything except *.golden.spec.ts (mock-routed or
    //             single-stack specs; the quick signal — `make test-e2e-fast`)
    //   - golden: *.golden.spec.ts only (full-lifecycle specs against a REAL
    //             backend + stub LLM; slower — `make test-e2e-golden`)
    projects: [
        {
            name: 'fast',
            testIgnore: '**/*.golden.spec.ts',
            use: { ...devices['Desktop Chrome'] },
        },
        {
            name: 'golden',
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
