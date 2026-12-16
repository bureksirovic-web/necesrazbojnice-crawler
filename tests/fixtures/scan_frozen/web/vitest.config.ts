import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vitest/config';

// Raised from the vitest default (5 s) to absorb contention on loaded
// self-hosted CI runners, where saved-cart/basket-safety tests were
// observed at 14.75 s vs ~0.93 s locally (bureksirovic-web/cjena-hr#645).
export default defineConfig({
  // tsconfig.json maps "@/*" -> "./*" and Next.js resolves it at build time,
  // but vitest's resolver does not read tsconfig paths (the repo convention
  // is to `vi.mock("@/...")` by specifier, which needs no resolution). The
  // ONE test that imports a real module under `@/` — app/obavijesti/
  // error-propagation.test.tsx, which renders app/obavijesti/page.tsx — needs
  // the alias spelled out. Found by the #629 CI run after rebase: this file
  // landed on main after the last green main CI run (d0ef9b1), so main's CI
  // never executed it. Alias added here; no product code touched.
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('.', import.meta.url)),
    },
  },
  test: {
    testTimeout: 20000,
    // hr#1760: `next build` standalone output copies acceptance/ (incl.
    // run.test.ts) into .next/standalone/; without this exclude vitest runs
    // the stale copy too (and its import.meta.dirname-resolved expect/ TSVs
    // are absent there → spurious FAILs).
    exclude: ['**/node_modules/**', '**/dist/**', '.next/**'],
    // Test-infra fix for flaky CI: beforeEach hooks in
    // app/api/home-staples/route.test.ts and lib/api-cache.test.ts do heavy
    // `await import()` after vi.resetModules() and hit vitest's default
    // 10 s hookTimeout under CI resource contention (HookTimeoutError),
    // while passing in isolation. Config-only; no test logic changed.
    hookTimeout: 30000,
    // Pin the jsdom origin explicitly (review-723 Luna FIX): jsdom's default
    // URL can vary with vitest/jsdom versions, and ApiBaseGuardInit.dom.test.tsx
    // branches the guard verdict on window.location.protocol. Pinning the URL
    // makes the DOM test deterministic regardless of environment defaults.
    environmentOptions: {
      jsdom: {
        url: 'http://localhost:3000/',
      },
    },
  },
});