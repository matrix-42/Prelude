/**
 * Worker-scoped stack fixture for the fast E2E tier.
 *
 * Phase 2e (test-arch): instead of every spec starting its own backend +
 * `next dev` frontend in a `beforeAll` (~18 cold turbopack compiles), specs
 * that share a backend BEHAVIOR opt into a per-PROJECT worker-scoped stack.
 * Playwright creates one worker per project (each project pins `workers: 1`),
 * so the `stack` worker fixture starts exactly ONE stack per project on a green
 * run and tears it down at worker teardown.
 *
 * A spec selects its stack by the project's `stackConfig` option (stub +
 * dist-dir key), set in playwright.config.ts. Migrated specs keep their
 * existing module-level `let stack` and simply reassign it from this fixture
 * in `beforeAll` (worker fixtures ARE available in `beforeAll`), so their
 * helper functions need no signature changes:
 *
 *     import { test, expect } from '../fixtures/test';
 *     let stack: Stack;
 *     test.beforeAll(async ({ stack: s }) => { stack = s; });
 *     // (no afterAll — the fixture stops the stack at worker teardown)
 */
import { test as base, expect } from '@playwright/test';
import { startStack, type Stack, type StackOpts } from './server';

export type StackConfig = {
    /** startStack options (stub, extra env). */
    opts: StackOpts;
    /** Stable per-project key → dist dir `.next-e2e/<distKey>`. One frontend
     *  per project, so the key uniquely identifies the live build dir (safe to
     *  reuse once the prior worker's process group is gone). */
    distKey: string;
};

type WorkerFixtures = {
    stackConfig: StackConfig;
    stack: Stack;
};

export const test = base.extend<object, WorkerFixtures>({
    // Overridden per project via `use.stackConfig` in playwright.config.ts.
    stackConfig: [
        { opts: {}, distKey: 'unset' },
        { option: true, scope: 'worker' },
    ],

    stack: [
        async ({ stackConfig }, use) => {
            const stack = await startStack({
                ...stackConfig.opts,
                distDir: `.next-e2e/${stackConfig.distKey}`,
            });
            try {
                await use(stack);
            } finally {
                await stack.stop();
            }
        },
        { scope: 'worker', timeout: 180_000 },
    ],
});

export { expect };
