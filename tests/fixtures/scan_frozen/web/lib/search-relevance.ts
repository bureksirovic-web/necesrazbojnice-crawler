// lib/search-relevance.ts — short-query guard, query-synonym expansion and
// the explicit-multipack token matcher (hr#1757 [GROCERY-5]: the web stops
// deciding — every local staple re-rank rule is deleted; the v2 API's own
// relevance order renders verbatim).
//
// KEPT (the guide's keep list): MIN_QUERY_CHARS, isShortQuery,
// expandQuerySynonyms (issue #957 dialectal expansion), hasExplicitMultipack,
// explicitMultipackFanOutQuery, textMatchesExplicitMultipack (issue #1120/
// #1221), isConfidentSearchMatch (issue #1211 junk rescue).
// DELETED with hr#1757 (cleanup tail hr#1770): StapleRule, the RULES table,
// stapleRuleFor, plainIntentFor, ranksPlainStaples, prioritizesPrimaryStaple,
// namesOrdinaryStaple, relevanceTier, the plain-staple promotion re-rank
// (the #955 bicikl rule — API order is final now), the pet-chain
// exclusion (#1131), the wiper guard (#1234) and this file's legacy
// dedupeSearchHits (lib/search-dedupe.ts owns that).
//
// Short queries (<3 non-whitespace chars) are rejected BEFORE the API call:
// the v2 search endpoint answers 422 below 3 chars (trigram index needs >=3;
// see search-perf report, issue #56), so the old page rendered a misleading
// "Nema rezultata" instead of actionable guidance.
//
// ALL patterns below are written FOLDED (diacritics stripped: š→s, č→c,
// ž→z, ć→c, đ→dj) because matching runs on fold()ed text (lib/diacritics.ts).
// Since #678, fold() maps đ (U+0111) → dj and Đ → DJ before lowercasing
// (đ has no NFD decomposition), matching the town-slug convention; folded
// queries never contain đ, so every trigger is written in folded form
// ("deterđent" folds to "deterdjent", "deterdžent" to "deterdzent").

import { fold } from "./diacritics";

/** v2 /search/ contract: queries below this many non-whitespace chars are 422. */
export const MIN_QUERY_CHARS = 3;

/** True when the query has fewer than MIN_QUERY_CHARS non-whitespace chars. */
export function isShortQuery(query: string): boolean {
  return query.replace(/\s/g, "").length < MIN_QUERY_CHARS;
}

// ── #1211 (S1 incident): retrieval confidence gate ──────────────────────────
//
// "mljekozzzq" (Split, 2026-12-10, measured on :8123) answered 4 priced
// cosmetics: the v2 pg_trgm index matches the "mlje" trigrams inside the
// cosmetics' "MLJEKO"-class names, and the web layer rendered every returned
// row as a result. The genuine "mlijeko" search recovers 100 dairy rows, so
// the gate must bound the trigger WITHOUT second-guessing the server's own
// relevance: it rejects a query that is PURELY junk (every token a junk-
// suffixed stem — "mljekozzzq" ⊇ "mljeko" + "zzzq") and keeps every row any
// other query token confidently matches (#1268, Luna verdict on PR #1268:
// "mljekozzzq mlijeko" carries the genuine token "mlijeko" — one genuine
// token must rescue the genuine rows), so exact/typo/compound/partial/
// inflected genuine forms and server-side alias matches ("paracetamol" →
// "PRCT.PHARMAS") are untouched.
//
// Pure and keyword-based — no product data. Applied at the data boundary
// (lib/api.ts searchProducts) BEFORE the shelf truncation, so a nonsense
// term renders the page's honest "Nema rezultata" instead of priced
// cosmetics. Skipped for strictTownMatch (EAN barcode) queries, which match
// on EAN, not name.

/** Max trailing chars a query token may carry over a contained name token
 *  and still be a plausible inflection (Croatian suffixes -ima/-ama/-om/-em/
 *  -ih/-a/-e/-i/-u ≤ 3). Longer tails are junk ("zzzq"). */
const INFLECTION_SLACK = 3;

/** True when a tail carried by a query token over a contained name token is
 *  junk, not an inflection: longer than any measured Croatian suffix, or a
 *  single character repeated ("ooo", "zzzz" — the #1211 junk shapes). */
function junkyTail(tail: string): boolean {
  if (tail.length > INFLECTION_SLACK) return true;
  return /^(.)\1+$/.test(tail);
}

/**
 * Fold a token list the same way the gate reads names and brands:
 * diacritic-folded, split on non-alphanumerics.
 */
function foldTokens(text: string): string[] {
  return fold(text)
    .split(/[^a-z0-9]+/)
    .filter((t) => t.length > 0);
}

/**
 * #1268: Levenshtein distance ≤ 1 (one insertion, deletion or substitution)
 * — the gate's documented "one typo" tolerance, applied to the rescue
 * matcher. "mlijeko" vs "mljeko" (the spelling the app's own no-results
 * advice text tells users they meant) differs by one letter. Pure; no I/O.
 */
