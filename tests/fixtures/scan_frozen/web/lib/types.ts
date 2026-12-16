export type UnitCode = "kom" | "g" | "kg" | "ml" | "l";
export interface Store {
  id: string;
  chainCode: string;
  name: string;
  address: string;
  townSlug: string;
  townName?: string;
}
export interface CanonicalPackRecord {
  packCount: number | null;
  innerQuantity: number | null;
  unitBase: UnitCode | null;
  evidence: string | null;
}
export interface AkcijaFlag {
  verdict: string;
  current_price: number | null;
  best_price_30: number | null;
  regular_price: number | null;
  history_min: number | null;
  history_days: number;
  reference_min: number | null;
  reference: string | null;
  reason: string;
}

export interface ChainTownPrices {
  chainCode: string;
  /** hr#1841: the chain feed's OWN label for this row, verbatim — the
   *  retailer product name, the priced sales-pack quantity string and the
   *  raw unit as the feed states them. Absent on older backends; the card
   *  falls back to the canonical product values field by field. */
  retailerPack?: { name: string | null; quantity: string | null; unit: string | null };
  chainName?: string | null;
  min: number;
  max: number;
  unitPriceAtMin: number | null;
  casePackSize?: number | null;
  packQuantityConflict?: boolean | { declaredSize: number; rowSize: number } | null;
  canonicalPack?: CanonicalPackRecord | null;
  wholesaleCase?: boolean | null;
  special: boolean | null;
  unit: UnitCode | null;
  latestDate: string;
  stale: boolean;
  storeCount: number;
  offerScope?: "town" | "nearby";
  distanceKm?: number;
  townName?: string;
  akcija?: AkcijaFlag | null;
}

export interface BasketCell {
  ean: string;
  /** Effective price for `qty` units at this store, or null when unavailable. */
  price: number | null;
  unitPrice: number | null;
  special: boolean;
  date: string | null;
}
export interface BasketStoreRow {
  store: Store;
  chainCode: string;
  offerScope?: "town" | "nearby";
  distanceKm?: number;
  complete: boolean;
  missingCount: number;
  total: number | null;
  cells: BasketCell[];
  latestDate: string | null;
  stale: boolean;
}
export interface RadiusCoverage {
  storeSource: "store_town" | "town_radius" | null;
  radiusKm: number | null;
  radiusWidened: boolean;
}
export interface BasketPrices {
  rows: BasketStoreRow[];
  dataDate: string | null;
  townHasData: boolean;
  unknownEans?: string[];
  radius?: RadiusCoverage | null;
  mockMode?: boolean;
  error?: string;
}
