// one-result-mapper.ts — hr#1757 [GROCERY-5]: Web stops deciding.
//
// ONE result mapper: the web renders the API's own order. The five former
// web pack modules (case-pack, title-qty, pack-facts, unit-price,
// declared-pack) are deleted; the derivation code they owned — pack facts,
// canonical unit price, title-qty conflict resolution, declared-pack
// corrections, cross-family chips — moves here VERBATIM (only the
// inter-module imports collapse; SCALE_TOLERANCE is shared; pack-facts'
// DeclaredPackInput is renamed ResolvedDeclaredPackInput to avoid the
// declared-pack collision). No word-list rules were added or changed.
// ── the mapper ──────────────────────────────────────────────────────────────

/** One rendered line: the API's own object, verbatim. */
export interface OneResultLine {
  name: string;
  price: number | null;
  store_id?: number;
  [key: string]: unknown;
}

export interface OneResultStore {
  id?: number;
  chain?: string;
  lines: OneResultLine[];
  [key: string]: unknown;
}

export interface OneResultResponse {
  stores: OneResultStore[];
  [key: string]: unknown;
}

/**
 * Render a /v2/basket-lines-shaped response in the API's OWN order: stores
 * in response order, each store's lines verbatim and in order. No staple
 * promotion, no price re-rank, no re-decision — the API already decided.
 */
export function mapBasketLinesStores(response: OneResultResponse): OneResultLine[] {
  const out: OneResultLine[] = [];
  for (const store of response.stores ?? []) {
    for (const line of store.lines ?? []) out.push(line);
  }
  return out;
}

const SCALE_TOLERANCE = 0.02;

// Case-pack derivation (merged here in hr#1757 from the deleted
// lib/case-pack.ts) — #942 (S1, data): retailer PRICED SALES PACK derivation.
//
// Root cause (measured on the live API :8123, 2026-12-09, read-only probes):
// Metro sells sunflower oil in CASE sizes. The chain rows carry the
// retailer's own pack — `quantity: "10 L"` (code 184724, EAN 3850171710119,
// €15.75) and `quantity: "15 L"` (code 12801, EAN 3858882210034, €25.04) —
// but the backend's #482 canonicalisation trusted the product NAME ("1L …")
// and failed closed: it published unit="L", base_quantity=1.0 and
// unit_price_min == min_price (15.75 / 25.04). The frontend then rendered
// the case price as the per-litre price ("15,75 €/l" — 9.94× the Zagreb
// cohort median) and the pack as "1 l".
//
// The backend fix (canonicalise_pack trusting the retailer quantity for
// Metro cases) lives in the cjena-crawler fork (fork/service/routers/v2.py,
// a nested clone — .gitignore'd here, not editable in this repo). Until it
// lands, this module derives the normalized quantity and per-unit price
// from the retailer's priced sales pack at the display layer — the same
// pattern #465 and #598 established for backend gaps (see lib/format.ts).
//
// Derivation rules — arithmetic-first, fail-closed, never fabricate:
//  - The published unit_price_min EQUAL to the shelf price (within 2%) is
//    the crawler's "unit_price = price" signature (#45): the backend could
//    not establish a pack, so the per-unit number is really the case price.
//    When the backend DID normalize (unit_price_min < price), the published
//    value stands untouched.
//  - The row's retailer `quantity` string must parse to a positive size in
//    the SAME unit family as the display unit (l/ml volume, kg/g mass,
//    kom pieces). A bare number inherits the display unit; an explicit
//    token must match the family. Cross-family or unparseable → no
//    derivation (the published value stands).
//  - The derived pack size must exceed 1 base unit (a genuine single unit
//    needs no correction; 0.92 L rows stay as published).
//  - The derived per-unit price is price ÷ pack size, rounded to 4 decimals
//    (the fixture path's round4 convention). €15.75 / 10 L → 1.575 →
//    formatUnitPrice renders "1,58 €/l" at cent precision; €25.04 / 15 L →
//    1.6693 → "1,67 €/l" (the issue's expected values).
//  - NULL/missing/unparseable quantity, NULL prices, unknown units →
//    deriveCasePack returns null and the published value stands (no crash,
//    no wrong per-unit price). EXCEPTION (#1213): a PIECE pack (display unit
//    "kom") with no usable quantity falls back to the product-level pack
//    count (base_quantity, positive integer > 1) — the Olival 2-piece gift
//    set's €18.49 rendered "18,49 €/kom" next to the card's own "2 kom".
//
// No Croatian prose: only unit tokens and arithmetic (owner rule #942).

/** Relative tolerance shared with the #598 scale arithmetic (lib/format.ts). */

/** 4-decimal rounding — the fixture path's convention (lib/api.ts round4). */
function round4(n: number): number {
  return Math.round(n * 10000) / 10000;
}

export type UnitFamily = "volume" | "mass" | "pieces";

/**
 * The mass/volume/piece family of a unit code. NULL for unknown codes —
 * an unknown family never derives (fail-closed).
 */
export function unitFamily(unit: string | null | undefined): UnitFamily | null {
  switch (unit) {
    case "l":
    case "ml":
      return "volume";
    case "kg":
    case "g":
      return "mass";
    case "kom":
      return "pieces";
    default:
      return null;
  }
}

