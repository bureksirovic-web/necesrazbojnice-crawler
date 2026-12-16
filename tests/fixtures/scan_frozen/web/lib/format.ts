// Croatian number/date formatting. Rules: decimal comma (Intl hr-HR gives
// this), € AFTER the number, dates as DD.MM.[YYYY].

const eur = new Intl.NumberFormat("hr-HR", {
  style: "currency",
  currency: "EUR",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const num2 = new Intl.NumberFormat("hr-HR", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const num3 = new Intl.NumberFormat("hr-HR", {
  minimumFractionDigits: 3,
  maximumFractionDigits: 3,
});

/** 12.9 -> "12,90 €" */
export function formatEUR(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return eur.format(value);
}

// #465 (S2, dup of closed #170): the API publishes unit "g" on bipa chain
// rows (crawler raw_unit "GR") while the unit_price_min that travels with
// them is always €/kg — Croatian retail law prices "cijena po jedinici mjere"
// per the family's BASE unit (per kg / per l), never per a sub-multiple
// (documented in fork/service/routers/v2.py, cjena-crawler #45 block).
// Measured on the live API (:8123, 2026-12-07, read-only): 28/28 sampled
// unit="g" chain rows have min_price / unit_price_min == the pack size in kg
// (0.023–0.6), and the product-level unit of every one of those products is
// "kg" — e.g. %+HIPP BIO DJEČJE MLIJEKO 12+ 600GR (bipa): min_price 11.65,
// unit_price_min 19.42 → 11.65 / 19.42 = 0.6 kg; rendered "19,42 €/g" the
// number is off by 1000×. Root cause is backend-side (_unit_price_base_unit
// fails closed when the bipa rows carry quantity NULL); this display-layer
// mapping keeps the primary comparison number correct until that lands.
// Only "g" is remapped: "ml" never reaches the web (the backend _UNIT_ALIASES
// folds ml→L), and no other sub-base unit is published by the API.
function displayUnit(unit: string): string {
  return unit === "g" ? "kg" : unit;
}

// ── #598 (S2): pack-size / unit-label normalization ────────────────────────
//
// Root cause (re-verified on the live API, :8123, 2026-12-08, read-only
// probes — evidence/unit-label-598-report.md §data):
//  1. Product-level base_quantity travels on a GRAMS/ML scale while the
//     product unit is the base unit ("kg"/"l") — klara toast:
//     base_quantity=500, unit="kg" rendered "500 kg" (a 1000× lie; the pack
//     is 500 g). Same for ml-scale values under unit="l": a 375 ml detergent
//     rendered "375 l", a 2 l milk "2000 l".
//  2. Chain rows labeled unit="kom" still carry PER-BASE-UNIT prices
//     (€/kg, €/l — Croatian retail law, #465 above). klara pivac:
//     min_price 2.20, unit_price_min 4.40 → 2.20 / 4.40 = 0.5 kg; the row
//     rendered "4,40 €/kom". Gloria kava studenac: 3.99 / 15.96 = 0.25 kg.
//
// Normalization rules — deterministic, arithmetic-first, never fabricate:
//  - A row's ratio price / unit_price is the pack size in the pricing base
//    unit. For a kom row, a ratio near 1 or the known piece count supports
//    per-piece pricing. Otherwise the product unit can resolve kg/l.
//  - base_quantity scale is confirmed the same way: bq ≈ sizeInBase (base
//    scale) or bq ≈ sizeInBase × 1000 (sub scale), within 2% relative.
//  - Ambiguous pairings render the RAW value+unit honestly (no guessing):
//    when the arithmetic contradicts bq, or no price data exists, the raw
//    pairing stands. Without price data a documented threshold applies:
//    bq ≥ 100 under unit kg/l is sub-scale. (Measured 2026-12-08: live
//    kg/l rows do carry values in [10,100) — 15/20/25/26 — so the threshold
//    is only a last resort; arithmetic decides whenever a price exists.)
//  - A unit price whose dimension cannot be resolved renders the number
//    without a unit suffix.

/** Relative tolerance for the base/sub-scale arithmetic match (2%). */
const SCALE_TOLERANCE = 0.02;

/** Label number with a Croatian decimal comma; integers stay integers. */
export function labelNumber(value: number): string {
  return Number.isInteger(value) ? String(value) : String(value).replace(".", ",");
}

export interface PackSizeInput {
  baseQuantity: number | null;
  unit: string | null;
  /** Cheapest package price (EUR), when known — enables the arithmetic check. */
  price?: number | null;
  /** Cheapest unit price (EUR per base unit), when known. */
  unitPrice?: number | null;
}

/**
 * Shopper-honest pack-size label for #598: "500 g" (not "500 kg"),
 * "375 ml" (not "375 l"), "2 l" (not "2000 l"). Returns null when the
 * pairing is unknowable (missing unit/quantity, or a kom count that is not
 * a positive integer — the existing lib/api.ts mapProduct honesty rule).
 * Pure: no network, no storage, no Croatian prose (only unit tokens).
 */
export function formatPackSize(input: PackSizeInput): string | null {
  const { baseQuantity: bq, unit } = input;
  if (
    bq == null ||
    !Number.isFinite(bq) ||
    bq <= 0 ||
    unit == null ||
    unit === ""
  ) {
    return null;
  }

  if (unit === "kom") {
    // Piece count must be a positive integer (live kom base_quantity is
    // unreliable otherwise, e.g. 0.018 — lib/api.ts mapProduct, #466 era).
    return Number.isInteger(bq) ? `${labelNumber(bq)} kom` : null;
  }

  // Published directly in sub units — render as-is.
  if (unit === "g" || unit === "ml") return `${labelNumber(bq)} ${unit}`;

  const subUnit = unit === "kg" ? "g" : unit === "l" ? "ml" : null;
  if (subUnit == null) return null; // unknown unit code — raw pairing impossible

  // Base scale vs sub scale? Arithmetic first (the row's own price data),
  // threshold only when no price exists (documented last resort, #598).
  let subScale: boolean;
  const { price, unitPrice } = input;
  if (
    price != null &&
    Number.isFinite(price) &&
    unitPrice != null &&
    Number.isFinite(unitPrice) &&
    unitPrice > 0
  ) {
    const sizeInBase = price / unitPrice; // pack size in pricing base units
    if (Math.abs(bq - sizeInBase * 1000) <= SCALE_TOLERANCE * sizeInBase * 1000) {
      subScale = true;
    } else if (Math.abs(bq - sizeInBase) <= SCALE_TOLERANCE * sizeInBase) {
      subScale = false;
    } else {
      // Arithmetic contradicts bq — ambiguous; show the raw pairing.
      return `${labelNumber(bq)} ${unit}`;
    }
  } else {
    subScale = bq >= 100;
  }

  if (!subScale) return `${labelNumber(bq)} ${unit}`;
  // Sub-scale value: render in sub units, folding whole kg/l up ("2000 ml"
  // → "2 l", "5000 g" → "5 kg" — matches the fixture quantityLabel forms).
  if (Number.isInteger(bq) && bq % 1000 === 0) return `${bq / 1000} ${unit}`;
  return `${labelNumber(bq)} ${subUnit}`;
}

export interface UnitPriceContext {
  /** Product-level unit — the mass/volume family signal for kom-labeled rows. */
  productUnit?: string | null;
  /** Product-level quantity, used to verify a price per piece in a multi-piece pack. */
  baseQuantity?: number | null;
  /** Package price (EUR) — enables the per-kom vs per-base ratio check. */
  price?: number | null;
}

/** Unit price, the primary comparison number: "3,45 €/kg", "12,99 €/l", "0,21 €/kom". */
export function formatUnitPrice(
  value: number | null | undefined,
  unit: string | null | undefined,
  context?: UnitPriceContext,
): string {
  if (value == null || !Number.isFinite(value)) return "—";
  // Sub-euro unit prices (e.g. 0,998 €/kg) keep 3 decimals for precision.
  const fmt = value < 1 ? num3.format(value) : num2.format(value);
  // Live products may have an unknown unit (products.unit is NULL until
  // enrichment) — then show the package price alone, never invent "/kg".
  if (unit == null || unit === "") return `${fmt} €`;
  if (unit === "kom" && context) {
    const { price, productUnit, baseQuantity } = context;
    if (price != null && Number.isFinite(price) && value > 0) {
      const ratio = price / value;
      if (Math.abs(ratio - 1) <= SCALE_TOLERANCE) return `${fmt} €/kom`;
      if (
        productUnit === "kom" &&
        baseQuantity != null && Number.isInteger(baseQuantity) && baseQuantity > 1 &&
        Math.abs(ratio - baseQuantity) <= SCALE_TOLERANCE * baseQuantity
      ) return `${fmt} €/kom`;
      // Resolve mislabeled mass and volume prices from the product unit (#598).
      if (productUnit === "kg" || productUnit === "g") return `${fmt} €/kg`;
      if (productUnit === "l" || productUnit === "ml") return `${fmt} €/l`;
      // #1116: piece family (product unit "kom") with ratio ≠ 1 — the
      // value is a per-piece price computed from the pack count (Pampers
      // 52 kom: 15,99 / 52 = 0,308 €/kom), so the denominator is €/kom,
      // never a bare number. #1136 refinement (merge integration): when
      // the product's base_quantity IS known and contradicts the ratio
      // (checked above), the per-piece label is not supported — render
      // the bare number instead of a false dimension. With baseQuantity
      // absent, #1116's blanket €/kom stands unchanged.
      if (productUnit === "kom" && baseQuantity == null) return `${fmt} €/kom`;
      return `${fmt} €`;
    }
  }
  return `${fmt} €/${displayUnit(unit)}`;
}

/** Plain number with Croatian decimal comma. */
export function formatNumber(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return num2.format(value);
}

function toDate(value: string | number | Date): Date {
  return value instanceof Date ? value : new Date(value);
}

const pad = (n: number) => String(n).padStart(2, "0");

/** "06.12." — for the staleness badge. */
export function formatDayMonth(value: string | number | Date): string {
  const d = toDate(value);
  return `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.`;
}

/** "06.12.2026." — full date shown on every page (data freshness). */
export function formatDate(value: string | number | Date): string {
  const d = toDate(value);
  return `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.${d.getFullYear()}.`;
}

/** "prije 8 dana" — Croatian human-readable age of a date. */
export function formatAge(value: string | number | Date): string {
  const d = toDate(value);
  const days = Math.round((Date.now() - d.getTime()) / 86_400_000);
  if (days <= 0) return "danas";
  if (days === 1) return "jučer";
  if (days <= 4) return `prije ${days} dana`;
  return `prije ${days} dana`;
}
