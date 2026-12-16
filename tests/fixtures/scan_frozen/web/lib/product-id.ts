// ─────────────────────────────────────────────────────────────────────────────
// lib/product-id.ts — product id parsing (#217), shared by the product page
// (app/proizvod/[id]/page.tsx, which imports AND re-exports both functions
// below) and the pre-stream 404 guard in proxy.ts (#961, PR #1007; #728
// renamed middleware.ts → proxy.ts). PURE: zero imports, so it is safe in
// the proxy runtime and in vitest without any vi.mock. Keeping the single
// implementation here means the proxy check and the page's own notFound()
// can never drift: a URL the page would 404 is exactly a URL the proxy
// rewrites to the not-found route (and vice versa).
//
// Merge resolution on PR #1007: main evolved parseId in page.tsx (#748/#719
// hyphenated chain codes; #757 registry-gated splits — Luna review rounds).
// That logic moved here VERBATIM (main's behaviour, main's code, not a re-
// implementation), and parseBareEan (#789 bare numeric EANs) moved here too,
// so the guard's validity check is literally the page's own
// `parseId(id) ?? parseBareEan(id)` — no drift possible. The chain registry
// main's parseId consults lives in lib/api.ts (LIVE_CHAIN_NAMES /
// isKnownChainCode, edge-unsafe for this module); it is copied below as a
// pure set so this file stays zero-import, and the copy is pinned against
// the real registry by chain-name.test.ts — a lagging copy turns into a red
// build, not a route 404.
// ─────────────────────────────────────────────────────────────────────────────

// Issues #748/#719/#757: parseId disambiguates `<slug>-<chain:product_id>`
// ids against the REGISTER of chain codes. Pure copy of the keys of
// lib/api.ts's LIVE_CHAIN_NAMES (GET /v2/chains/ serves 36 codes — probed
// 2026-12-09 — plus brodokomerc and stanic pre-mapped; see chain-name.test.ts
// for the exact list and the pin). This file must stay zero-import (the #961
// guard imports it), so the registry is duplicated here on purpose.
const CHAIN_CODES: ReadonlySet<string> = new Set([
  "bipa",
  "boso",
  "branka",
  "brodokomerc",
  "bure",
  "djelo_vodice",
  "dm",
  "dukat",
  "eurospin",
  "gavranovic",
  "ina",
  "inovine",
  "jadranka_trgovina",
  "kaufland",
  "konzum",
  "ktc",
  "lidl",
  "lorenco",
  "metro",
  "mueller",
  "ntl",
  "petcentar",
  "petrol",
  "pivac",
  "plodine",
  "ribola",
  "roto",
  "spar",
  "stanic",
  "stridon",
  "studenac",
  "tisak",
  "tommy",
  "trgocentar",
  "trgovina-krk",
  "vrutak",
  "zabac",
  "zoocity",])

/** Registry membership — the SAME contract as lib/api.ts's isKnownChainCode
 *  (pinned against it by chain-name.test.ts, PR #1007 merge resolution). */
export function isKnownChainCode(code: string): boolean {
  return CHAIN_CODES.has(code);
}

