import type { NextConfig } from "next";

// next.config.ts is server-side Node (loaded at startup by Next.js).
// FastAPI lives on NEXT_PUBLIC_BACKEND_PORT — required, no default.
// Fail loud rather than guess; .env.example sets a value out of the box.
//
// Do NOT fall back to process.env.PORT — when Next is launched with
// `next dev --port 3000` it sets PORT=3000 in its own env, and the
// rewrite destination would point the proxy at itself (loopback to
// 3000) producing EADDRNOTAVAIL errors and 500s on every /api/* hit.
//
// Use 127.0.0.1 (not "localhost") on purpose. Node 18+ resolves
// localhost via DNS and prefers AAAA (::1) when /etc/hosts lists both.
// FastAPI here binds 0.0.0.0 (IPv4 only) — connecting to ::1 fails and
// the dev-mode proxy surfaces EAGAIN / ECONNRESET as 500s on /api/*.
const _BACKEND_PORT = process.env.NEXT_PUBLIC_BACKEND_PORT;
if (!_BACKEND_PORT) {
  throw new Error(
    "NEXT_PUBLIC_BACKEND_PORT is not set. Copy .env.example to .env " +
    "(`cp .env.example .env`) or run via ./scripts/start.sh."
  );
}
const TARGET_SERVER_BASE_URL = `http://127.0.0.1:${_BACKEND_PORT}`;

const nextConfig: NextConfig = {
  /* config options here */
  output: 'standalone',
  // Hide the Next.js dev overlay button (the floating "N" at bottom-left) —
  // dev-only cosmetic, user asked for it gone (2026-07-10). Takes effect on
  // the next dev-server start (config is read at startup, not hot-reloaded).
  devIndicators: false,
  // Build dir. Defaults to `.next`. E2E (startStack) overrides this via
  // NEXT_DIST_DIR so a test's Next dev server gets its OWN cache and never
  // shares/pollutes the running dev server's `.next` — which is how a stale
  // test NEXT_PUBLIC_BACKEND_PORT got baked into client chunks and broke
  // cross-origin calls with ERR_CONNECTION_REFUSED.
  distDir: process.env.NEXT_DIST_DIR || '.next',
  // Optimize build for Docker
  experimental: {
    optimizePackageImports: ['@mermaid-js/mermaid', 'react-syntax-highlighter'],
  },
  // Reduce memory usage during build
  webpack: (config, { isServer }) => {
    if (!isServer) {
      config.resolve.fallback = {
        ...config.resolve.fallback,
        fs: false,
      };
    }
    // Optimize bundle size
    config.optimization = {
      ...config.optimization,
      splitChunks: {
        chunks: 'all',
        cacheGroups: {
          vendor: {
            test: /[\\/]node_modules[\\/]/,
            name: 'vendors',
            chunks: 'all',
          },
        },
      },
    };
    return config;
  },
  async rewrites() {
    // Single-ingress (docs/SINGLE_INGRESS_IMPL.md S1): the frontend is the
    // one public origin; /api/* forwards to the backend.
    //
    // PRECEDENCE IS SUBTLE AND CONTRACTUAL (both failure modes observed
    // live, 2026-07-03):
    //  - plain rewrites (afterFiles tier) run AFTER static filesystem
    //    routes but BEFORE dynamic routes. A naive /api/:path* here
    //    hijacked the DYNAMIC token-injecting proxies
    //    (/api/stats/[...path], /api/wiki/conflicts/[key]) -> UI 403s.
    //  - a fallback-tier catch-all instead let the dynamic PAGE route
    //    [owner]/[repo] swallow every 2-segment /api endpoint
    //    (/api/quota, /api/jobs, ... rendered HTML).
    // Resolution: keep the catch-all in the afterFiles tier so it beats
    // dynamic pages, but EXCLUDE the two dynamic-proxy prefixes via
    // path-to-regexp so their route handlers keep control. Static route
    // handlers (audit, wiki/conflicts, wiki/filters, ...) win over this
    // tier by filesystem precedence regardless.
    return [
      {
        source: '/api/auth/status',
        destination: `${TARGET_SERVER_BASE_URL}/auth/status`,
      },
      {
        source: '/api/auth/validate',
        destination: `${TARGET_SERVER_BASE_URL}/auth/validate`,
      },
      {
        source: '/api/lang/config',
        destination: `${TARGET_SERVER_BASE_URL}/lang/config`,
      },
      {
        source: '/export/wiki/:path*',
        destination: `${TARGET_SERVER_BASE_URL}/export/wiki/:path*`,
      },
      {
        source: '/local_repo/structure',
        destination: `${TARGET_SERVER_BASE_URL}/local_repo/structure`,
      },
      {
        // Catch-all for every current AND future backend /api route,
        // minus the dynamic app-router proxy prefixes (see above).
        source: '/api/:path((?!stats/|stats$|wiki/conflicts/).*)',
        destination: `${TARGET_SERVER_BASE_URL}/api/:path`,
      },
    ];
  },
};

export default nextConfig;
