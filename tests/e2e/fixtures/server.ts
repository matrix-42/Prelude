/**
 * Backend + frontend spawner for Playwright E2E.
 *
 * Per `docs/SCHEDULER_UI_TEST_PLAN.md` §1.2 (Mock backend for E2E):
 * spawns the FastAPI app on an ephemeral port with PRELUDE_TEST_HANDLER
 * set per spec, then the Next.js dev server pointed at that backend.
 *
 * Usage in a spec:
 *
 *     import { test, expect } from '@playwright/test';
 *     import { startStack, type Stack } from '../fixtures/server';
 *
 *     test.describe('jobs page', () => {
 *         let stack: Stack;
 *         test.beforeAll(async () => {
 *             stack = await startStack({ stub: 'instant_complete' });
 *         });
 *         test.afterAll(async () => stack && stack.stop());
 *
 *         test('renders empty state', async ({ page }) => {
 *             await page.goto(`${stack.frontendURL}/jobs`);
 *             await expect(page.getByTestId('jobs-empty-state')).toBeVisible();
 *         });
 *     });
 */
import { spawn, type ChildProcess } from 'child_process';
import { mkdtempSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';

const REPO_ROOT = join(__dirname, '..', '..', '..');

export type StubName =
    | 'instant_complete'
    | 'slow_running'
    | 'rate_limit_then_complete'
    | 'rate_limit_persistent'
    | 'always_fail'
    | 'retryable_then_complete';

export interface StackOpts {
    stub?: StubName;
    /** Extra env vars passed to both backend and frontend. */
    env?: Record<string, string>;
}

export interface Stack {
    backendPort: number;
    frontendPort: number;
    backendURL: string;
    frontendURL: string;
    /** The tmp HOME directory the backend uses for `~/.prelude` and
     *  the path allow-list. Specs that need to create repos for
     *  `/local_repo/structure` to read should put them here. */
    tmpHome: string;
    stop: () => Promise<void>;
    stack: { backend: ChildProcess; frontend: ChildProcess };
}

async function pickFreePort(): Promise<number> {
    const net = await import('net');
    return new Promise((resolve, reject) => {
        const srv = net.createServer();
        srv.unref();
        srv.on('error', reject);
        srv.listen(0, () => {
            const addr = srv.address();
            const port = typeof addr === 'object' && addr ? addr.port : 0;
            srv.close(() => resolve(port));
        });
    });
}

async function waitForHTTP(url: string, timeoutMs = 30_000): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    let lastErr: unknown;
    while (Date.now() < deadline) {
        try {
            const res = await fetch(url);
            if (res.ok) return;
            lastErr = new Error(`HTTP ${res.status}`);
        } catch (e) {
            lastErr = e;
        }
        await new Promise((r) => setTimeout(r, 200));
    }
    throw new Error(
        `Timed out waiting for ${url} after ${timeoutMs}ms; last error: ${String(lastErr)}`
    );
}

/**
 * Spawn backend + frontend on ephemeral ports. Backend runs against a tmp
 * SQLite DB and a tmp wiki cache root so tests don't collide with the
 * developer's real ~/.prelude.
 */
export async function startStack(opts: StackOpts = {}): Promise<Stack> {
    const backendPort = await pickFreePort();
    const frontendPort = await pickFreePort();

    const tmpHome = mkdtempSync(join(tmpdir(), 'prelude-e2e-'));
    const dbPath = join(tmpHome, 'jobs.db');

    const sharedEnv = {
        ...process.env,
        ...opts.env,
        // Test isolation: tmp HOME redirects ~/.prelude.
        HOME: tmpHome,
        PRELUDE_DB_PATH: dbPath,
        PRELUDE_TIMEZONE: 'UTC',
        PRELUDE_SHUTDOWN_GRACE_SECONDS: '5',
        // Auto-allow tmp_path for /local_repo/structure.
        PRELUDE_LOCAL_REPO_ROOTS: tmpHome,
        // Ensure NODE_ENV doesn't trigger watchfiles in test runs.
        // `as const` so it types as the "production" literal (not `string`),
        // satisfying spawn()'s NodeJS.ProcessEnv union for NODE_ENV.
        NODE_ENV: 'production' as const,
    };

    const backendEnv = {
        ...sharedEnv,
        PORT: String(backendPort),
        ...(opts.stub ? { PRELUDE_TEST_HANDLER: opts.stub } : {}),
    };

    const backend = spawn(
        'api/.venv/bin/python',
        ['-m', 'api.main', '--port', String(backendPort)],
        { cwd: REPO_ROOT, env: backendEnv, stdio: ['ignore', 'pipe', 'pipe'] }
    );
    backend.stdout?.on('data', (d) => process.stdout.write(`[bk] ${d}`));
    backend.stderr?.on('data', (d) => process.stderr.write(`[bk] ${d}`));

    await waitForHTTP(`http://localhost:${backendPort}/health`, 30_000);

    // Isolated build dir (see next.config.ts `distDir`): a test's Next dev
    // server must NOT share the developer's `.next` cache, or its random
    // NEXT_PUBLIC_BACKEND_PORT gets baked into shared client chunks and the
    // dev app starts calling a dead port (ERR_CONNECTION_REFUSED). One shared
    // `.next-e2e` (not per-port) keeps it warm across specs and adds a single
    // stable `.next-e2e/types` entry to tsconfig rather than one per port.
    const frontendEnv = {
        ...sharedEnv,
        PORT: String(frontendPort),
        FRONT_PORT: String(frontendPort),
        NEXT_PUBLIC_BACKEND_PORT: String(backendPort),
        NEXT_DIST_DIR: '.next-e2e',
    };

    // Use Next.js dev server so we can hit pages directly without a build step.
    const frontend = spawn(
        'npx',
        ['next', 'dev', '--turbopack', '--port', String(frontendPort)],
        { cwd: REPO_ROOT, env: frontendEnv, stdio: ['ignore', 'pipe', 'pipe'] }
    );
    frontend.stdout?.on('data', (d) => process.stdout.write(`[fe] ${d}`));
    frontend.stderr?.on('data', (d) => process.stderr.write(`[fe] ${d}`));

    // Isolated dir = cold turbopack compile on first run; allow generous time.
    await waitForHTTP(`http://localhost:${frontendPort}`, 120_000);

    const stop = async () => {
        const kill = (p: ChildProcess) =>
            new Promise<void>((resolve) => {
                if (p.killed || p.exitCode !== null) return resolve();
                p.once('exit', () => resolve());
                p.kill('SIGTERM');
                setTimeout(() => {
                    if (p.exitCode === null) p.kill('SIGKILL');
                }, 3000);
            });
        await Promise.all([kill(frontend), kill(backend)]);
    };

    return {
        backendPort,
        frontendPort,
        backendURL: `http://localhost:${backendPort}`,
        frontendURL: `http://localhost:${frontendPort}`,
        tmpHome,
        stop,
        stack: { backend, frontend },
    };
}
