// Pinned web mapper excerpts. Only HTTP transport and unrelated product
// metadata are replaced here. Unexpected requests must fail the replay.
import type {
  BasketCell, BasketPrices, BasketStoreRow, CanonicalPackRecord,
  ChainTownPrices, RadiusCoverage, UnitCode,
} from "./types";

export interface V2AkcijaFlag {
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
export interface V2CanonicalPackWire {
  pack_count: number | null;
  inner_quantity: number | null;
  unit_base: string | null;
  evidence: string | null;
}
interface V2ChainRow {
  alias_ean?: string;
  chain: string;
  brand?: string | null;
  chain_name: string | null;
  name?: string | null;
  min_price: number | null;
  max_price: number | null;
  unit_price_min: number | null;
  price_date: string | null;
  n_stores: number | null;
  unit: string | null;
  raw_unit: string | null;
  base_quantity?: number | null;
  quantity?: string | null;
  reference_price: number | null;
  reference_price_date: string | null;
  akcija?: V2AkcijaFlag | null;
  offer_scope?: "town" | "nearby" | null;
  distance_km?: number | null;
  town_name?: string | null;
  canonical_pack?: V2CanonicalPackWire | null;
  pack_quantity_conflict?: boolean | null;
  wholesale_case?: boolean | null;
}
interface V2BasketItem {
  alias_ean?: string;
  ean: string;
  price: number | null;
  unit_price: number | null;
  regular_price: number | null;
  special_price: boolean | number | null;
  price_date: string | null;
  canonical_pack?: V2CanonicalPackWire | null;
  unit_price_min?: number | null;
  base_quantity?: number | null;
}
interface V2BasketStore {
  chain: string;
  chain_name: string | null;
  store_code: string;
  address: string | null;
  complete: boolean;
  missing_count: number;
  missing_eans: string[];
  total: number | null;
  items: V2BasketItem[];
  offer_scope?: "town" | "nearby" | null;
  distance_km?: number | null;
  town_name?: string | null;
}
interface V2Basket {
  town: string;
  town_name: string | null;
  as_of: string | null;
  items_requested: number;
  unknown_eans: string[];
  stores: V2BasketStore[];
  ranking: unknown;
  cheapest: unknown;
  rule: unknown;
  store_source?: string | null;
  radius_km?: number | null;
  radius_widened?: boolean;
}

export const STALE_DAYS = 7;
export function parseIsoNoon(iso: string): Date {
  const [y, m, day] = iso.split("-").map(Number);
  return new Date(y, m - 1, day, 12);
}
export function isUsableRetailPrice(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}
function parseUnit(raw: unknown): UnitCode | null {
  if (typeof raw !== "string") return null;
  const s = raw.trim().toLowerCase();
  if (s === "kom" || s === "ko") return "kom";
  if (s === "g") return "g";
  if (s === "kg") return "kg";
  if (s === "ml") return "ml";
  if (s === "l") return "l";
  return null;
}

function ageDays(iso: string): number {
  return Math.floor((Date.now() - parseIsoNoon(iso).getTime()) / 86_400_000);
}

function canonicalKeyPresent(row: unknown): boolean {
  return typeof row === "object" && row !== null && "canonical_pack" in row;
}

function canonicalOfferFacts(row: V2ChainRow): {
  unitPrice: number | null;
  unit: UnitCode | null;
  casePackSize: number | null;
  packQuantityConflict: boolean;
  canonicalPack: CanonicalPackRecord | null;
  wholesaleCase: boolean | null;
} {
  const rec = row.canonical_pack ?? null;
  const unitBase = rec != null && rec.unit_base != null ? parseUnit(rec.unit_base) : null;
  const packCount = rec != null && typeof rec.pack_count === "number" ? rec.pack_count : null;
  return {
    unitPrice: isUsableRetailPrice(row.unit_price_min) ? row.unit_price_min : null,
    unit: unitBase ?? parseUnit(row.unit),
    casePackSize:
      packCount != null && packCount > 1 && typeof row.base_quantity === "number"
        ? row.base_quantity
        : null,
    packQuantityConflict: row.pack_quantity_conflict === true,
    canonicalPack:
      rec == null
        ? null
        : {
            packCount: rec.pack_count ?? null,
            innerQuantity: rec.inner_quantity ?? null,
            unitBase,
            evidence: rec.evidence ?? null,
          },
    wholesaleCase: row.wholesale_case ?? null,
  };
}

function parseRadiusCoverage(d: {
  store_source?: unknown;
  radius_km?: unknown;
  radius_widened?: unknown;
}): RadiusCoverage | null {
  const src = d.store_source;
  const km = d.radius_km;
  const widened = d.radius_widened;
  const hasSource = src === "store_town" || src === "town_radius";
  const hasKm = typeof km === "number" && Number.isFinite(km) && km > 0;
  if (!hasSource && !hasKm && widened == null) return null;
  return {
    storeSource: hasSource ? (src as "store_town" | "town_radius") : null,
    radiusKm: hasKm ? (km as number) : null,
    radiusWidened: widened === true,
  };
}

export function eanIdentity(ean: string): string {
  return ean.length === 12 ? "0" + ean : ean;
}

const round2 = (n: number) => Math.round(n * 100) / 100;

async function fetchV2(path: string, params: Record<string, string>) {
  const response = await fetch(`http://scan.test/v2${path}?${new URLSearchParams(params)}`);
  if (!response.ok) throw new Error(`unrecorded request ${path}`);
  return response.json();
}

export async function getFreshness(): Promise<{mockMode: boolean}> {
  throw new Error("unexpected freshness request");
}

export async function getProductDetail(ean: string, town?: string, _options?: {skipHistory: boolean}) {
    if (!town) throw new Error("expected town");
    const townScoped = true;
    const data: {name: string, chains: V2ChainRow[]} = await fetchV2(
      `/products/${encodeURIComponent(ean)}/`, { town }
    );
    const perChain: ChainTownPrices[] = townScoped
      ? (data.chains ?? [])
          .flatMap((r): ChainTownPrices | null => {
            const min = r.min_price;
            const date = r.price_date;
            if (!isUsableRetailPrice(min) || date == null) return null; // row without a usable price
            if (canonicalKeyPresent(r)) {
              // #1333 (RC3-T5b): the row answered `canonical_pack` (key
              // present, even as null) — the API's published values ARE the
              // answer; no legacy derivation (case-pack / title-qty /
              // declared-pack / canonical-unit, all in one-result-mapper)
              // runs for this row.
              const facts = canonicalOfferFacts(r);
              return {
                chainCode: r.chain,
                ...(r.alias_ean ? { alias_ean: r.alias_ean } : {}),
                // hr#1788 Luna FIX 3: the wire's chain display name.
                chainName: r.chain_name ?? null,
                min,
                max: r.max_price ?? min,
                unitPriceAtMin: facts.unitPrice,
                casePackSize: facts.casePackSize,
                packQuantityConflict: facts.packQuantityConflict,
                special: null, // v2 chain rows carry no special flag
                unit: facts.unit,
                latestDate: date,
                stale: ageDays(date) > STALE_DAYS,
                storeCount: r.n_stores ?? 0,
                // #1326: offer provenance — map ONLY the keys the wire
                // carries (same convention as the legacy branch below).
                ...(r.offer_scope != null ? { offerScope: r.offer_scope } : {}),
                ...(r.distance_km != null ? { distanceKm: r.distance_km } : {}),
                ...(r.town_name != null ? { townName: r.town_name } : {}),
                akcija: r.akcija ?? null,
                canonicalPack: facts.canonicalPack,
                wholesaleCase: facts.wholesaleCase,
                // hr#1841: the feed's verbatim label rides along — raw_unit
                // wins over the normalized unit, quantity is the feed string.
                retailerPack: {
                  name: r.name ?? null,
                  quantity: r.quantity ?? null,
                  unit: r.raw_unit ?? r.unit ?? null,
                },
              };
            }
            // hr#1768: the row did NOT answer `canonical_pack` — the API's
            // published values stand as-is and the pack/unit fields stay
            // UNKNOWN (the legacy derivation chain #942/#1207/#1215/#1209 is
            // deleted; cr#597/#624 makes the API the single pack source).
            const publishedUnitPrice = isUsableRetailPrice(r.unit_price_min)
              ? r.unit_price_min
              : null;
            return {
              chainCode: r.chain,
              ...(r.alias_ean ? { alias_ean: r.alias_ean } : {}),
              // hr#1788 Luna FIX 3: the wire's chain display name.
              chainName: r.chain_name ?? null,
              min,
              max: r.max_price ?? min,
              unitPriceAtMin: publishedUnitPrice,
              casePackSize: null,
              packQuantityConflict: null,
              special: null, // v2 chain rows carry no special flag
              unit: parseUnit(r.unit),
              latestDate: date,
              stale: ageDays(date) > STALE_DAYS,
              storeCount: r.n_stores ?? 0,
              // #1326 (RC1-T4a): offer provenance — map ONLY the keys the
              // wire carries; a row from an older API leaves them undefined
              // (the web ships BEFORE the API; never fabricate a value).
              ...(r.offer_scope != null ? { offerScope: r.offer_scope } : {}),
              ...(r.distance_km != null ? { distanceKm: r.distance_km } : {}),
              ...(r.town_name != null ? { townName: r.town_name } : {}),
              // #104: pass the verdict through when the backend provides it
              // (undefined on unmerged backends — render nothing, never guess).
              akcija: r.akcija ?? null,
              // hr#1841: the feed's verbatim label on the legacy branch too.
              retailerPack: {
                name: r.name ?? null,
                quantity: r.quantity ?? null,
                unit: r.raw_unit ?? r.unit ?? null,
              },
            };
          })
          .filter((v): v is ChainTownPrices => v != null)
          .sort((a, b) => a.min - b.min)
      : [];


    return { product: {slug: ean, name: data.name}, perChain, mockMode: false, error: null };
}

export async function getBasketPrices(townSlug: string, items: {ean: string; qty: number}[]): Promise<BasketPrices> {
    const data: V2Basket = await fetchV2("/basket/", {
      town: townSlug, eans: items.map((i) => i.ean).join(","),
    });
    const seen = new Set<string>();
    const rows: BasketStoreRow[] = [];
    for (const s of data.stores) {
      const key = `${s.chain}:${s.store_code}`;
      if (seen.has(key)) continue; // v2 duplicate-row quirk — dedupe
      seen.add(key);
      const cells: BasketCell[] = items.map((it) => {
        // hr#1784: match by normalised identity so a padded UPC-A and its
        // stripped wire form are the same item.
        const found = (s.items ?? []).find(
          (x) => eanIdentity(x.ean) === eanIdentity(it.ean) ||
            // Storage strips every leading zero, including both UPC-E zeros.
            (/^[0-9]{8,13}$/.test(x.ean) && x.ean === it.ean.replace(/^0+/, "")),
        );
        return {
          ean: it.ean,
          ...(found?.alias_ean ? { alias_ean: found.alias_ean } : {}),
          price: found?.price != null ? round2(found.price * it.qty) : null,
          // #1333 (RC3-T5b): the basket consumer takes the SAME bypass —
          // when the item answered `canonical_pack` (key present, even as
          // null), the cell's unitPrice is the parity value `unit_price_min`
          // (an explicit null stands as null — the raw crawler copy must not
          // leak in). Key absent → the legacy per-item `unit_price` is
          // unchanged. `price` keeps its per-item meaning either way.
          unitPrice:
            found != null && canonicalKeyPresent(found)
              ? isUsableRetailPrice(found.unit_price_min)
                ? found.unit_price_min
                : null
              : (found?.unit_price ?? null), // per unit — qty-independent, real
          // #202: the AK badge means a REAL discount only. Crawlers write
          // special_price == regular_price when no promotion exists (99.3% of
          // live rows), so `special_price != null` alone is a fake-discount
          // signal. Badge only when the claimed special is STRICTLY below the
          // regular price; null/missing/equal — including a bare boolean
          // claim with no value — → no badge (unknown ≠ false).
          special:
            found != null &&
            typeof found.special_price === "number" &&
            typeof found.regular_price === "number" &&
            found.special_price < found.regular_price,
          // hr#1433 ([A2-KUPUJEM#1]): the PER-ITEM price date — map the
          // item's own `price_date`, never the row's latestDate (siblings
          // can be priced on different days). Missing/null → null, never a
          // guess.
          date: found?.price_date ?? null,
        };
      });
      const missingCount = cells.filter((c) => c.price == null).length;
      const complete = missingCount === 0 && cells.length > 0;
      const latestDate = (s.items ?? [])
        .map((x) => x.price_date)
        .filter((d): d is string => d != null)
        .sort()
        .at(-1) ?? null;
      rows.push({
        store: {
          id: key,
          chainCode: s.chain,
          name: s.address ?? `${s.chain_name ?? s.chain} ${s.store_code}`,
          address: s.address ?? "",
          townSlug,
          // #1327 (RC1-T4b): the store's settlement when the wire labels it
          // (fellow-settlement offer) — map ONLY the key the wire carries;
          // an older API leaves it undefined (never fabricate a town).
          ...(s.town_name != null ? { townName: s.town_name } : {}),
        },
        chainCode: s.chain,
        // #1327 (RC1-T4b): offer provenance — map ONLY the keys the wire
        // carries; a row from an older API leaves them undefined (the web
        // ships BEFORE the API; never fabricate a value).
        ...(s.offer_scope != null ? { offerScope: s.offer_scope } : {}),
        ...(s.distance_km != null ? { distanceKm: s.distance_km } : {}),
        complete,
        missingCount,
        total: complete ? round2(cells.reduce((sum, c) => sum + (c.price ?? 0), 0)) : null,
        cells,
        latestDate,
        stale: latestDate != null && ageDays(latestDate) > STALE_DAYS,
      });
    }

    // Complete baskets first (cheapest qty-weighted total first); incomplete never compete.
    rows.sort((a, b) => {
      if (a.complete !== b.complete) return a.complete ? -1 : 1;
      if (a.complete && b.complete) return (a.total ?? 0) - (b.total ?? 0);
      return a.missingCount - b.missingCount || a.store.name.localeCompare(b.store.name, "hr");
    });

    const dataDate =
      rows.map((r) => r.latestDate).filter((d): d is string => d != null).sort().at(-1) ?? null;
    return {
      rows,
      dataDate,
      townHasData: rows.length > 0,
      unknownEans: data.unknown_eans ?? [],
      mockMode: false,
      // Issue #962: the response's own radius fields, parsed — never invented.
      radius: parseRadiusCoverage(data),
    };
}