/** Map a retailer unit token to a UnitCode; unknown token → null. */
function normalizePackUnit(token: string): string | null {
  switch (token) {
    case "l":
      return "l";
    case "ml":
      return "ml";
    case "kg":
      return "kg";
    case "g":
      return "g";
    case "kom":
    case "ko": // crawler shorthand (lib/api.ts parseUnit)
      return "kom";
    default:
      return null;
  }
}

/**
 * Parse a retailer quantity string — the shapes observed on the live API:
 * "10 L", "15 L", "1 L", "1000 ML", "1 KOM", "1,0000", "1.00 l", "0,920",
 * "10,000", "1", plus explicit piece packs "20/1" and "2×50/1". A
 * slash-one pack token is a retailer count notation: its full count is the
 * product of its factors, not a division expression. The number accepts "." or "," as the DECIMAL separator
 * (the repo's existing convention: lib/api.ts quantityLabelText folds "."
 * → ","; the crawler publishes dot-decimals — "1.00 l", "0,920"). A bare
 * number yields unit null (the caller inherits the row's unit). Anything
 * else (empty, junk, two numbers, zero/negative size, unknown token) →
 * null — the caller fails closed.
 */
export function parseRetailerQuantity(
  quantity: string | null | undefined,
): { size: number; unit: string | null } | null {
  if (typeof quantity !== "string") return null;
  const piecePack = parseExplicitPiecePack(quantity);
  if (piecePack != null) return { size: piecePack, unit: "kom" };
  const m = /^\s*(\d+(?:[.,]\d+)?)\s*([A-Za-z]*)\s*$/.exec(quantity);
  if (m == null) return null;
  const size = Number(m[1].replace(",", "."));
  if (!Number.isFinite(size) || size <= 0) return null;
  const token = m[2];
  if (token === "") return { size, unit: null };
  const unit = normalizePackUnit(token.toLowerCase());
  if (unit == null) return null; // unknown token — fail closed
  return { size, unit };
}

/**
 * Retailer piece-pack notation: "20/1" means 20 pieces; "2×50/1" means
 * 100 pieces. Only whole positive factors and a literal denominator of one
 * count — no approximate or arithmetic-looking source string is trusted.
 */
function parseExplicitPiecePack(quantity: string): number | null {
  const match = /^\s*(?:(\d+)\s*[x×]\s*)?(\d+)\s*\/\s*1\s*$/.exec(quantity);
  if (match == null) return null;
  const multiplier = match[1] == null ? 1 : Number(match[1]);
  const count = Number(match[2]);
  const size = multiplier * count;
  return Number.isSafeInteger(size) && size > 0 ? size : null;
}

/**
 * A dry toilet-paper title with an explicit roll count. Retailer rows can
 * incorrectly describe these packs in litres (for example "150 L"), so the
 * stated `6R`/`10R` count is the only comparison basis accepted here.
 */
export function dryPaperRollCount(name: string | null | undefined): number | null {
  if (typeof name !== "string") return null;
  const folded = name.toLowerCase();
  if (!folded.includes("toalet") || !folded.includes("papir")) return null;
  const match = /\b([1-9]\d?)\s*r\b/i.exec(name);
  if (match == null) return null;
  return Number(match[1]);
}

export type DeclaredPackPattern = "per-piece-net" | "multipack-volume";

export interface DeclaredPackFacts {
  /**
   * The corrected base_quantity for the pack label, on `labelUnit`'s scale
   * (the product unit's scale — grams-scale products keep a grams-scale
   * label, #598).
   */
  baseQuantity: number;
  /** The unit the pack label renders under — the product unit unchanged. */
  labelUnit: string;
  /** The corrected EUR-per-BASE-unit figure (4 decimals). */
  unitPrice: number;
  /** The unit to label unitPrice under — the family's base unit ("kg"). */
  unitPriceUnit: string;
  /** The declared pack total in base units (count × net) — for audit. */
  declaredTotal: number;
  /** Which shape fired. */
  pattern: DeclaredPackPattern;
}

export interface ResolvedDeclaredPackInput {
  /** The product name (catalog name — what the shopper reads). */
  name: string | null | undefined;
  /** The product's unit code (parseUnit output: "kg" | "g" | "l" | "kom" | null). */
  productUnit: string | null | undefined;
  /** The product-level base_quantity, as it travels (kg/g scale for mass). */
  baseQuantity: number | null | undefined;
  /** The shelf price (EUR, per package). */
  price: number | null | undefined;
  /** The row's published unit_price_min (EUR per base unit — always €/kg). */
  publishedUnitPrice: number | null | undefined;
}

/**
 * Case-count multipliers in a name: "1000/1" (retailer slash-one notation,
 * the case-pack derivation's explicit-piece-pack convention) and "6X"/"6x"/"6 ×" (the
 * multipack notation of "6X1L BOCA DUKAT"). A slash is NOT a decimal point
 * (the declared-pack convention: "12/1" is a batch code, not "1,2 l").
 */
const COUNT_RE = /(?:^|[^\d.,])(\d+)\s*(?:\/\s*1(?![\d])|[x×])/gi;

