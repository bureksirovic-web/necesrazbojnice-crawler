import type { RadiusCoverage } from "./types";
export interface ScanOffer {
  alias_ean?: string;
  id: string;
  chainCode: string;
  storeId?: string;
  name?: string;
  price: number;
  date: string;
  unitPrice?: number | null;
  offerScope?: "town" | "nearby";
  distanceKm?: number;
  townName?: string;
  publishedLow?: number | null;
}
export interface ScanOffers {
  source: RadiusCoverage["storeSource"];
  rows: ScanOffer[];
}