// Issue #217: the id is `<slug>-<ean>` where the EAN is EITHER a numeric
// 6-14 digit EAN/UPC OR a chain-prefixed pseudo-EAN `chain:product_id`
// (crawler writes e.g. `spar:26055`, `bure:29`, `djelo_vodice:123456`,
// `branka:3944/936` — product ids are digits, optionally slash-separated).
// Issue #748/#719: chain codes may contain HYPHENS (e.g. `trgovina-krk`),
// so the old "split at the last dash" rule cuts inside the chain code and
// 404s every such product page. The chain-code charset below is widened to
// allow `-` as an INTERNAL separator only (a safe allowlist: no leading,
// trailing or doubled separators, no uppercase), and the split point for a
// pseudo-EAN is disambiguated with the chain registry: every dash position
// is a candidate split, and the one whose chain prefix is a REGISTERED
// chain code (isKnownChainCode) wins — longest registered chain first.
// Issue #757 (Luna review, second round): an UNREGISTERED candidate is a
// guess, not a chain — `def` in `abc-def:123` may be slug text and the
// chain is unknown — so the "longest allowlist-valid candidate" fallback
// (which consumed slug text) is removed. Issue #757 (Luna review, fourth
// round): the historical last-dash fallback is ALSO registry-gated for
// pseudo-EAN tails — with no registered candidate the tail's chain prefix
// is unregistered, so a pseudo-EAN tail is rejected outright (the route
// 404s honestly via notFound()) instead of fabricating an EAN like
// `drogerie:123` out of `mlijeko-dm-drogerie:123`. Numeric tails are
// unambiguous and keep the historical split. Issue #757 (Luna review,
// fifth round) asked for either deterministic parsing of unregistered
// hyphenated chains OR constraining generated links to registered chains
// verified against the API. The second option is the chosen remedy and is
// verified: GET /v2/chains/ serves 36 codes (probed 2026-12-09), all
// present in the registry, and the API cannot resolve an unregistered code
// (`dm-drogerie:123` -> 404); every /proizvod/ href the site generates
// carries an API product EAN or a scanned numeric barcode. The constraint
// is pinned by chain-name.test.ts ("registry covers every chain the API
// can serve") — a registry that falls behind the API turns into a red
// build, not a 404. Issue #757 (Luna review, sixth round): a pseudo-EAN
// candidate must carry EXACTLY ONE colon — `mlijeko-dm:123:456` is
// malformed even though `dm` is registered (the suffix after its first
// colon holds another colon), so it is rejected (honest route 404) instead
// of accepting a registered chain code found anywhere before a colon.
// Pinned by parse-id.test.ts. Exported for unit tests only.
export function parseId(id: string): { slug: string; ean: string } | null {
  // Next.js hands the [id] param percent-encoded (":" arrives as "%3A"),
  // so decode first. decodeURIComponent throws on malformed sequences
  // ("%zz", a bare "%") — keep the raw id then; the patterns simply
  // won't match garbage.
  let decoded = id;
  try {
    decoded = decodeURIComponent(id);
  } catch {
    // keep raw
  }
  // Pseudo-EAN path (#217/#748): a pseudo-EAN always carries exactly one
  // colon; the product id after the LAST colon must be digits (optionally
  // slash-separated). The chain code is the token between one of the
  // candidate dashes and that colon.
  const colon = decoded.lastIndexOf(":");
  if (colon >= 0 && /^\d[\d/]*$/.test(decoded.slice(colon + 1))) {
    let best: { slug: string; ean: string } | null = null;
    let bestChainLen = -1;
    // Scan every dash position left of the colon as a candidate split.
    for (let i = decoded.lastIndexOf("-", colon); i > 0; i = decoded.lastIndexOf("-", i - 1)) {
      // Issue #757 (Luna review, sixth round): the candidate tail —
      // everything from the candidate dash to the end of the id — must
      // carry EXACTLY ONE colon. `mlijeko-dm:123:456` has two: `dm` is
      // registered, but the suffix after its first colon holds another
      // colon, so no split of the id is a valid `chain:product_id`.
      // Reject the malformed candidate outright (the route 404s honestly
      // via notFound()) instead of accepting a registered chain code
      // found anywhere before a colon (which would misparse the id as
      // chain `dm` + EAN `123:456`).
      const candidate = decoded.slice(i + 1);
      const firstColon = candidate.indexOf(":");
      if (firstColon < 0 || candidate.indexOf(":", firstColon + 1) !== -1) continue;
      const chain = decoded.slice(i + 1, colon);
      // Safe allowlist: lowercase letters/digits joined by single
      // `-`, `_` or `.` separators — no leading/trailing/doubled
      // separators, no uppercase, non-empty (#748 widened `-` into the
      // existing `[._]` separator class).
      if (!/^[a-z0-9]+(?:[-._][a-z0-9]+)*$/.test(chain)) continue;
      // The registry — not a guess from the URL — decides which candidate
      // tail is a real chain prefix. Issue #757 (Luna FIX): an UNREGISTERED
      // candidate is a guess (e.g. `def` in `abc-def:123` may be slug text),
      // so it never wins a "longest suffix" fallback; with no registered
      // candidate the historical last-dash split below stands.
      if (isKnownChainCode(chain)) {
        if (chain.length > bestChainLen) {
          bestChainLen = chain.length;
          best = { slug: decoded.slice(0, i), ean: decoded.slice(i + 1) };
        }
      }
    }
    if (best) return best;
  }
  // Historical last-dash split, registry-gated for pseudo-EAN tails
  // (#757, Luna FIX). A NUMERIC tail (6-14 digits) is unambiguous — it
  // cannot carry a chain prefix — so it keeps the pre-#748 split. A
  // pseudo-EAN tail reaching here means the registry scan above found no
  // registered chain candidate, so the tail's chain prefix is UNREGISTERED:
  // `drogerie` in `mlijeko-dm-drogerie:123` may be slug text and the real
  // chain may be `dm-drogerie`, cut inside by the last dash. Accepting such
  // a tail fabricates an EAN (`drogerie:123`) the product lookup cannot
  // resolve, so valid shared links 404 on a misleading lookup. Reject
  // instead: the route 404s honestly via notFound() rather than misparsing.
  // (A registered tail would already have won in the scan above, so this
  // gate is registry-backed by construction, not positional.)
  const cut = decoded.lastIndexOf("-");
  if (cut <= 0) return null; // no dash, or no slug before it
  const ean = decoded.slice(cut + 1);
  if (!/^\d{6,14}$/.test(ean)) return null; // pseudo-EAN tails: registry-decided above
  return { slug: decoded.slice(0, cut), ean };
}

