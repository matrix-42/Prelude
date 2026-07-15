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
import { mkdtempSync, rmSync } from 'fs';
import { homedir, tmpdir } from 'os';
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
    /** Next build dir for this frontend's `next dev` (NEXT_DIST_DIR). Give each
     *  concurrently-live frontend a DISTINCT dir (e.g. `.next-e2e/fast-instant`)
     *  so parallel projects never write the same dist; defaults to the shared
     *  `.next-e2e` for the legacy per-spec (serial) callers. */
    distDir?: string;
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
 * Terminate a child AND its whole process group (the child is spawned
 * `detached`, so it leads its own group). Kills grandchildren too — e.g.
 * `next dev`'s turbopack workers — so nothing is orphaned/reparented to PID 1.
 * TERM the group, then KILL it after a grace window. Resolves when the direct
 * child exits (or immediately if it is already gone). Safe to call twice.
 */
function killGroup(p: ChildProcess): Promise<void> {
    return new Promise((resolve) => {
        if (!p.pid) return resolve();
        const pgid = -p.pid; // negative PID = the whole process group
        // True once NO process remains in the group. Signal 0 = existence
        // probe; ESRCH means the group is empty. This is what lets the caller
        // rmSync tmpHome safely: a grandchild still handling SIGTERM (a dying
        // turbopack worker) can write $HOME/Library/Preferences/nextjs-nodejs
        // AFTER an early rmSync, recreating the dir — so we must wait until the
        // whole group is reaped, not just until the direct child exits.
        const groupDead = () => {
            try { process.kill(pgid, 0); return false; } catch { return true; }
        };
        try { process.kill(pgid, 'SIGTERM'); } catch { return resolve(); }
        // Escalate to SIGKILL shortly after TERM (tests don't need graceful
        // uvicorn shutdown), then poll until the group is provably empty.
        setTimeout(() => { try { process.kill(pgid, 'SIGKILL'); } catch { /* gone */ } }, 500);
        const started = Date.now();
        const tick = () => {
            if (groupDead() || Date.now() - started > 8000) return resolve();
            setTimeout(tick, 50);
        };
        setTimeout(tick, 50);
    });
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
        // Test isolation: tmp HOME redirects the BACKEND's ~/.prelude. (The
        // frontend overrides HOME back to the real home below — see frontendEnv.)
        HOME: tmpHome,
        NEXT_TELEMETRY_DISABLED: '1',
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
        { cwd: REPO_ROOT, env: backendEnv, stdio: ['ignore', 'pipe', 'pipe'], detached: true }
    );
    backend.stdout?.on('data', (d) => process.stdout.write(`[bk] ${d}`));
    backend.stderr?.on('data', (d) => process.stderr.write(`[bk] ${d}`));

    try {
        await waitForHTTP(`http://localhost:${backendPort}/health`, 30_000);
    } catch (e) {
        // Startup rollback: don't leak the backend (or the tmp HOME) if health never came up.
        await killGroup(backend);
        try { rmSync(tmpHome, { recursive: true, force: true }); } catch { /* best effort */ }
        throw e;
    }

    // Isolated build dir (see next.config.ts `distDir`): a test's Next dev
    // server must NOT share the developer's `.next` cache, or its random
    // NEXT_PUBLIC_BACKEND_PORT gets baked into shared client chunks and the
    // dev app starts calling a dead port (ERR_CONNECTION_REFUSED). One shared
    // `.next-e2e` (not per-port) keeps it warm across specs and adds a single
    // stable `.next-e2e/types` entry to tsconfig rather than one per port.
    const frontendEnv = {
        ...sharedEnv,
        // The frontend reads nothing from ~/.prelude (only the backend does), so
        // give it the REAL home. This keeps Next's telemetry write
        // ($HOME/Library/Preferences/nextjs-nodejs/config.json) out of tmpHome —
        // that write is done by a DETACHED session process that outlives the
        // stack and would otherwise recreate tmpHome/Library right after
        // stop()'s rmSync, leaking a 4K dir per stack. Pointed at the real home
        // it lands in the same file dev's `next dev` already uses (harmless).
        HOME: homedir(),
        PORT: String(frontendPort),
        FRONT_PORT: String(frontendPort),
        NEXT_PUBLIC_BACKEND_PORT: String(backendPort),
        NEXT_DIST_DIR: opts.distDir ?? '.next-e2e',
    };

    // Use Next.js dev server so we can hit pages directly without a build step.
    const frontend = spawn(
        'npx',
        ['next', 'dev', '--turbopack', '--port', String(frontendPort)],
        { cwd: REPO_ROOT, env: frontendEnv, stdio: ['ignore', 'pipe', 'pipe'], detached: true }
    );
    frontend.stdout?.on('data', (d) => process.stdout.write(`[fe] ${d}`));
    frontend.stderr?.on('data', (d) => process.stderr.write(`[fe] ${d}`));

    // Isolated dir = cold turbopack compile on first run; allow generous time.
    try {
        await waitForHTTP(`http://localhost:${frontendPort}`, 120_000);
    } catch (e) {
        // Startup rollback: tear down BOTH process groups + the tmp HOME so a
        // frontend that never compiled doesn't leak the backend or the dir.
        await Promise.all([killGroup(frontend), killGroup(backend)]);
        try { rmSync(tmpHome, { recursive: true, force: true }); } catch { /* best effort */ }
        throw e;
    }

    let stopped = false;
    const stop = async () => {
        if (stopped) return; // idempotent: a worker fixture's finally + a spec's afterAll may both call it
        stopped = true;
        // Kill whole process GROUPS (turbopack workers, uvicorn children) — not
        // just the direct npx/python PIDs — so nothing reparents to PID 1.
        await Promise.all([killGroup(frontend), killGroup(backend)]);
        // Remove the tmp HOME now the processes holding it are gone — fixes the
        // accumulating prelude-e2e-* leak (the review found ~1378 left behind).
        // (Specs that start MULTIPLE stacks in one file but only stop() the last
        // still leak the earlier ones until they migrate to the worker fixture.)
        try { rmSync(tmpHome, { recursive: true, force: true }); } catch { /* best effort */ }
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