/**
 * Collect the name's case-count multipliers. Returns the single count when
 * the name carries exactly one distinct value; null when there is none or
 * when two DIFFERENT counts appear (ambiguous — never guess, the same
 * discipline as scanPackLabel's ambiguity guard).
 */
function collectCounts(name: string): number | null {
  const values = new Set<number>();
  const re = new RegExp(COUNT_RE.source, "gi");
  let m: RegExpExecArray | null;
  while ((m = re.exec(name)) != null) {
    const n = Number(m[1]);
    if (!Number.isInteger(n) || n <= 0) continue; // fail closed on junk
    values.add(n);
  }
  if (values.size === 0 || values.size > 1) return null;
  return values.values().next().value as number;
}

/**
 * Resolve the name-declared pack facts for a card. Returns null — "the
 * existing pipeline stands" — whenever any input is missing, any signal is
 * ambiguous, or the published arithmetic does not corroborate the declared
 * pack. Pure: no network, no storage.
 */
export function resolveDeclaredPack(
  input: ResolvedDeclaredPackInput,
): DeclaredPackFacts | null {
  const { name, productUnit, baseQuantity, price, publishedUnitPrice } = input;
  if (typeof name !== "string" || name === "") return null;
  if (
    price == null ||
    !Number.isFinite(price) ||
    price <= 0 ||
    publishedUnitPrice == null ||
    !Number.isFinite(publishedUnitPrice) ||
    publishedUnitPrice <= 0
  ) {
    return null;
  }
  if (
    baseQuantity == null ||
    !Number.isFinite(baseQuantity) ||
    baseQuantity <= 0
  ) {
    return null;
  }

  // The name must declare ONE net quantity (scanPackLabel folds g→kg/ml→l
  // and refuses two DIFFERENT declarations as ambiguous).
  const scan = scanPackLabel(name);
  if (scan.status !== "declared") return null;

  // …and exactly one case count of at least 2 (a single unit is not a case).
  const count = collectCounts(name);
  if (count == null || count < 2) return null;

  // Pattern A ("per-piece-net") applies to MASS products: the declaration is
  // a net weight and the unit price family is kg (the backend publishes
  // €/kg even on gram-scale rows — #465). kom rows are never touched (#1222
  // rule 3); volume products take pattern B below.
  if (productUnit === "kg" || productUnit === "g") {
    return perPieceNetFacts(scan.label.size, productUnit, count, {
      baseQuantity,
      price,
      publishedUnitPrice,
    });
  }
  // Pattern B ("multipack-volume") applies to VOLUME products: the name
  // declares a per-piece volume ("1 l") AND a multipack count ("6X").
  if (productUnit === "l" || productUnit === "ml") {
    if (scan.label.unit !== "l") return null;
    return multipackVolumeFacts(scan.label.size, productUnit, count, {
      baseQuantity,
      price,
      publishedUnitPrice,
    });
  }
  return null;
}

/**
 * Pattern A (#1227): the name declares a net weight per piece AND a case
 * count. Fires only when base_quantity AND the published ratio
 * price ÷ unit_price BOTH match the per-piece net weight (the backend
 * divided the pack by the piece); the corrected denominator is count × net.
 * `netBase` is the per-piece weight in kg (scanPackLabel's base scale).
 */
function perPieceNetFacts(
  netBase: number,
  productUnit: string,
  count: number,
  ctx: { baseQuantity: number; price: number; publishedUnitPrice: number },
): DeclaredPackFacts | null {
  const { baseQuantity, price, publishedUnitPrice } = ctx;
  // Corroboration 1: base_quantity is on the PER-PIECE scale (the backend
  // divided the pack by the piece). A card whose base_quantity already
  // matches the case total fails this guard — it is already correct.
  const perPiece = productUnit === "g" ? netBase * 1000 : netBase;
  if (Math.abs(baseQuantity - perPiece) > SCALE_TOLERANCE * perPiece) {
    return null;
  }
  // Corroboration 2: the published unit price divided by the per-piece net
  // weight (ratio = price ÷ unit_price is the pack size in the pricing base
  // unit — the same arithmetic as the unit-price verifier's rule 1).
  const ratio = price / publishedUnitPrice;
  if (Math.abs(ratio - netBase) > SCALE_TOLERANCE * netBase) return null;

  // The declared case total: count × net weight, in the product's label scale.
  const total = count * netBase;
  const unitPrice = round4(price / total);
  if (!Number.isFinite(unitPrice) || unitPrice <= 0) return null;
  return {
    baseQuantity: round4(productUnit === "g" ? total * 1000 : total),
    labelUnit: productUnit,
    unitPrice,
    unitPriceUnit: "kg",
    declaredTotal: total,
    pattern: "per-piece-net",
  };
}

/**
 * Pattern B (#1236): the name declares a per-piece volume ("1 l") AND a
 * multipack count ("6X"). The explicit pack volume is the canonical
 * denominator: count × per-piece volume. Fires when the published figures
 * corroborate EITHER artifact shape — the backend divided by the case total
 * (measured: base_quantity 5.988235… and ratio 5.09/0.85 = 5.988235…, both
 * ≈ 6 l) or by the single piece (base_quantity ≈ 1 and ratio ≈ 1) — and the
 * unit price is recomputed against the declared total (snapping the
 * base_quantity alone would still pass #598's 2% consistency and keep the
 * mislabelled figure). `netBase` is the per-piece volume in l.
 */