// Issue #789 (S3): a BARE numeric EAN (no dash, no slug) — the price API
// accepts it and shared-cart links carry it, but the route only resolved the
// canonical `slug-EAN` form, so /proizvod/<ean> rendered "Proizvod nije
// pronađen" with HTTP 200 (soft 404) even though the product exists.
// parseId() keeps its slug-anchored contract (pinned by parse-id.test.ts);
// this sibling recognises the bare form and returns an EMPTY slug, so the
// existing product lookup resolves the product by EAN alone and the
// canonicalization below redirects to `<slug>-<ean>`. notFound() still fires
// only when the EAN genuinely does not resolve. Exported for unit tests.
export function parseBareEan(id: string): { slug: string; ean: string } | null {
  // Same percent-decoding as parseId (Next.js delivers the [id] param
  // encoded; decodeURIComponent throws on malformed sequences → keep raw).
  let decoded = id;
  try {
    decoded = decodeURIComponent(id);
  } catch {
    // keep raw
  }
  return /^\d{6,14}$/.test(decoded) ? { slug: "", ean: decoded } : null;
}

// Issue #1126 (PR #1202, Luna review): the 6-14 digit grammar above is
// NECESSARY but not SUFFICIENT for a real barcode — a REAL GTIN must (a) be
// one of the canonical GTIN lengths and (b) carry a valid GS1 mod-10 check
// digit. This is the port of the project's canonical validator,
// cjena_etl/checks.py's `gtin_check_digit`/`gtin_is_valid` (GTIN_LENGTHS =
// 8/12/13/14), with the weights DERIVED FROM THE CODE LENGTH (Luna round 2):
// the check digit carries weight 1 and the digit immediately left of it
// ALWAYS carries weight 3, so the leftmost payload digit carries 3 when the
// payload (length-1 digits) is ODD — GTIN-8 (payload 7), GTIN-12 (payload
// 11), GTIN-14 (payload 13) — and 1 when the payload is EVEN: GTIN-13
// (payload 12). The per-length patterns:
//   GTIN-8  (payload 7):  3,1,3,1,3,1,3        | check
//   GTIN-12 (payload 11): 3,1,3,1,3,1,3,1,3,1,3 | check
//   GTIN-13 (payload 12): 1,3,1,3,1,3,1,3,1,3,1,3 | check
//   GTIN-14 (payload 13): 3,1,3,1,3,1,3,1,3,1,3,1,3 | check
// Verified against the canonical validator: 0 mismatches over 300k random
// codes of every length 6-15 AND exhaustively over all 10M 7-digit payloads
// (fix-1202-luna differential, 2026-12-10). Same mod-10 rule as the scan
// resolver's gtin12CheckDigit (app/scan/resolve/route.ts, #183). Pure and
// zero-import like the rest of this module, so the product page, the proxy
// guard and the search dedupe (#1126) all validate barcodes against ONE
// implementation.
export function isValidGtin(code: string): boolean {
  // Canonical GTIN lengths only (cjena_etl/checks.py GTIN_LENGTHS) — a
  // 6/7/9/10/11-digit code is NOT a GTIN whatever its arithmetic says.
  if (code.length !== 8 && code.length !== 12 && code.length !== 13 && code.length !== 14) return false;
  if (!/^\d+$/.test(code)) return false;
  const payload = code.slice(0, -1);
  // Weight of the LEFTMOST payload digit, derived from the length: the
  // digit left of the check digit always carries 3, weights alternate
  // leftward — so odd payloads start at 3, even payloads at 1.
  const leftWeight = payload.length % 2 === 1 ? 3 : 1;
  let total = 0;
  for (let i = 0, w = leftWeight; i < payload.length; i++, w = w === 3 ? 1 : 3) {
    total += Number(payload[i]) * w;
  }
  return (10 - (total % 10)) % 10 === Number(code[code.length - 1]);
}
