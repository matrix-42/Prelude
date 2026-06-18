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
    return [
      {
        source: '/api/wiki_cache/:path*',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki_cache/:path*`,
      },
      {
        source: '/export/wiki/:path*',
        destination: `${TARGET_SERVER_BASE_URL}/export/wiki/:path*`,
      },
      {
        source: '/api/wiki_cache',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki_cache`,
      },
      {
        source: '/local_repo/structure',
        destination: `${TARGET_SERVER_BASE_URL}/local_repo/structure`,
      },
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
        source: '/api/wiki/generate',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/generate`,
      },
      {
        source: '/api/wiki/status/:job_id',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/status/:job_id`,
      },
      {
        source: '/api/wiki/jobs/:job_id',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/jobs/:job_id`,
      },
      {
        source: '/api/wiki/guidance',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/guidance`,
      },
      {
        source: '/api/wiki/guidance/regenerate',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/guidance/regenerate`,
      },
      {
        source: '/api/wiki/projects',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/projects`,
      },
      // Job-system endpoints (slices 8/12c/13a–14/15 from feat/job-system).
      {
        source: '/api/jobs',
        destination: `${TARGET_SERVER_BASE_URL}/api/jobs`,
      },
      {
        source: '/api/jobs/:job_id',
        destination: `${TARGET_SERVER_BASE_URL}/api/jobs/:job_id`,
      },
      {
        source: '/api/jobs/:job_id/events',
        destination: `${TARGET_SERVER_BASE_URL}/api/jobs/:job_id/events`,
      },
      {
        source: '/api/jobs/:job_id/cancel',
        destination: `${TARGET_SERVER_BASE_URL}/api/jobs/:job_id/cancel`,
      },
      {
        source: '/api/jobs/:job_id/resume',
        destination: `${TARGET_SERVER_BASE_URL}/api/jobs/:job_id/resume`,
      },
      {
        source: '/api/jobs/trigger/:job_type',
        destination: `${TARGET_SERVER_BASE_URL}/api/jobs/trigger/:job_type`,
      },
      {
        source: '/api/schedules',
        destination: `${TARGET_SERVER_BASE_URL}/api/schedules`,
      },
      {
        source: '/api/schedules/:job_type/:repo_key',
        destination: `${TARGET_SERVER_BASE_URL}/api/schedules/:job_type/:repo_key`,
      },
      {
        source: '/api/quota',
        destination: `${TARGET_SERVER_BASE_URL}/api/quota`,
      },
      {
        source: '/api/cron/preview',
        destination: `${TARGET_SERVER_BASE_URL}/api/cron/preview`,
      },
      // Auto Correction toggle (conflict feedback loop). The SettingsMenu
      // calls this GET/PUT from the browser; without a rewrite it would
      // have to go cross-origin via backendHttpUrl(), which bakes the
      // backend port into the client bundle and breaks whenever that port
      // is stale (e.g. a test stack leaking into the shared .next cache).
      {
        source: '/api/settings/auto-correction',
        destination: `${TARGET_SERVER_BASE_URL}/api/settings/auto-correction`,
      },
      // Phase 4 branch-as-identity endpoints. Without these the
      // Next.js dev server returns 404 (it only handles the rewrite
      // sources listed here), which surfaces in the FE as
      // "Could not resolve the branch for this repository (status 404)"
      // and similar opaque failures.
      {
        source: '/api/branch/canonical',
        destination: `${TARGET_SERVER_BASE_URL}/api/branch/canonical`,
      },
      {
        source: '/api/secrets/token',
        destination: `${TARGET_SERVER_BASE_URL}/api/secrets/token`,
      },
      {
        source: '/api/wiki/lookup/resolve',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/lookup/resolve`,
      },
      {
        source: '/api/wiki/lookup/list',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/lookup/list`,
      },
      {
        source: '/api/wiki/lookup/list/:key',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/lookup/list/:key`,
      },
      {
        source: '/api/wiki/lookup/page/:key/:page_id',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/lookup/page/:key/:page_id`,
      },
      {
        source: '/api/wiki/lookup/search/:key',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/lookup/search/:key`,
      },
      {
        source: '/api/wiki/skill-package/:key',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/skill-package/:key`,
      },
      {
        source: '/api/wiki/pages-zip/:key',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/pages-zip/:key`,
      },
      {
        source: '/api/wiki/filters',
        destination: `${TARGET_SERVER_BASE_URL}/api/wiki/filters`,
      },
      {
        source: '/api/processed_projects',
        destination: `${TARGET_SERVER_BASE_URL}/api/processed_projects`,
      },
    ];
  },
};

export default nextConfig;
