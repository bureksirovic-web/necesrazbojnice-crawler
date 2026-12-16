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
