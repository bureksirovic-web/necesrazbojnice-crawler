import type { InStoreSelection } from "./in-store";
import type { StorePrefs } from "./my-stores";
import type { RadiusCoverage } from "./types";

export interface ScanOffer {
  id: string;
  chainCode: string;
  /**
   * hr#1789 (SCAN S10): the offering store's key (`<chain>:<store_code>`, the
   * basket row's `store.id`) so the scan oracle can pin a resolver row to ONE
   * archive row (price, date, store). ABSENT on chain-min fallback rows — the
   * v2 detail carries no per-chain store id; the oracle resolves the chain's
   * cheapest store from the archive instead. Never fabricated.
   */
  storeId?: string;
  /**
   * hr#1788 Luna FIX 3 (PR #1808): shopper-facing label. ABSENT when no
   * display name is known — the raw chainCode is NEVER the label.
   */
  name?: string;
  price: number;
  date: string;
  /**
   * hr#1422 (A1-VERDICT#2): EUR per base unit from the basket cell
   * (BasketCell.unitPrice), null when the cell carries none. Optional so
   * existing row literals (tests, older callers) stay valid.
   */
  unitPrice?: number | null;
  /**
   * hr#1788 (SCAN S8): offer provenance, preserved from the wire row
   * (#1326/#1327 offerScope / distanceKm / store.townName). Undefined on
   * rows an older API served — render nothing, never a guess.
   */
  offerScope?: "town" | "nearby";
  distanceKm?: number;
  townName?: string;
  /**
   * hr#1788: the chain-published 30-day low (detail.perChain[].akcija
   * .best_price_30, joined by chainCode). ABSENT when the chain published
   * none — observed history NEVER substitutes for it.
   */
  publishedLow?: number | null;
}

export interface ScanOffers {
  source: RadiusCoverage["storeSource"];
  rows: ScanOffer[];
}

export interface ScanPrices {
  shop: ScanOffer | null;
  townMinimum: ScanOffer | null;
  other: ScanOffer | null;
  /**
   * hr#1788 (SCAN S8): the NEAREST priced nearby offer (smallest
   * distanceKm among offerScope:"nearby" rows). Distinct from townMinimum
   * — a nearby price never receives the town-minimum label. Null when no
   * nearby row carries a distance.
   */
  nearest: ScanOffer | null;
}

export function selectScanPrices(
  offers: ScanOffers,
  // hr#1788: the selection is nullable — the town-first answer computes
  // prices WITHOUT a shop pick. Null selection: shop stays null, the town
  // minimum is the cheapest town-scope row of ANY chain, and `nearest`
  // carries the closest nearby offer.
  selection: InStoreSelection | null,
  // #1418 (A1-STORES#6): optional device store preferences, keyed by row id
  // (`${chainCode}:${storeCode}`). Defaults to {} — omitted prefs preserve
  // the previous behavior exactly (BarcodeScan's two-argument call site).
  prefs: StorePrefs = {},
): ScanPrices {
  const id = selection ? `${selection.chainCode}:${selection.storeCode}` : null;
  // The selected shop itself is NEVER filtered: its own preference (even
  // "hidden") is irrelevant to `shop` — the user is standing in it.
  const shop = id == null ? null : offers.rows.find((row) => row.id === id) ?? null;
  let townMinimum: ScanOffer | null = null;
  let other: ScanOffer | null = null;
  let nearest: ScanOffer | null = null;
  for (const row of offers.rows) {
    if (id != null && row.id === id) continue;
    // #1418: hidden rows are candidates for NEITHER `other` nor
    // `townMinimum` (Luna finding on PR #1627: the filter originally covered
    // only `other`, so a hidden cheaper offer leaked into the town minimum).
    if (prefs[row.id] === "hidden") continue;
    // hr#1788: the nearest NEARBY offer — only rows the API labelled
    // nearby with a usable distance compete; the closest wins, ties keep
    // input order (strictly-closer replacement only).
    if (
      row.offerScope === "nearby" &&
      row.distanceKm != null &&
      Number.isFinite(row.distanceKm) &&
      (nearest == null ||
        row.distanceKm < (nearest.distanceKm ?? Number.POSITIVE_INFINITY))
    ) {
      nearest = row;
    }
    // On equal price a starred row wins over an unstarred one; equal
    // unstarred offers keep input order (strictly-cheaper replacement only).
    if (other == null || row.price < other.price) {
      other = row;
    } else if (
      row.price === other.price &&
      prefs[row.id] === "star" &&
      prefs[other.id] !== "star"
    ) {
      other = row;
    }
    if (
      shop == null &&
      // hr#1788: a nearby price NEVER receives the town-minimum label.
      row.offerScope !== "nearby" &&
      (selection == null
        // No shop pick (Luna FIX on PR #1808): the town minimum requires an
        // EXPLICIT offerScope:"town" — an unclassified row (older API, no
        // offerScope key) may be a nearby price and must never claim the
        // town-minimum label. Unclassified rows stay other/nearest
        // candidates.
        ? row.offerScope === "town"
        : offers.source === "store_town" && row.chainCode === selection.chainCode) &&
      (townMinimum == null || row.price < townMinimum.price ||
        (row.price === townMinimum.price && row.date > townMinimum.date))
    ) {
      townMinimum = row;
    }
  }
  const comparison = shop ?? townMinimum ?? nearest;
  if (comparison && other && other.price >= comparison.price) other = null;
  return { shop, townMinimum, other, nearest };
}