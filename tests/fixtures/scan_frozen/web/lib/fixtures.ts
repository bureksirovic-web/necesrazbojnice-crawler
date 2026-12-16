// ─────────────────────────────────────────────────────────────────────────────
// FIXTURE DATASET (mock mode)
// Deterministic, synthetic price data used by lib/api.ts until the real
// cijene-api (upstream/) is wired in. Nothing here is real market data —
// brands are named for realism only; every price is generated.
//
// Coverage: 5 demo towns × 6 chains × 12 products × ~400 days of history.
// Generation is seeded, so results are stable across reloads within a run.
// ─────────────────────────────────────────────────────────────────────────────
import type { Chain, Product, Store, UnitCode } from "./types";

export const HISTORY_DAYS = 400;
/** A chain whose newest price is older than this is flagged "podaci od DD.MM." */
export const STALE_DAYS = 7;

export const DEMO_TOWN_SLUGS = ["zagreb", "split", "varazdin", "osijek", "rijeka"] as const;

export const CHAINS: Chain[] = [
  { code: "tommy", name: "Tommy", color: "#e4002b" },
  { code: "lidl", name: "Lidl", color: "#0058a8" },
  { code: "plodine", name: "Plodine", color: "#f7941d" },
  { code: "kaufland", name: "Kaufland", color: "#6f2da8" },
  { code: "spar", name: "SPAR", color: "#00a651" },
  { code: "studenac", name: "Studenac", color: "#0fb5ae" },
];

/** How many days behind "today" each chain's newest prices are (mock freshness). */
export const CHAIN_LAG_DAYS: Record<string, number> = {
  tommy: 0,
  kaufland: 0,
  lidl: 1,
  spar: 2,
  plodine: 8, // stale -> "podaci od DD.MM." badge
  studenac: 16, // stale -> badge
};

interface ProductSeed {
  ean12: string; // first 12 digits; check digit computed
  slug: string;
  name: string;
  brand: string;
  unit: UnitCode;
  baseQuantity: number; // g / ml / kom per package
  quantityLabel: string;
  sidrenaCijena: number;
  basePrice: number; // typical shelf price (EUR)
}

const PRODUCT_SEEDS: ProductSeed[] = [
  { ean12: "385600123001", slug: "mlijeko-punomasno-1l", name: "Mlijeko punomasno 1 l", brand: "Dalmacija", unit: "l", baseQuantity: 1000, quantityLabel: "1 l", sidrenaCijena: 1.19, basePrice: 1.15 },
  { ean12: "385600123002", slug: "brasno-glatko-5kg", name: "Brašno glatko tip 400 5 kg", brand: "Franck", unit: "kg", baseQuantity: 5000, quantityLabel: "5 kg", sidrenaCijena: 5.2, basePrice: 4.99 },
  { ean12: "385600123003", slug: "mljevena-kava-250g", name: "Mljevena kava 250 g", brand: "Franck", unit: "kg", baseQuantity: 250, quantityLabel: "250 g", sidrenaCijena: 3.49, basePrice: 3.29 },
  { ean12: "385600123004", slug: "jaja-velicine-l-20kom", name: "Jaja veličine L 20 kom", brand: "Dalmacija", unit: "kom", baseQuantity: 20, quantityLabel: "20 kom", sidrenaCijena: 4.5, basePrice: 4.19 },
  { ean12: "385600123005", slug: "suncokretovo-ulje-1l", name: "Suncokretovo ulje 1 l", brand: "Sunčano", unit: "l", baseQuantity: 1000, quantityLabel: "1 l", sidrenaCijena: 2.69, basePrice: 2.49 },
  { ean12: "385600123006", slug: "spagete-500g", name: "Špagete od tvrde pšenice 500 g", brand: "Barese", unit: "kg", baseQuantity: 500, quantityLabel: "500 g", sidrenaCijena: 1.49, basePrice: 1.29 },
  { ean12: "385600123007", slug: "sir-gauda-300g", name: "Sir gauda 300 g", brand: "Dalmacija", unit: "kg", baseQuantity: 300, quantityLabel: "300 g", sidrenaCijena: 3.79, basePrice: 3.59 },
  { ean12: "385600123008", slug: "sunka-pure-200g", name: "Pureća šunka 200 g", brand: "Pevex", unit: "kg", baseQuantity: 200, quantityLabel: "200 g", sidrenaCijena: 3.19, basePrice: 2.89 },
  { ean12: "385600123009", slug: "deterdzent-za-rublje-2l", name: "Tekući deterdžent za rublje 2 l", brand: "EkoČisto", unit: "l", baseQuantity: 2000, quantityLabel: "2 l", sidrenaCijena: 5.99, basePrice: 5.49 },
  { ean12: "385600123010", slug: "cokolada-mlijeko-100g", name: "Mliječna čokolada 100 g", brand: "Kraš", unit: "kg", baseQuantity: 100, quantityLabel: "100 g", sidrenaCijena: 1.99, basePrice: 1.79 },
  { ean12: "385600123011", slug: "maslac-250g", name: "Maslac 250 g", brand: "Dalmacija", unit: "kg", baseQuantity: 250, quantityLabel: "250 g", sidrenaCijena: 3.99, basePrice: 3.79 },
  // #678/review-727: the only đ-bearing fixture product — pins that a đ query
  // still matches đ-bearing product text after fold() maps đ→dj (query side
  // and index side fold with the SAME function). Slug follows the đ→dj
  // transliteration convention (Đakovo → "djakovo").
  { ean12: "385600123012", slug: "djumbir-u-prahu-50g", name: "Đumbir u prahu 50 g", brand: "Franck", unit: "g", baseQuantity: 50, quantityLabel: "50 g", sidrenaCijena: 0.89, basePrice: 0.79 },
];

