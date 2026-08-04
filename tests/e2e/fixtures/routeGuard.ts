/**
 * The fail-closed decision behind the routed fixture's API guard.
 *
 * Kept in its own dependency-free module so the decision table can be pinned
 * by the fast Vitest tier; `fixtures/routed.ts` imports Playwright and can only
 * run under the E2E tier.
 */

/** An exact method + pathname pair whose non-GET fallthrough is known-safe. */
export type Fallthrough = { method: string; path: string };

/** Methods that cannot mutate persistent state, so they may reach the shared backend. */
const SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);

/**
 * True when a request that no spec-level handler claimed must be aborted.
 *
 * A request is blocked when it can mutate state and is not explicitly
 * exempted. Exemptions match on EXACT method and EXACT pathname — never a
 * prefix or substring — so declaring `POST /api/branch/canonical` safe leaves
 * `POST /api/branch/canonical/cache` and `DELETE /api/branch/canonical`
 * blocked.
 */
export function shouldBlock(
    method: string,
    pathname: string,
    allowFallthrough: readonly Fallthrough[],
): boolean {
    if (SAFE_METHODS.has(method)) return false;
    return !allowFallthrough.some((a) => a.method === method && a.path === pathname);
}
