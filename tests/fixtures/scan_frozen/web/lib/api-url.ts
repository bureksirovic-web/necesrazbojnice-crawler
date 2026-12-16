/** Resolve price API paths on the server and through the same-origin proxy in browsers. */
export function v2Url(path: string): string {
  if (typeof window !== "undefined") return `/api/v2${path}`;
  const base = process.env.CJENA_API_BASE?.trim().replace(/\/+$/, "");
  if (base) return `${base}/v2${path}`;
  // Server fallback when CJENA_API_BASE is unset: Node's fetch() rejects a
  // RELATIVE url ("TypeError: Failed to parse URL"), so the pre-proxy default
  // of main (route.ts: API_BASE = CJENA_API_BASE ?? "http://127.0.0.1:8123")
  // is restored here. The v2 API listener is loopback-only
  // (deploy/cjena-api.service: uvicorn --host 127.0.0.1 --port 8123), which
  // the server CAN reach directly; the /api/v2 proxy exists for browsers,
  // where the relative path above is the correct same-origin form. Without
  // this fallback every server-side fetchV2/registerUser/proxy fetch 502s.
  return `http://127.0.0.1:8123/v2${path}`;
}
