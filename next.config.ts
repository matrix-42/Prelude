import type { NextConfig } from "next";

// next.config.ts is server-side Node (loaded at startup by Next.js),
// so it always reaches FastAPI over loopback. Port comes from the same
// env chain as the rest of the app: NEXT_PUBLIC_BACKEND_PORT (preferred),
// else PORT, else 8001 as a last resort.
const TARGET_SERVER_BASE_URL = `http://localhost:${process.env.NEXT_PUBLIC_BACKEND_PORT || process.env.PORT || '8001'}`;

const nextConfig: NextConfig = {
  /* config options here */
  output: 'standalone',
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
    ];
  },
};

export default nextConfig;