function editDistanceAtMostOne(a: string, b: string): boolean {
  if (a === b) return true;
  const la = a.length;
  const lb = b.length;
  const diff = Math.abs(la - lb);
  if (diff > 1) return false;
  if (diff === 1) {
    const longer = la > lb ? a : b;
    const shorter = la > lb ? b : a;
    for (let i = 0; i < longer.length; i++) {
      if (longer.slice(0, i) + longer.slice(i + 1) === shorter) return true;
    }
    return false;
  }
  // Same length, not equal: confident only when exactly one substitution.
  let mismatches = 0;
  for (let i = 0; i < la; i++) {
    if (a[i] !== b[i] && ++mismatches > 1) return false;
  }
  return true;
}

/**
 * #1268 (Luna verdict on PR #1268): does this query token CONFIDENTLY match
 * the product name or the brand? "Confidently" is the gate's documented
 * keep-set — exact, compound (query token contains a name token), partial
 * prefix (query token is a prefix of a name token ≥3 chars), a bounded
 * inflection (tail ≤ INFLECTION_SLACK, never a repeated-char junk tail), or
 * one typo (edit distance ≤ 1 between ≥4-char stems).
 * Pure; no product data.
 */
function queryTokenMatches(qt: string, tokens: readonly string[]): boolean {
  for (const nt of tokens) {
    if (nt.length < 3) continue; // single-char tokens ("i", "s", "a") are not stems
    const at = qt.indexOf(nt);
    if (at >= 0) {
      // Compound/partial: the name token sits inside the query token.
      if (at + nt.length === qt.length) return true; // exact
      if (!junkyTail(qt.slice(at + nt.length))) return true; // bounded inflection
    }
    // Partial prefix: the query token itself is a prefix of the name token.
    if (qt.length < nt.length && nt.startsWith(qt)) return true;
    // One typo between comparable stems (≥4 chars — distance-1 on shorter
    // tokens is too noisy to call a confident match).
    if (qt.length >= 4 && nt.length >= 4 && editDistanceAtMostOne(qt, nt)) return true;
  }
  return false;
}

/**
 * Retrieval confidence gate (#1211, rescoped by #1268). Returns false ONLY
 * when the query carries NO confident match for the row — a proven junk
 * relationship alone must not reject a row that another query token matches
 * exactly.
 *
 * Two halves:
 *  1. Junk relationship (the #1211 shape): a query token CONTAINS a name
 *     token (≥3 chars, folded) with a junk tail — "mljekozzzq" ⊇ "mljeko" +
 *     "zzzq", "mlijekooo" ⊇ "mlijeko" + "ooo". That is the exact shape the
 *     Split "mljekozzzq" incident produced (trigram hits inside the
 *     cosmetics' "MLJEKO" names).
 *  2. Rescue (#1268, Luna verdict on PR #1268): when the query carries more
 *     than one token, a junk relationship does NOT reject the row when
 *     ANOTHER query token confidently matches the product name or the brand
 *     (queryTokenMatches: exact, compound, partial-prefix or bounded
 *     inflection). "mljekozzzq mlijeko" contains the junk token AND the
 *     genuine token "mlijeko" — genuine milk results must not be hidden just
 *     because one token is junk. The rescue never fires for the pure
 *     nonsense term (one token: nothing else can rescue), so #1211's honest
 *     empty answer is intact.
 *
 * Every other row is kept and the API's own relevance order decides:
 * exact/typo/compound/partial/inflected genuine forms pass, and rows the
 * server matched via alias/trigram expansion the client cannot see
 * ("paracetamol" → "PRCT.PHARMAS", lib/api-paracetamol-1136.test.ts) are
 * never second-guessed. An empty query token set is never confident.
 *
 * Pure and keyword-based — no product data. Applied at the data boundary
 * (lib/api.ts searchProducts) BEFORE the shelf truncation. Skipped for
 * strictTownMatch (EAN barcode) queries, which match on EAN, not name.
 */
export function isConfidentSearchMatch(
  query: string,
  productName: string,
  brand?: string | null,
): boolean {
  const qTokens = foldTokens(query);
  if (qTokens.length === 0) return false;
  const nTokens = foldTokens(`${productName} ${brand ?? ""}`);
  if (nTokens.length === 0) return false;
  let hasJunkToken = false;
  for (const qt of qTokens) {
    for (const nt of nTokens) {
      if (nt.length < 3) continue; // single-char tokens ("i", "s", "a") are not stems
      const at = qt.indexOf(nt);
      if (
        at >= 0 &&
        at + nt.length < qt.length &&
        junkyTail(qt.slice(at + nt.length))
      ) {
        hasJunkToken = true;
      }
    }
  }
  // No junk relationship anywhere → keep (the pre-#1211 default: the API's
  // own relevance order decides).
  if (!hasJunkToken) return true;
  // Junk found. #1268 rescue: a single junk token is evidence of nothing —
  // only a query whose EVERY token is junk-rejected can hide the row.
  // Reject ONLY when NO other query token confidently matches name or brand.
  if (qTokens.length === 1) return false;
  for (const qt of qTokens) {
    if (queryTokenMatches(qt, nTokens)) return true;
  }
  return false;
}