function multipackVolumeFacts(
  netBase: number,
  productUnit: string,
  count: number,
  ctx: { baseQuantity: number; price: number; publishedUnitPrice: number },
): DeclaredPackFacts | null {
  const { baseQuantity, price, publishedUnitPrice } = ctx;
  const total = count * netBase; // l, base scale
  const perPiece = productUnit === "ml" ? netBase * 1000 : netBase;
  const ratio = price / publishedUnitPrice;
  const matches = (a: number, b: number) =>
    Math.abs(a - b) <= SCALE_TOLERANCE * b;
  const caseTotalShape = matches(baseQuantity, total) && matches(ratio, total);
  const perPieceShape = matches(baseQuantity, perPiece) && matches(ratio, netBase);
  if (!caseTotalShape && !perPieceShape) return null;

  const unitPrice = round4(price / total);
  if (!Number.isFinite(unitPrice) || unitPrice <= 0) return null;
  return {
    baseQuantity: round4(productUnit === "ml" ? total * 1000 : total),
    labelUnit: productUnit,
    unitPrice,
    unitPriceUnit: "l",
    declaredTotal: total,
    pattern: "multipack-volume",
  };
}
// ── unit-price (was lib/unit-price.ts) ───────────────────────────────────
// ═══════════════════════════════════════════════════════════════════════════
//  Unit-price rules (merged here in hr#1757 from the deleted
//  lib/unit-price.ts) — issue #1222 (S1): the display-layer verifier for
//  per-base-unit prices (€/kg, €/l) before a card labels them.
//
//  Root cause (#1222, Osijek Cortado capsules, EAN 7613287379306,
//  "16/1 3PACK"): the source ships a PER-CAPSULE figure (€12.87 / 16 =
//  €0.804) as the row's unit_price_min, and the card labels it "€/kg"
//  because the row's unit says kg. The verified facts on the same row are
//  €12.87 shelf price and a 0.3024 kg net weight → the honest €/kg figure
//  is 12.87 / 0.3024 = €42.56/kg. A per-pack / per-piece figure under a
//  kg dimension is a mislabel, never a comparison number (#1222: "€0.804
//  looks like a per-capsule or per-pack figure mislabelled as per-kg").
//
//  ── CONTRACT (each rule unit-tested in components/ProductCard-unitprice-1222.test.tsx) ──
//  1. The published unit price must be CONSISTENT with the row's own
//     arithmetic ON THE SCALE THIS ROW'S UNIT SANCTIONS before it may keep
//     its dimension: ratio = price ÷ unitPrice is the pack size in the
//     pricing base unit; the row's base_quantity must match that ratio on
//     the scale the unit's convention allows — g/ml rows are grams/ml-scale
//     (bq ≈ ratio × 1000 only); kg/l rows are base-scale below 100 (bq ≈
//     ratio only) and sub-scale at/above (bq ≈ ratio × 1000 only) — within
//     2% relative (#598 tolerance, #1248 scale validation). Consistent →
//     the published value stands, untouched.
//  2. Inconsistent → RECOMPUTE from the verified net weight: the pack
//     size comes from base_quantity (sub-scale when bq ≥ 100 under a
//     base unit — the documented #598 last-resort threshold — and base
//     scale otherwise; grams/ml-scale quantities under g/ml row units
//     divide by 1000). Derived value = price ÷ sizeInBase, 4 decimals
//     (the fixture path's round4 convention).
//  3. kom rows are NEVER touched here: per-piece labelling for kom rows
//     is formatUnitPrice's #598/#1116 logic (it has the piece-count
//     checks this module must not duplicate or bypass).
//  4. Fail-closed on missing inputs: no price, no base_quantity, no
//     resolvable family → the published value passes through unchanged
//     (the caller still labels it with whatever dimension it has — this
//     module never INVENTS a dimension, and never drops a real number
//     just because a cross-check is unavailable).
//  5. null/invalid unit price (missing, ≤ 0, non-finite) → null: the
//     caller renders no unit-price line.
//  6. #1253 exception to rule 5: a mass-base row (unit "kg") with NO
//     published unit price AND no quantity signal (base_quantity missing/
//     invalid) AND a name carrying NO pack-size token is loose produce
//     priced per kilogram — the retailer's price list publishes the shelf
//     price as the per-unit price (Plodine beef/grappolo tomatoes: unit KG,
//     quantity NULL, CIJENA_ZA_JEDINICU_MJERE == price). The shelf price
//     itself IS the €/kg figure → label it under kg.
//     Luna FIX on PR #1274 (head eec16b78): the name check is load-bearing —
//     without it, a PACKAGED kg row whose quantity data happened to go
//     missing would be mislabelled at its full shelf price as €/kg. The
//     most reliable loose/packaged signal in the row data is the NAME: the
//     crawled price lists require the net quantity in the name of packaged
//     goods ("MASLINE ZELENE 565g/340g", "KAVA 250g", "1kg"), while loose
//     produce sold by weight carries none ("RAJCICA BEEF", "RAJCICA
//     GRAPOLO"). A name containing a digit therefore refuses the fallback,
//     and a missing/empty name fails closed. Limitation, documented: a
//     packaged row whose name carries no size token AND whose quantity is
//     missing would still be mislabelled — no reliable signal remains for
//     that shape in the row data.
//     Sub-base "g" rows and unknown units (Eurospin "PZ") are NOT covered:
//     their size/dimension is unknowable, so rule 5 stands (honest bare
//     price, never a fabricated €/kg). A row WITH a quantity signal keeps
//     rules 1–2 / #1264's canonical-pack derivation — this rule never fires
//     over a known pack size.
//
//  Pure module: no network, no storage, no Croatian prose (only unit
//  tokens and arithmetic — owner rule #942).
// ═══════════════════════════════════════════════════════════════════════════



