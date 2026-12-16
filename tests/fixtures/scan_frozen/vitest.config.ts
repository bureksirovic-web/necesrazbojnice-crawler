// Vitest config for the frozen scan-resolver replay (Luna #652 r7).
// Root is tests/fixtures/scan_frozen: the staged fixture (resolve.test.ts +
// inputs.json + djakovo.jsonl) lives here, and "@" / "#ssr-client-proof"
// resolve into the pinned web snapshot (web-snapshot/) so the test runs
// without the private hr web checkout or CJENA_WEB_READ_TOKEN.
import { defineConfig } from "vitest/config";
import { fileURLToPath } from "node:url";

const snapshot = fileURLToPath(new URL("./web-snapshot", import.meta.url));

export default defineConfig({
  resolve: {
    alias: {
      "@": snapshot,
      "#ssr-client-proof": `${snapshot}/lib/ssr-client-proof.ts`,
    },
  },
  test: {
    environment: "node",
    include: ["*.test.ts"],
  },
});