// ── #957 (S1 incident): dialectal query synonyms ─────────────────────────────
//
// "sveska" is the Osijek/Posavina dialect word for the notebook the catalog
// names "bilježnica". The v2 search index is pg_trgm (trigram) and the two
// words share NO trigrams (sveska → sve/ves/esk/ska vs bilježnica →
// bil/ilj/lje/jez/eiz/zni/nic/ica), so the API cannot bridge them on its
// own. Measured against GET /v2/search/ on :8123 (2026-12-09, town=osijek):
//   - "sveska" returns ZERO products whose name contains it — the top hits
//     are weak "ska"/"sve" trigram matches: 64G PODRAVKA ALPSKA JUHA (soup),
//     SVINJSKA * (pork cuts), KAPA ZIMSKA SVJ. (winter cap), SVET 24,
//     NG - SVEMIR, SVEMIRSKA RAKETA SET … and no notebook in the top 100.
//   - "bilježnica" and "biljeznica" both return the BILJEŽNICA notebook
//     products at the top (measured; identical lists).
//
// Fix posture: the catalog data is correct (notebooks ARE named bilježnica);
// the gap is query vocabulary. This module expands the known dialect term to
// the catalog's own term BEFORE the API call — no product data is invented
// and no ranking is recomputed. Exact folded-query match only: any other
// query keeps the user's original text (the API's own fuzzy handling then
// applies, unchanged).
//
// Replacement values are written FOLDED (this file's convention) and were
// verified equivalent to their diacritic forms against the live API
// (diacritic-insensitive index): "biljeznica" and "bilježnica" return the
// same result lists (measured 2026-12-09).

const QUERY_SYNONYMS: ReadonlyArray<readonly [string, string]> = [
  // dialect term (folded) → catalog term (folded), both search vocabulary
  ["sveska", "biljeznica"],
];

/**
 * Expand a query through the dialectal synonym table (#957). Returns the
 * catalog term when the trimmed+folded query EXACTLY matches a table key;
 * otherwise the ORIGINAL query is returned untouched (case and diacritics
 * preserved). Pure; no I/O. Applied at the data boundary (lib/api.ts
 * searchProducts) so every consumer — /pretraga, mission keyword searches —
 * asks the API with the catalog's own term.
 */
export function expandQuerySynonyms(query: string): string {
  const folded = fold(query.trim());
  for (const [from, to] of QUERY_SYNONYMS) {
    if (folded === from) return to;
  }
  return query;
}

/** Explicit shopper pack factors, e.g. "5x52" or "5 × 52". */
function multipackTokens(query: string): ReadonlyArray<readonly [string, string]> {
  return Array.from(query.matchAll(/(\d+)\s*[x×]\s*(\d+)/giu), (match) => [match[1], match[2]]);
}

/** True only for a query that spells out a pack multiplication factor. */
export function hasExplicitMultipack(query: string): boolean {
  return multipackTokens(query).length > 0;
}

/**
 * #1221 (S1): the normalized retrieval token for an explicit pack factor —
 * the measured Đakovo "vlažne maramice 5x52" candidate packs never surfaced
 * from the combined query's trigram ranking (g1221-djakovo-100.json: 100
 * wet-wipe rows, neither Pampers 5×52 EAN; the token-only query "5x52"
 * answered both at positions 1-2 — g1221-djakovo-5x52.json). The data
 * boundary (lib/api.ts searchProducts) fans the FIRST spelled factor out as
 * its own retrieval query and merges the pack-matching candidates before
 * truncation, so this returns "5x52" (canonical x, no spaces) for
 * "vlažne maramice 5x52" / "VL MARAMICE 5 × 52", and null without a factor.
 */
export function explicitMultipackFanOutQuery(query: string): string | null {
  const first = multipackTokens(query)[0];
  return first == null ? null : `${first[0]}x${first[1]}`;
}

/**
 * #1221: pure pack-text matcher — true when the query's spelled factor(s)
 * appear in the text (x or × spelling, spaces allowed). Used by the data
 * boundary to select fan-out candidates, and by the #1120 multipack tier
 * (identical contract — the row text and the hit text agree).
 */
export function textMatchesExplicitMultipack(query: string, text: string): boolean {
  const tokens = multipackTokens(query);
  if (tokens.length === 0) return false;
  return tokens.every(([count, size]) =>
    new RegExp(`\\b${count}\\s*[x×]\\s*${size}\\b`, "iu").test(text),
  );
}