/** Relative tolerance for the base/sub-scale arithmetic match (#598). */


/** 4-decimal rounding — the fixture path's convention (lib/api.ts round4). */
export interface UnitPriceResolveInput {
  /** The row's published unit_price_min (EUR per base unit), as-is. */
  unitPrice: number | null | undefined;
  /** The unit the per-unit number would be labelled under (row unit, else product unit). */
  unit: string | null | undefined;
  /** The row's shelf price (EUR, per package) — the cross-check numerator. */
  price?: number | null;
  /** The verified net weight/volume (base_quantity) — the cross-check denominator. */
  baseQuantity?: number | null;
  /**
   * The product name (catalog or retailer row). Rule 6 (#1253, Luna FIX)
   * uses it as the loose/packaged signal: a name carrying a digit is a
   * packaged item (the price lists require the net quantity in packaged
   * names) and refuses the per-kg fallback; a missing/empty name fails
   * closed. Optional — when absent, rule 6 fails closed.
   */
  name?: string | null;
}

export interface ResolvedUnitPrice {
  /** The value to display: the published figure, or the recomputed one. */
  value: number;
  /** The unit to label it under (unchanged from the input, or null). */
  unit: string | null;
  /** true when `value` was recomputed from the verified net weight (#1222). */
  derived: boolean;
}

/** The pack size in the pricing base unit (kg / l) implied by base_quantity,
 *  or null when the scale cannot be resolved. */
function sizeInBaseFromQuantity(
  baseQuantity: number,
  unit: string,
): number | null {
  const family = unitFamily(unit);
  if (family !== "mass" && family !== "volume") return null;
  if (unit === "g" || unit === "ml") {
    // Grams/ml-scale quantity: the pricing base is kg/l (#465/#598 —
    // these rows' unit_price_min is always €/kg / €/l).
    return baseQuantity / 1000;
  }
  // Base unit (kg/l): #598's documented last-resort threshold — a
  // base_quantity ≥ 100 under a kg/l unit is sub-scale (grams/ml).
  return baseQuantity >= 100 ? baseQuantity / 1000 : baseQuantity;
}

/** True when the published unit price is consistent with price × base_quantity
 *  ON THE SCALE THIS ROW'S UNIT SANCTIONS (#1248 luna finding on a795e778).
 *
 *  The ratio price ÷ unitPrice is the pack size in the pricing base unit
 *  (kg / l). base_quantity travels on one of two scales (#598): the base
 *  scale (bq ≈ ratio) or the sub scale, grams/ml (bq ≈ ratio × 1000), within
 *  2% relative. WHICH scale is valid is decided by the row's unit — the same
 *  convention sizeInBaseFromQuantity applies when recomputing:
 *   - g/ml rows: the quantity is grams/ml-scale → ONLY the sub-scale match
 *     (bq ≈ ratio × 1000) may accept the published value.
 *   - kg/l rows: bq < 100 is base-scale → ONLY bq ≈ ratio may accept it;
 *     bq ≥ 100 is sub-scale (the documented #598 last-resort threshold) →
 *     ONLY bq ≈ ratio × 1000 may accept it.
 *  A figure whose only arithmetic match is the branch the unit's scale does
 *  not sanction is a per-piece / per-pack mislabel under a kg/l dimension
 *  (#1222 bug class) and must be recomputed, never accepted. The old code
 *  tried both branches for every row, so e.g. a kg row with a grams-scale
 *  base_quantity of 600 could accept a per-piece figure through the
 *  base-scale branch (ratio ≈ 600 ≈ bq) and keep a false €/kg label. */
function isConsistent(
  price: number,
  unitPrice: number,
  baseQuantity: number,
  unit: string,
): boolean {
  const ratio = price / unitPrice; // pack size in pricing base units
  // Scale sanctioned by this row's unit (resolveUnitPrice has already
  // filtered to the mass/volume families, so unit ∈ {kg, g, l, ml} here).
  const subScale = unit === "g" || unit === "ml" ? true : baseQuantity >= 100;
  if (subScale) {
    // Sub-scale quantity: the match must be against ratio × 1000.
    return (
      Math.abs(baseQuantity - ratio * 1000) <= SCALE_TOLERANCE * ratio * 1000
    );
  }
  // Base-scale quantity: the match must be against the base-scale ratio.
  return Math.abs(baseQuantity - ratio) <= SCALE_TOLERANCE * ratio;
}

