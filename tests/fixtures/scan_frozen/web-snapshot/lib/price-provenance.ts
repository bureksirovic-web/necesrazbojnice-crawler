// ═══════════════════════════════════════════════════════════════════════════
//  lib/price-provenance.ts — the trust contract for #276 (X5 price proof card)
//
//  The trust feature claims: "this number comes from <chain>'s published list
//  for <date> — branch X, file Y, row Z." That claim is only trustworthy if
//  every part of it is REAL. This module is FAIL-CLOSED: when the data layer
//  cannot supply a reliable source row, it returns null ("provenance
//  unavailable") and the UI must say so — never a fabricated file name,
//  date or row (repo rule: render absence honestly, never a stand-in).
//
//  ── DATA-HONESTY STATE (verified 2026-12-07, lane priceproof-276) ─────────
//  Per-price provenance is NOT yet exposed anywhere:
//    * the DB `prices` table (upstream psql.sql) has no source-file /
//      source-row / publication-date columns;
//    * the v2 API (crawler service/routers/v2.py) price rows carry only
//      price_date + store_id + aggregates — no provenance fields;
//    * the ZIP archive (/mnt/e/cjena/archive) keeps NORMALISED per-chain
//      CSVs (<chain>/prices.csv), not the retailer's original published
//      file, and the normalisation step drops the original row identity.
//  So today every call below returns null. When the crawler exposes
//  per-price provenance (follow-up filed for cjena-crawler, see the PR
//  body), this same function starts returning real data with NO UI change —
//  that is the contract this module encodes.
//
//  ── RULES (each one is unit-tested) ───────────────────────────────────────
//  1. No input → null.
//  2. No reliable source row → null. A source row means BOTH a non-empty
//     `sourceFile` AND a valid `sourceRow`. Either missing → the whole
//     provenance is null (a partial claim is not a proof).
//  3. `sourceRow` must be a positive integer (CSV data rows start at 1;
//     the header is not a row) or a non-empty string key. 0, negatives,
//     non-integers, empty/whitespace strings are rejected.
//  4. Field-level fail-closed: `publishedDate` that is present but not a
//     real ISO calendar date becomes null (never passes garbage through);
//     missing branch/publishedDate stay null fields — the UI renders
//     "unavailable" per field, never a guess.
//  5. `price_date` (when the crawler observed the price) is NOT a
//     publication date. Do not substitute one for the other; the retailer's
//     list publication date must come from the provenance source itself.
//  6. Strings are trimmed; empty-after-trim is "absent".
//
//  Croatian UI wording for the unavailable state lives in STRINGS-TODO
//  (routed to the strings lane); this module stays prose-free.
// ═══════════════════════════════════════════════════════════════════════════

/**
 * What a caller (v2 row, DB row, or future provenance-aware API payload)
 * can supply about one price. ALL provenance fields are optional because
 * today's data layer exposes none of them (see header); the module's job
 * is to decide what may be claimed from whatever is present.
 */
export interface PriceProvenanceInput {
  /**
   * The exact branch the price was observed at — whatever identifier the
   * data layer can honestly give (store address, `chain:store` id, or a
   * provenance-specific branch label). null/empty = branch unknown.
   */
  branch?: string | null;
  /**
   * Date of the RETAILER'S PUBLISHED LIST this price came from
   * (ISO yyyy-mm-dd). NOT the observation/import date (`price_date`) and
   * NOT a free-form "06.12." string — invalid dates fail closed to null.
   */
  publishedDate?: string | null;
  /**
   * The retailer's ORIGINAL published file name inside the crawl archive
   * (e.g. the price list as the chain published it). Required for any
   * claim; null/empty ⇒ no provenance at all.
   */
  sourceFile?: string | null;
  /**
   * The row inside `sourceFile` this price came from: a positive integer
   * (data-row number) or a non-empty string row key. Required for any
   * claim.
   */
  sourceRow?: string | number | null;
}

/**
 * A provenance claim that passed every fail-closed rule. `sourceFile` and
 * `sourceRow` are always present (they gate the whole object); the other
 * two are null when the source did not supply them — the UI must render
 * those fields as unavailable, never as a stand-in.
 */
export interface PriceProvenance {
  branch: string | null;
  publishedDate: string | null;
  sourceFile: string;
  sourceRow: string;
}

/** Marker value for the unavailable state (English fallback; the UI uses
 *  the Croatian string from strings-hr once wired). */
export const PROVENANCE_UNAVAILABLE = "provenance unavailable";

const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;

function isLeapYear(year: number): boolean {
  return (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0;
}

const DAYS_IN_MONTH = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];

/** True for a REAL ISO calendar date (leap-year aware): "2024-02-29" yes,
 *  "2023-02-29" / "2026-13-01" / "06.12" no. */
export function isIsoCalendarDate(value: string): boolean {
  const m = ISO_DATE.exec(value);
  if (!m) return false;
  const year = Number(m[1]);
  const month = Number(m[2]);
  const day = Number(m[3]);
  if (month < 1 || month > 12) return false;
  const maxDay = month === 2 && isLeapYear(year) ? 29 : DAYS_IN_MONTH[month - 1];
  return day >= 1 && day <= maxDay;
}

/** Normalise a sourceRow to its display string, or null when invalid. */
function normalizeSourceRow(row: string | number | null | undefined): string | null {
  if (typeof row === "number") {
    // Positive integer only: row numbers start at 1 (header excluded).
    if (!Number.isInteger(row) || row < 1) return null;
    return String(row);
  }
  if (typeof row === "string") {
    const trimmed = row.trim();
    return trimmed.length > 0 ? trimmed : null;
  }
  return null;
}

/** Normalise a free-text field (branch, sourceFile): trimmed or null. */
function normalizeText(value: string | null | undefined): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

/**
 * The single entry point: given whatever provenance a price record carries,
 * return the honest claim, or null when no reliable source row exists.
 *
 * Fail-closed: null means "say it is unavailable" — the caller must never
 * render a fabricated branch, date, file or row in place of the null.
 */
export function getPriceProvenance(
  input: PriceProvenanceInput | null | undefined,
): PriceProvenance | null {
  if (!input || typeof input !== "object") return null;

  // Rule 2: no reliable source row ⇒ nothing can be claimed.
  const sourceFile = normalizeText(input.sourceFile);
  const sourceRow = normalizeSourceRow(input.sourceRow);
  if (sourceFile === null || sourceRow === null) return null;

  // Rule 4: field-level fail-closed — invalid publishedDate ⇒ null field,
  // never garbage through.
  const publishedDate =
    typeof input.publishedDate === "string" && isIsoCalendarDate(input.publishedDate.trim())
      ? input.publishedDate.trim()
      : null;

  return {
    branch: normalizeText(input.branch),
    publishedDate,
    sourceFile,
    sourceRow,
  };
}