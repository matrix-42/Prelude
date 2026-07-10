import { defineConfig } from 'vitest/config';
import { fileURLToPath } from 'node:url';

// Frontend unit-test layer (first slice — see the model tests + RTL specs
// under tests/unit/). Deliberately minimal: jsdom, the @/ alias mirrored
// from tsconfig, and esbuild's automatic JSX runtime so the React 19
// components under test transform without an extra babel/plugin dependency.
export default defineConfig({
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  // The root tsconfig sets `jsx: "preserve"` (a Next.js requirement), so the
  // transform must be told to compile JSX itself. With Vite 8 (OXC-based)
  // the `esbuild` option is IGNORED whenever `oxc` is also set — and Vitest's
  // internal config hook always sets `oxc: { target: 'node18' }` — so the
  // `oxc.jsx` option (deep-merged with Vitest's) is the one that works.
  // The automatic React runtime matches Next's own JSX handling.
  oxc: {
    jsx: { runtime: 'automatic' },
  },
  test: {
    environment: 'jsdom',
    include: ['tests/unit/**/*.test.ts?(x)'],
    setupFiles: ['tests/unit/setup.ts'],
    css: false,
    // Explicit imports in every spec (no injected globals) — keeps the root
    // tsconfig untouched (no need to add vitest/globals to its `types`).
    globals: false,
  },
});