/**
 * Verify the row's published per-base-unit price against the row's own
 * arithmetic (#1222) and return the value the card may label.
 *
 * Returns null ONLY when the unit price itself is missing/invalid AND no
 * #1253 per-kg fallback applies (rule 6: kg row + no quantity signal + a
 * name carrying no pack-size token → the shelf price stands as the €/kg
 * figure). Every other failure mode passes the published value through with
 * `derived: false` — this module never fabricates a dimension and never
 * drops a real number for want of a cross-check.
 */
export function resolveUnitPrice(
  input: UnitPriceResolveInput,
): ResolvedUnitPrice | null {
  const { unitPrice, unit } = input;
  if (
    unitPrice == null ||
    !Number.isFinite(unitPrice) ||
    unitPrice <= 0
  ) {
    // Rule 6 (#1253, Luna FIX): kg row + no unit price + no quantity signal
    // + a name carrying NO pack-size token → the shelf price IS the per-kg
    // price (loose produce). The name check is load-bearing: a packaged row
    // whose quantity data went missing must NOT be mislabelled at its full
    // shelf price as €/kg, and the price lists require the net quantity in
    // packaged names — so any digit in the name refuses the fallback. A
    // missing/empty name fails closed. Fail closed on every other shape
    // too: g rows (size unknowable), unknown units, kom rows, and any row
    // carrying a quantity signal (rules 1–2 / #1264).
    const { price, baseQuantity, name } = input;
    const nameHasPackToken =
      typeof name === "string" && name.length > 0 && /\d/.test(name);
    if (
      unit === "kg" &&
      name != null &&
      name !== "" &&
      !nameHasPackToken &&
      price != null &&
      Number.isFinite(price) &&
      price > 0 &&
      (baseQuantity == null ||
        !Number.isFinite(baseQuantity) ||
        baseQuantity <= 0)
    ) {
      return { value: price, unit: "kg", derived: false };
    }
    return null; // rule 5: nothing to label
  }

  const published: ResolvedUnitPrice = {
    value: unitPrice,
    unit: unit ?? null,
    derived: false,
  };

  // Rule 3: kom rows belong to formatUnitPrice's #598/#1116 piece logic.
  // Rule 4: unknown unit family — nothing to verify against, no dimension
  // claim to correct; the published value stands.
  const family = unitFamily(unit);
  if (unit == null || unit === "" || family == null || family === "pieces") {
    return published;
  }

  // Rule 4: the cross-check needs BOTH the shelf price and a verified net
  // weight/volume. Missing either → the published value stands unchanged.
  const { price, baseQuantity } = input;
  if (
    price == null ||
    !Number.isFinite(price) ||
    price <= 0 ||
    baseQuantity == null ||
    !Number.isFinite(baseQuantity) ||
    baseQuantity <= 0
  ) {
    return published;
  }

  // Rule 1: consistent arithmetic → the published figure stands.
  if (isConsistent(price, unitPrice, baseQuantity, unit)) {
    return published;
  }

  // Rule 2: inconsistent → recompute from the verified net weight.
  const size = sizeInBaseFromQuantity(baseQuantity, unit);
  if (size == null || size <= 0) return published; // scale unresolvable — stand down
  const derived = round4(price / size);
  if (!Number.isFinite(derived) || derived <= 0) return published;
  return { value: derived, unit: unit ?? null, derived: true };
}
// ── declared-pack (was lib/declared-pack.ts) ─────────────────────────────
// Declared-pack rules (merged here in hr#1757 from the deleted
// lib/declared-pack.ts) — #1209 (S2, data): the DECLARED-pack litre price.
//
// Root cause (measured on the live API :8123, 2026-12-10, read-only probes):
// Kaufland sells Rosa/KBio/Dukat milk in 1 L packs — the product NAME says
// "1 L" and base_quantity is 1.0 — but the chain rows carry the pack's real
// net content as the quantity: "1.031" (Rosa 3850354016397, €0.75), "1.027"
// (KBio 4063367405921, €1.49), "1.043" (Dukat Protein 3850354019565,
// €2.09), each with unit_price_min == min_price. The #942 case-pack
// derivation (now in this file) then read "1.031" as a genuine multi-unit
// case (its packSize > 1 + 2% guard): unitPrice 0.75 ÷ 1.031 = 0.7274 €/l
// and casePackSize 1.031 — so the card rendered "0,727 €/l" and a "1,031 l"
// pack label for a pack whose name and base_quantity both declare 1 L.
//
// The fix, per issue #1209 ("the offer's litre price uses the volume
// declared for the pack, with conflicting inputs flagged"): when the
// product NAME (or base_quantity) declares the pack size and the row's
// quantity merely DISAGREES within fill/rounding noise (≤ 10% beyond the
// declaration), the declaration wins — unitPrice = price ÷ declared size —
// and the disagreement is FLAGGED (conflict {declaredSize, rowSize}) for
// audit. The source quantity itself is preserved: the raw row string stays
// on Product.retailerQuantity and the converted number in conflict.rowSize.
//
// Rules — arithmetic-first, fail-closed, never fabricate (same discipline as
// the #942 case-pack derivation):
//  - The published unit_price_min EQUAL to the shelf price (within 2%) is
//    the crawler's "unit_price = price" signature (#45): the backend could
//    not establish a pack. When the backend DID normalize (unit_price_min ≠
//    shelf price), the implied denominator (price ÷ unit_price_min) is the
//    pack size the backend divided by — #1240: when that denominator
//    disagrees with the declared pack within the fill-noise band (Lidl
//    Milkland EAN 3877000214013: "1,03", unit_price_min 0.3786 = 0.39/1.03,
//    beside a declared 1 L and Kaufland's 1 L rows on the SAME EAN), the
//    declared volume wins and the disagreement is FLAGGED — the same EAN must
//    never silently carry two volumes / unit prices. Outside the band the
//    normalized value stands untouched (a genuinely different pack — #942's
//    territory; never correct twice). Luna #1295 finding 1: the
//    corroboration of the row quantity against the implied denominator
//    shares the SAME ±10% band tolerance — never a stricter check that
//    pre-rejects evidence the band is meant to reconcile (row 1.08 vs
//    implied 1.03 under a declared 1 L reconciles).
//  - The declaration comes from the product name first ("1 L", "500 ml",
//    "5 L" — sub-unit tokens convert to the base scale at parse time), then
//    from base_quantity. Two DIFFERENT declared sizes in one name →
//    ambiguous → no derivation, and the base_quantity fallback must NOT
//    rescue it (Luna #1265 finding 1 — fail closed on the ambiguous
//    result). Pieces (kom) never scale-declare.
//  - The row quantity must parse (parseRetailerQuantity) to a positive size
//    in the SAME unit family as the display unit. A bare number inherits
//    the display unit; an explicit token must match the family. Cross-family
//    or unparseable → no derivation (the published value stands).
//  - Agreement within the shared 2% tolerance (#598/#942 SCALE_TOLERANCE) →
//    nothing to flag, no derivation. A row beyond 10% of the declaration is
//    a GENUINELY larger pack — that is #942's case-pack territory and must
//    never be flagged or overridden here (Metro "10 L"/"15 L" rows under a
//    "1L" name stay exactly as #942 derives them).
//  - Between the tolerance band and the cap, the row quantity is fill noise
//    around the declared pack: the declared price fires and the conflict is
//    flagged. The band is SYMMETRIC (Luna #1265 finding 2): a row BELOW the
//    declaration by more than the cap (e.g. a 0.5 L row under a declared 1 L)
//    is a genuinely smaller pack — fail closed, never price it as the
//    declared size.
//  - #1019 exact-unit guard: the patch only fires when the row unit is NULL
//    or EQUAL to the product unit. A same-family but differently-scaled row
//    (ml row under an l product) would mislabel the declaration by 1000× →
//    fail closed (NULL).
//  - NULL/missing/unparseable inputs, unknown units → NULL, the published
//    value stands (no crash, no wrong per-unit price).
//
// No Croatian prose: only unit tokens and arithmetic (owner rule #942).