/** (ean12|chain) pairs whose newest day carries an active special price ("akcija"). */
const CURRENT_PROMOS = new Set([
  "385600123001|lidl",
  "385600123003|tommy",
  "385600123005|kaufland",
  "385600123010|spar",
  "385600123009|plodine",
]);

export function ean13(first12: string): string {
  let sum = 0;
  for (let i = 0; i < 12; i++) sum += Number(first12[i]) * (i % 2 === 0 ? 1 : 3);
  return first12 + String((10 - (sum % 10)) % 10);
}

export const PRODUCTS: Product[] = PRODUCT_SEEDS.map((s) => ({
  ean: ean13(s.ean12),
  slug: s.slug,
  name: s.name,
  brand: s.brand,
  unit: s.unit,
  baseQuantity: s.baseQuantity,
  quantityLabel: s.quantityLabel,
  sidrenaCijena: s.sidrenaCijena,
}));

export function productByEan(ean: string): Product | undefined {
  return PRODUCTS.find((p) => p.ean === ean);
}

// ── deterministic RNG ────────────────────────────────────────────────────────
function hash(str: string): number {
  let h = 2166136261;
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const round2 = (n: number) => Math.round(n * 100) / 100;

// ── dates (local, no UTC drift) ──────────────────────────────────────────────
const TODAY = (() => {
  const d = new Date();
  return new Date(d.getFullYear(), d.getMonth(), d.getDate(), 12);
})();

export function isoDate(d: Date): string {
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function daysAgo(n: number): Date {
  const d = new Date(TODAY);
  d.setDate(d.getDate() - n);
  return d;
}

/** Epoch ms at local noon — stable chart x values across DST. */
export function noonMs(d: Date): number {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate(), 12).getTime();
}

export function parseIsoNoon(iso: string): Date {
  const [y, m, day] = iso.split("-").map(Number);
  return new Date(y, m - 1, day, 12);
}

/** Date indices 0..HISTORY_DAYS-1 -> 0 is HISTORY_DAYS-1 days ago. */
export const HISTORY_DATES: string[] = Array.from({ length: HISTORY_DAYS }, (_, i) =>
  isoDate(daysAgo(HISTORY_DAYS - 1 - i)),
);

// ── stores ───────────────────────────────────────────────────────────────────
const STREETS = [
  "Zrinski trg", "Ilica", "Kvaternikov trg", "Vukovarska cesta",
  "Sinjska ulica", "Trg slobode", "Ulica kralja Zvonimira", "Frankopanska ulica",
  "Petra Preradovića", "Ulica grada Vukovara",
];

const TOWN_STORE_COUNT: Record<string, number> = {
  zagreb: 3, // per chain
  split: 2,
  varazdin: 2,
  osijek: 2,
  rijeka: 1,
};

function buildStores(): Store[] {
  const stores: Store[] = [];
  for (const townSlug of DEMO_TOWN_SLUGS) {
    const townName =
      townSlug === "zagreb" ? "Zagreb" :
      townSlug === "split" ? "Split" :
      townSlug === "varazdin" ? "Varaždin" :
      townSlug === "osijek" ? "Osijek" : "Rijeka";
    const perChain = TOWN_STORE_COUNT[townSlug] ?? 1;
    for (const chain of CHAINS) {
      const count =
        chain.code === "studenac" || chain.code === "spar"
          ? Math.max(1, perChain - 1)
          : perChain;
      for (let s = 0; s < count; s++) {
        const rng = mulberry32(hash(`${townSlug}|${chain.code}|store|${s}`));
        const street = STREETS[Math.floor(rng() * STREETS.length)];
        const number = 2 + Math.floor(rng() * 180);
        stores.push({
          id: `${chain.code}-${townSlug}-${s + 1}`,
          chainCode: chain.code,
          name: `${chain.name} ${townName} — ${street} ${number}`,
          address: `${street} ${number}, ${townName}`,
          townSlug,
        });
      }
    }
  }
  return stores;
}

export const STORES: Store[] = buildStores();

export function storesInTown(townSlug: string): Store[] {
  return STORES.filter((s) => s.townSlug === townSlug);
}

// ── price history per (ean, chain) ──────────────────────────────────────────
export interface ChainSeries {
  /** index-aligned with HISTORY_DATES */
  mpc: number[];
  special: (number | null)[];
}

const CHAIN_PRICE_FACTOR: Record<string, number> = {
  tommy: 1.0,
  lidl: 0.88,
  plodine: 1.06,
  kaufland: 0.93,
  spar: 1.03,
  studenac: 1.12,
};

function buildChainSeries(): Map<string, ChainSeries> {
  const map = new Map<string, ChainSeries>();
  for (const seed of PRODUCT_SEEDS) {
    for (const chain of CHAINS) {
      const rng = mulberry32(hash(`${seed.ean12}|${chain.code}|series`));
      const base = seed.basePrice * (CHAIN_PRICE_FACTOR[chain.code] ?? 1);
      const drift = (rng() - 0.45) * 0.18; // slow trend over the whole history
      const seasonPhase = rng() * Math.PI * 2;
      // one optional promo window somewhere in the last ~4 months
      const hasWindow = rng() < 0.3;
      const windowStart = Math.floor(rng() * (HISTORY_DAYS - 120));
      const windowLen = 5 + Math.floor(rng() * 8);
      const mpc: number[] = [];
      const special: (number | null)[] = [];
      for (let i = 0; i < HISTORY_DAYS; i++) {
        const t = i / (HISTORY_DAYS - 1);
        const seasonal = 1 + 0.04 * Math.sin(seasonPhase + t * Math.PI * 2);
        const noise = 1 + (rng() - 0.5) * 0.05;
        const price = round2(base * (1 + drift * t) * seasonal * noise);
        const inWindow = hasWindow && i >= windowStart && i < windowStart + windowLen;
        // "Current" promo lands on the chain's newest day (chains publish
        // with a lag — Lidl's newest day is yesterday, Studenac 16 days ago).
        const isCurrentPromo =
          CURRENT_PROMOS.has(`${seed.ean12}|${chain.code}`) &&
          i === HISTORY_DAYS - 1 - (CHAIN_LAG_DAYS[chain.code] ?? 0);
        if (inWindow || isCurrentPromo) {
          const depth = 0.72 + rng() * 0.13;
          mpc.push(price);
          special.push(round2(price * depth));
        } else {
          mpc.push(price);
          special.push(null);
        }
      }
      map.set(`${seed.ean12}|${chain.code}`, { mpc, special });
    }
  }
  return map;
}

// #317: the series build is the expensive part of this module — 12 products
// × 6 chains × 400 days = 28,800 generated points. It used to run at module
// import, so every route that touched fixtures.ts (even only PRODUCTS or
// stores) paid for it. Now it is computed on the first chainSeries() call
// and memoized. Generation is seeded and deterministic, so caching is safe;
// exported signatures and return shapes are unchanged.
let chainSeriesCache: Map<string, ChainSeries> | null = null;
function getChainSeries(): Map<string, ChainSeries> {
  if (chainSeriesCache === null) {
    chainSeriesCache = buildChainSeries();
  }
  return chainSeriesCache;
}

/** Per-store price multiplier (a store is ±6% around its chain). */
export function storeFactor(storeId: string, ean12: string): number {
  const rng = mulberry32(hash(`${storeId}|${ean12}|factor`));
  return 0.94 + rng() * 0.12;
}

/** Does this store carry this product? (~85% yes — drives incomplete baskets). */
export function storeCarries(storeId: string, ean: string): boolean {
  return mulberry32(hash(`${storeId}|${ean}|carry`))() < 0.85;
}

export function chainSeries(ean: string, chainCode: string): ChainSeries | undefined {
  const ean12 = ean.slice(0, 12);
  return getChainSeries().get(`${ean12}|${chainCode}`);
}

export function chainLastDate(chainCode: string): string {
  return isoDate(daysAgo(CHAIN_LAG_DAYS[chainCode] ?? 0));
}

/** Index into HISTORY_DATES of the chain's newest price. */
export function chainLastIndex(chainCode: string): number {
  const lag = CHAIN_LAG_DAYS[chainCode] ?? 0;
  return HISTORY_DAYS - 1 - lag;
}

export function isStale(chainCode: string): boolean {
  return (CHAIN_LAG_DAYS[chainCode] ?? 0) > STALE_DAYS;
}

export function chainColor(chainCode: string): string {
  return CHAINS.find((c) => c.code === chainCode)?.color ?? "#666";
}

export function chainName(chainCode: string): string {
  return CHAINS.find((c) => c.code === chainCode)?.name ?? chainCode;
}