/** Relative tolerance shared with the #598/#942 scale arithmetic. */


/** 4-decimal rounding — the fixture path's convention (lib/api.ts round4). */
export interface DeclaredPackLabel {
  /** Pack size in the BASE unit of the declared family (l / kg). */
  size: number;
  /** Base unit code — "l" for volume, "kg" for mass (sub-units converted). */
  unit: string;
}

// ── name-declaration parsing ─────────────────────────────────────────────────

/**
 * Result of scanning a name for a pack declaration. Luna #1265 finding 1:
 * "no declaration" and "CONFLICTING declarations" must stay distinguishable —
 * a conflicting name is AMBIGUOUS, and the caller must fail closed instead of
 * falling back to another declaration source (base_quantity).
 */
export type PackLabelScan =
  | { status: "absent" } // no pack token at all
  | { status: "ambiguous" } // two DIFFERENT declarations — never guess
  | { status: "declared"; label: DeclaredPackLabel };

/** Three-valued scan of a name for a pack declaration (see PackLabelScan). */
export function scanPackLabel(
  name: string | null | undefined,
): PackLabelScan {
  if (typeof name !== "string" || name === "") return { status: "absent" };
  // Alternation order matters: "ml" before "l", "kg" before "g". The
  // lookahead keeps the unit token from bleeding into a longer word ("L" in
  // "L_OC" is fine — "_" is not a letter; "LITRA" is not "l").
  const re = /(\d+(?:[.,]\d+)?)\s*(ml|kg|g|l)(?![A-Za-z])/gi;
  let first: DeclaredPackLabel | null = null;
  let m: RegExpExecArray | null;
  while ((m = re.exec(name)) != null) {
    const size = Number(m[1].replace(",", "."));
    if (!Number.isFinite(size) || size <= 0) continue; // fail closed on "0 L"
    let label: DeclaredPackLabel;
    switch (m[2].toLowerCase()) {
      case "ml":
        label = { size: size / 1000, unit: "l" };
        break;
      case "g":
        label = { size: size / 1000, unit: "kg" };
        break;
      case "l":
        label = { size, unit: "l" };
        break;
      default: // "kg"
        label = { size, unit: "kg" };
        break;
    }
    if (first == null) {
      first = label;
    } else if (first.size !== label.size || first.unit !== label.unit) {
      // Two different declarations — ambiguous, never guess.
      return { status: "ambiguous" };
    }
  }
  return first == null ? { status: "absent" } : { status: "declared", label: first };
}

// ── #1223 cross-family pack-chip guard ───────────────────────────────────────
//
// Root cause (measured on the live API :8123, 2026-12-10, read-only probes,
// Osijek town-scoped, EAN 3850291056166): the product is a wholesale CASE
// title ("FRANCK 3U1 VRE.16,5 g 24/1 FRANCK (2)", unit "kom",
// base_quantity 408 — the case count), while the priced offer is an
// individual SACHET row (unit "kg", base_quantity 0.0165, €0.39,
// unit_price_min 23.6364 = 0.39 ÷ 0.0165). The card rendered the
// product-level case count ("408 kom") as the quantity chip while the shelf
// price and the €/kg figure both described the 16.5 g sachet — the chip
// and the priced offer were different packs.
//
// The guard: when the cheapest offer's unit FAMILY contradicts the product
// unit's family, the product-level pack facts describe a different pack than
// the offer being priced, so the case count never stands as the chip. The
// product NAME is the only remaining declaration source (the same trust
// level as #1209): when it declares the offer's pack size AND the offer's
// own arithmetic corroborates the declaration (price ÷ the verified unit
// price == the declared size, within the shared 2% tolerance), the declared
// label is the honest chip ("16,5 g"); otherwise the chip is SUPPRESSED —
// never the case count, never a fabricated quantity.
//
// Same-family pairings (kom product / kom offer, kg product / kg offer) are
// untouched — this guard fires on a family contradiction OR on missing
// unit-family data (Luna #1305: a missing family is UNSAFE for pairing, never
// a blind "stand").

/** Three-valued verdict of the cross-family pack-chip guard (#1223/#1305). */
export type CrossFamilyPackVerdict =
  /** A PROVEN same-family pairing (both families known and equal) — the
   *  product chip stands. */
  | { status: "stand" }
  /** The name declares the offer's pack and the offer's arithmetic proves
   *  it — the declared label is the honest chip. */
  | { status: "declared"; label: DeclaredPackLabel }
  /** A family contradiction OR missing unit-family data that the name cannot
   *  corroborate — suppress the chip. */
  | { status: "suppress" };

export interface CrossFamilyPackInput {
  /** The product name — the declaration source (same trust level as #1209). */
  productName: string | null | undefined;
  /** The product-level unit (the case-count dimension). */
  productUnit: string | null | undefined;
  /** The cheapest offer's unit (the priced dimension). */
  offerUnit: string | null | undefined;
  /** The offer's shelf price (EUR, per package). */
  price: number | null | undefined;
  /** The VERIFIED display unit price (post-resolveUnitPrice), EUR per base
   *  unit — the corroboration numerator/denominator. */
  unitPrice: number | null | undefined;
}

/**
 * #1223/#1305: decide what the quantity chip may show when the priced offer's
 * unit family contradicts OR cannot be paired with the product's. Pure: no
 * network, no storage.
 *
 * Fail-closed on every uncorroborated shape: a missing/ambiguous name
 * declaration, a cross-family declaration, an offer whose own arithmetic
 * (price ÷ unit price) does not match the declared size, OR missing
 * unit-family data on either side (Luna #1305: a missing family is UNSAFE for
 * pairing — it never fails open to a blind "stand") all suppress the chip.
 * Only a PROVEN same-family pairing stands, or a DECLARED label the offer's
 * own arithmetic proves.
 */
export function crossFamilyPackChip(
  input: CrossFamilyPackInput,
): CrossFamilyPackVerdict {
  const { productName, productUnit, offerUnit, price, unitPrice } = input;
  const productFamily = unitFamily(productUnit);
  const offerFamily = unitFamily(offerUnit);
  // A PROVEN same-family pairing (both families known and equal) is the only
  // shape the product-level chip may stand in for the offer.
  if (
    productFamily != null &&
    offerFamily != null &&
    productFamily === offerFamily
  ) {
    return { status: "stand" };
  }
  // Everything else — a family contradiction OR missing unit-family data on
  // either side — is UNSAFE for pairing (Luna #1305): the product-level pack
  // facts describe a different pack than the priced offer, or the pairing
  // cannot be proven at all. The name is the only declaration source.
  const scan = scanPackLabel(productName);
  if (scan.status !== "declared") return { status: "suppress" };
  const label = scan.label;
  // A declaration in the OTHER family (e.g. litres under a mass offer), or an
  // offer whose family is unknown, does not describe this offer — fail closed.
  const labelFamily = unitFamily(label.unit);
  if (labelFamily == null || offerFamily == null || labelFamily !== offerFamily) {
    return { status: "suppress" };
  }
  // Corroboration: the offer's own arithmetic must prove the declared pack.
  // unit_price_min is published per the pricing BASE unit (#598), so
  // price ÷ unitPrice is the pack size in base units — directly comparable
  // with the declared label's base-scale size.
  if (price == null || !Number.isFinite(price) || price <= 0) {
    return { status: "suppress" };
  }
  if (unitPrice == null || !Number.isFinite(unitPrice) || unitPrice <= 0) {
    return { status: "suppress" };
  }
  const ratio = price / unitPrice;
  if (Math.abs(ratio - label.size) > SCALE_TOLERANCE * label.size + 1e-9) {
    return { status: "suppress" };
  }
  return { status: "declared", label };
}