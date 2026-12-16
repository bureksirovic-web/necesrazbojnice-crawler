// Shared domain types for the Cjena.hr frontend.
//
// CURRENT MODE: LIVE — these mirror the shapes the v2 API (fork/service/routers/v2.py)
// actually serves against live cjena, verified field-by-field on 2026-12-06. Where a
// field is nullable it is because the live data is genuinely nullable (e.g. every
// products.name/brand/unit/quantity is NULL until enrichment lands) — the UI must
// render the absence honestly, never a fabricated stand-in.

export type UnitCode = "kom" | "g" | "kg" | "ml" | "l";

export interface Town {
  slug: string;
  name: string;
  municipality: string | null;
  county: string | null;
  postalCodes: string | null;
  lat: number | null;
  lon: number | null;
}

export interface TownInfo {
  slug: string;
  /**
   * true ONLY while this TownInfo is served from the fixture fallback (synthetic
   * demo towns). Live registry towns (data/towns.csv, 6.7k+) are real → false.
   */
  demo: boolean;
  /**
   * true when the town has at least one IMPORTED store (present in public.stores,
   * i.e. price-capable). City-mapped-only stores (v2 `imported: false`, no price
   * rows) do NOT make a town "have data" — that would contradict getBasketPrices,
   * which only ever prices imported stores.
   */
  hasData: boolean;
  /**
   * Issue #1288 (S2): true when the town-stores answer FAILED (a transient
   * outage — network error/5xx — not a definitive "no stores" answer), so
   * the presence claim is unproven: hasData:false in an outage-shaped shape
   * (the production honest-empty and the dev/test fixture fallback) is an
   * honest UNKNOWN, never a definitive absence. A false absence claim during an outage
   * is the #208 fail-honest violation the product page's banner gate must
   * never make: while this flag is set, consumers treat town presence as
   * UNKNOWN and must not render absence claims (the "town has no data"
   * banner) — the same pattern as ProductDetail.error, extended to partial
   * degradation. Undefined/false = the stores answer was definitive: the
   * genuine store-less town keeps the unflagged honest-empty shape and its
   * absence banner still fires (#208 true-absence contract). Freshness
   * availability NEVER sets this flag — freshness only feeds dataDate
   * (#984): a freshness failure degrades the date badges, never presence.
   */
  presenceUnknown?: boolean;
  /**
   * Latest price date among this town's chains (ISO yyyy-mm-dd). Caveat: v2
   * freshness is chain-level (fold state), NOT town-verified — a chain can show a
   * date here while its town stores lag. Documented in web-wire-report.md.
   */
  dataDate: string | null;
  stores: Store[];
  chainFreshness: ChainFreshness[];
}

export interface Chain {
  code: string;
  name: string;
  color: string;
}

export interface Store {
  /** `${chain_code}:${store_code}` — public.stores has no store_code column of its own. */
  id: string;
  chainCode: string;
  /**
   * Display name. public.stores carries NO name column — the honest identifier
   * is the address (or chain+store_code when address is missing). Never invent
   * a store name.
   */
  name: string;
  address: string;
  townSlug: string;
  /**
   * #1327 (RC1-T4b, epic crawler#264): settlement the store belongs to when
   * the v2 basket response labels it with a fellow settlement (v2
   * `stores[].town_name`, e.g. "Ladimirevci" for a store near Valpovo). Set
   * ONLY on basket store rows whose wire row carries a non-null town_name;
   * undefined on older APIs and on every other Store producer — consumers
   * must render nothing on undefined, never a guess.
   */
  townName?: string;
}

export interface ChainFreshness {
  chainCode: string;
  /** Last date we have a price for this chain (ISO). null = never published. */
  lastDate: string | null;
  /** true when lastDate is older than the staleness threshold. null freshness → false ("unknown ≠ stale"). */
  stale: boolean;
}

export interface Product {
  ean: string;
  /**
   * Deterministic slug: slugify(name) — falls back to the EAN when the name is
   * missing (live products.name is NULL until enrichment). URLs are
   * /proizvod/{slug}-{ean}; the product page canonicalizes on mismatch.
   */
  slug: string;
  /**
   * Display name. Live products.name is NULL → falls back to the EAN (the real,
   * unique identifier). When enrichment lands, real names appear automatically.
   */
  name: string;
  /** Canonical display text, when supplied by the catalog API. */
  displayName?: string;
  /** Source of the canonical display text as reported by the API. */
  nameSource?: string;
  /** Original retailer text, when supplied by the catalog API. */
  rawName?: string;
  /** NULL until brand enrichment lands (live: every product brand is NULL). */
  brand: string | null;
  /**
   * NULL when unknown. product_detail fills it from chain rows; search/list do
   * NOT (their product-level unit is NULL) — the per-chain unit lives on
   * CheapestOffer.unit / ChainTownPrices.unit instead.
   */
  unit: UnitCode | null;
  /** Package size in base units (g / ml / kom) — basis for €/kg, €/l. NULL when unknown. */
  baseQuantity: number | null;
  /** Derived "${baseQuantity} ${unit}" — null when either part is unknown. */
  quantityLabel: string | null;
  /**
   * Retailer's original pack text from the search payload (for example
   * "5 x 52"). Unlike baseQuantity, it preserves an explicit multipack
   * breakdown for search relevance; it is not displayed as a quantity claim.
   */
  retailerQuantity?: string | null;
  /** "Sidrena cijena" — fixed anchor/reference price for the package (EUR). */
  sidrenaCijena: number | null;
}

/**
 * #1333 (RC3-T5b, epic cjena-crawler#266): the API's canonical pack record
 * for one offer row (the wire `canonical_pack` object, cjena-crawler PR
 * #270). Mirrored verbatim onto CheapestOffer / ChainTownPrices when the
 * row carried it — the web consumes the record at its entry point instead
 * of re-deriving the pack from titles/quantities.
 */
export interface CanonicalPackRecord {
  /** Number of inner units in the sold pack (1 = a single piece); null when
   *  the API published no count. */
  packCount: number | null;
  /** Size of ONE inner unit in the base unit of `unitBase`; null when the
   *  API published no inner size. */
  innerQuantity: number | null;
  /** Base unit the unit price is per ("kom" | "g" | "kg" | "ml" | "l");
   *  null when the API published no unit family. */
  unitBase: UnitCode | null;
  /** The evidence the record was derived from ("name", "quantity",
   *  "name+quantity", "sales-unit", "published-unit-price", "product-name",
   *  "name-slash"); null when unknown. */
  evidence: string | null;
}

export interface CheapestOffer {
  /** Effective (lowest) price the shopper pays, EUR, per package. */
  price: number;
  /**
   * Regular (non-special) price. NULL on live data: v2 chain rows carry no
   * regular price — never render a fabricated MPC.
   */
  regularPrice: number | null;
  /**
   * "Akcija" applies. NULL on live data: v2 chain rows carry no special flag.
   * (The basket endpoint DOES expose special_price — BasketCell.special is real.)
   */
  special: boolean | null;
  /** EUR per base unit — the primary comparison number. NULL when v2 could not compute it.
   *  #942: when the backend failed to normalize a retailer CASE pack (Metro
   *  "10 L"/"15 L" rows publish unit_price_min == min_price), lib/api.ts
   *  derives price ÷ case size from the row's retailer quantity — see the
   *  case-pack derivation in one-result-mapper. #1215: rows with NO unit price at all (a 1 kg flour
   *  pack the retailer labeled "kom") derive from the product-level
   *  canonical pack, and `unit` is overridden with the product unit. */
  unitPrice: number | null;
  /** Unit of the price above (from the v2 chain row) — null when unknown. */
  unit: UnitCode | null;
  /**
   * #942: case size in the base unit of `unit` above, derived from the
   * retailer's priced sales pack when the row's quantity proves a multi-unit
   * pack AND its family matches the product unit (so it can stand in for the
   * product-level pack label). NULL when no case derivation fired.
   */
  casePackSize?: number | null;
  /**
   * #1209: the row's quantity CONTRADICTS the pack declared by the product
   * name/base_quantity within fill noise (e.g. Kaufland milk rows carrying
   * "1.031" around a declared 1 L pack). When set, `unitPrice` above uses
   * the DECLARED pack size and this object preserves both numbers for
   * audit — the raw row quantity stays on Product.retailerQuantity. NULL
   * when inputs agree or no correction fired (see declaredPackPatch in
   * one-result-mapper).
   * #1333: on a CANONICAL row the value is the API's own
   * `pack_quantity_conflict` boolean (false = the API affirmatively says the
   * quantities agree); the {declaredSize, rowSize} object shape only comes
   * from the legacy declared-pack derivation (key-absent rows).
   */
  packQuantityConflict?: boolean | { declaredSize: number; rowSize: number } | null;
  /**
   * #1333 (RC3-T5b): the row's canonical pack record, mirrored from the
   * API. NULL = the API ANSWERED and the pack was untrusted (`canonical_pack`
   * present as an explicit null) — the record is authoritative and no legacy
   * derivation ran. UNDEFINED = the API did not answer at all (older backend,
   * key absent) — the legacy derivation chain owns the row's prices. The
   * absent-vs-null distinction IS the authority signal; never conflate them.
   */
  canonicalPack?: CanonicalPackRecord | null;
  /**
   * #1333 (RC3-T5b): the API's wholesale-case flag for the row (a
   * cash-and-carry case offer). Mirrored from `wholesale_case` on canonical
   * rows; undefined when the API did not answer (older backend).
   */
  wholesaleCase?: boolean | null;
  chainCode: string;
  /** NULL on live data: v2 chain rows carry no store name (only n_stores). */
  storeName: string | null;
  /** ISO date of this price. */
  date: string;
}

export interface SearchHit {
  product: Product;
  cheapest: CheapestOffer | null;
  /** Agreed retailer brand when the catalog brand is absent, for variant grouping. */
  retailerBrand?: string;
  /** Pack evidence from the same retailer row as the shelf price. */
  retailerPack?: { name: string | null; quantity: string | null; unit: string | null };
  /**
   * Stores in town carrying this product.
   *
   * SOURCE (live): v2 counts measured from PRICE ROWS (COUNT of stores with a
   * price for this product in this town) — always measured, never NULL. The old
   * fold_runs ledger contract (verdict folded/no_data measured; blocked never
   * measured, NULL must not render as 0) is preserved in git history; v2 does
   * not expose fold state, so the NULL-as-0 risk is gone at the source.
   */
  storeCount: number;
  /**
   * #1326 (RC1-T4a, epic crawler#264): true when at least one PRICED store
   * in the selected settlement itself offers this product (v2 /search/
   * product row `has_town_offer`). false = the hit's prices come from
   * fellow settlements. Undefined on responses served by an older API (the
   * web ships BEFORE the API) — same convention as altNames/chainCodes:
   * undefined means "unknown", never a claim of absence.
   */
  hasTownOffer?: boolean;
  /**
   * #1691 (owner test 12.12): true when the API served this hit as a NATIONAL
   * fallback — a chain-level (national/online) offer kept because the selected
   * settlement has no store offer for it (the electronics-chain case: bigbang
   * et al. have no Đakovo store). Mirrored from the v2 product row
   * `national_fallback` (crawler lane impl-1691-national). UNDEFINED = the API
   * did not answer (older backend) — "unknown", never a claim of absence
   * (same convention as hasTownOffer). Consumers rendering these prices MUST
   * drop town-local claims (#923: national prices never render as LOCAL) —
   * see app/kategorija/[slug]/page.tsx ChainCategoryView.
   */
  nationalFallback?: boolean;
  /**
   * Retailer names for the SAME product from the v2 /search/ chain rows
   * (#1128). The product-level name can omit a product-class marker that a
   * chain row carries (e.g. "DUKATOS 150 g SELE.KAVA" vs the Studenac row
   * "JOGURT DUKATOS SEL. KAVA 150 g"); lib/search-relevance.ts consults
   * these in the staple exclusion check. Optional — absent on fixture and
   * detail-path hits; undefined means "no chain names known".
   */
  altNames?: string[];
  /**
   * Retailer chain codes carrying the SAME product in the v2 /search/ chain
   * rows (#1131, Luna FIX on PR #1184; Luna round 4: PRICED rows only — an
   * unpriced row is not a carrier). lib/search-relevance.ts uses this FULL
   * set — not just the cheapest offer's chain — to decide whether a hit
   * is PET-ONLY: a product a grocery chain also carries must keep its
   * grocery prices even when the pet chain is cheapest, and a pet-only
   * product must not be saved by an unpriced grocery row. Optional — absent
   * on fixture and detail-path hits; undefined means "chain set unknown",
   * and the relevance filter then falls back to the cheapest-offer
   * evidence (same pet-chain signal, narrower knowledge).
   */
  chainCodes?: string[];
}

/**
 * Fake-discount ("akcija") verdict for one chain — cjena-hr #104.
 *
 * Produced by the backend (GET /v2/products/{ean}/ chain row `akcija`) via
 * service/price_flags.py: the verdict for the chain's displayed special
 * price, judged against the chain's published 30-day lowest and our own
 * price history. Every number that produced the verdict travels with it —
 * the UI shows the numbers, never a bare verdict.
 */
export interface AkcijaFlag {
  /** "genuine" | "not-genuine" | "insufficient-history" | "no-discount"
   *  ("no-discount" added by crawler PR #50 for special == regular rows;
   *  rendered as the neutral grey badge, cjena-hr #356) */
  verdict: string;
  /** The claimed (special) price being judged — EUR per package. */
  current_price: number | null;
  /** Chain-published 30-day lowest used as reference, or null. */
  best_price_30: number | null;
  /** The row's own regular price, or null. */
  regular_price: number | null;
  /** Lowest price in our own 30-day history window, or null. */
  history_min: number | null;
  /** Distinct earlier days of own history inside the window. */
  history_days: number;
  /** Lowest usable reference the verdict compared against, or null. */
  reference_min: number | null;
  /** Which reference decided: "best_price_30" | "history_min" | "regular_price" | null. */
  reference: string | null;
  /** Backend English prose naming the deciding numbers. Carried for API
   *  consumers; the UI builds its explanation client-side instead
   *  (akcijaReasonCroatian, PR #153 review S1 #3). */
  reason: string;
}

export interface ChainTownPrices {
  chainCode: string;
  /** hr#1841: the chain feed's OWN label for this row, verbatim — the
   *  retailer product name, the priced sales-pack quantity string and the
   *  raw unit as the feed states them. Absent on older backends; the card
   *  falls back to the canonical product values field by field. */
  retailerPack?: { name: string | null; quantity: string | null; unit: string | null };
  /**
   * hr#1788 Luna FIX 3 (PR #1808): the chain's DISPLAY name from the detail
   * data (v2 `chains[].chain_name`). Null/absent when the API served none —
   * consumers never fall back to the raw chainCode as a label.
   */
  chainName?: string | null;
  min: number;
  max: number;
  /** EUR per base unit at the min price — NULL when v2 could not compute it.
   *  #942: may be derived from the retailer's priced sales pack (Metro case
   *  rows) when the backend failed to normalize — see the case-pack
   *  derivation in one-result-mapper.
   *  #1215: rows with NO unit price at all derive from the product-level
   *  canonical pack, and `unit` is overridden with the product unit. */
  unitPriceAtMin: number | null;
  /**
   * #942: case size in the base unit of `unit` above, derived from the
   * retailer's priced sales pack when the row's quantity proves a multi-unit
   * pack AND its family matches the product unit. NULL when no case
   * derivation fired.
   */
  casePackSize?: number | null;
  /**
   * #1209: the row's quantity contradicts the pack declared by the product
   * name/base_quantity within fill noise — `unitPriceAtMin` above uses the
   * DECLARED pack size and this object preserves both numbers for audit.
   * NULL when inputs agree or no correction fired (declaredPackPatch in
   * one-result-mapper).
   * #1333: on a CANONICAL row the value is the API's own
   * `pack_quantity_conflict` boolean; the object shape only comes from the
   * legacy declared-pack derivation (key-absent rows).
   */
  packQuantityConflict?: boolean | { declaredSize: number; rowSize: number } | null;
  /**
   * #1333 (RC3-T5b): the row's canonical pack record, mirrored from the
   * API. NULL = the API answered "untrusted pack" (explicit null; no legacy
   * derivation ran); UNDEFINED = the API did not answer (older backend, key
   * absent; the legacy chain owns the row).
   */
  canonicalPack?: CanonicalPackRecord | null;
  /**
   * #1333 (RC3-T5b): the API's wholesale-case flag for the row. Undefined
   * when the API did not answer (older backend).
   */
  wholesaleCase?: boolean | null;
  /** NULL on live data: v2 chain rows carry no special flag (unknown ≠ false). */
  special: boolean | null;
  /** Unit of these prices (from the v2 chain row) — null when unknown. */
  unit: UnitCode | null;
  /** ISO — filtered non-null at the source (rows without price_date are dropped). */
  latestDate: string;
  stale: boolean;
  /** Stores of this chain in town carrying the product (measured from price rows). */
  storeCount: number;
  /**
   * #1326 (RC1-T4a, epic crawler#264): provenance of this row's offer —
   * "nearby" means the priced store sits in a fellow settlement, not the
   * selected town. Undefined on rows served by an older API (the web ships
   * BEFORE the API): render nothing, never a guess.
   */
  offerScope?: "town" | "nearby";
  /**
   * #1326 (RC1-T4a): straight-line distance in km from the selected town's
   * centre to the quoted store. Undefined when the API did not label the
   * row (older API) or the distance is unknown — render nothing, never a
   * guess.
   */
  distanceKm?: number;
  /**
   * #1326 (RC1-T4a): settlement the quoted store belongs to (e.g.
   * "Ladimirevci"). Undefined on rows served by an older API.
   */
  townName?: string;
  /**
   * Fake-discount verdict for this chain's displayed akcija price (#104).
   * Undefined on fixture/degraded rows and on chains without a special-price
   * claim (the backend sends null then); render nothing, never a guess.
   */
  akcija?: AkcijaFlag | null;
}

export interface ProductDetail {
  product: Product;
  townHasData: boolean;
  /**
   * #1326 (RC1-T4a, epic crawler#264): true when at least one PRICED store
   * in the selected settlement itself offers this product. false + a
   * non-empty perChain means the prices come from fellow settlements (each
   * row's offerScope/townName/distanceKm says which). Undefined when the
   * API serving this response predates the field (the web ships BEFORE the
   * API) — consumers must not treat undefined as false; render the
   * town-local claim only on a real boolean.
   */
  hasTownOffer?: boolean;
  dataDate: string | null;
  perChain: ChainTownPrices[];
  /** Lowest effective price (per package, EUR) across the town in last 30 days. */
  low30d: number | null;
  chainFreshness: ChainFreshness[];
  /**
   * Set when getProductDetail served a minimal honest detail because the API
   * was unreachable for a product the fixture dataset does not cover (#208).
   * Not part of the API contract — a UI-level flag, same convention as
   * BasketPrices.error: while set, absence claims (townHasData banners,
   * "no chain has data" empties) must not render — the cause is the outage,
   * not missing store data.
   */
  error?: string;
  /**
   * Issue #1288 (S2): folded in from TownInfo.presenceUnknown — true when
   * the town-stores answer FAILED (transient outage), so townHasData:false
   * is an honest UNKNOWN, not a definitive absence. The product page's
   * "town has no data" banner gate stays silent while this is set (and
   * additionally requires the page's own perChain rows to be empty — an
   * absence banner must never render above real prices). Same fail-honest
   * pattern as `error` (#208/#204), extended to partial degradation.
   */
  townPresenceUnknown?: boolean;
  /**
   * Issue #178 / #990: canonical product facts (EU 1169/2011) served by
   * GET /v2/products/{ean}/ as the `product_info` field. OPTIONAL and
   * nullable: absent/undefined on the outage-minimal and fixture paths,
   * null when the API served the product but carries no facts record for
   * this EAN. Consumers must render nothing (hide the section) when it is
   * null/undefined — never a fabricated facts block.
   */
  product_info?: ProductInfo | null;
}

export type HistoryRange = "30d" | "90d" | "1y" | "all";

export interface HistorySeries {
  chainCode: string;
  chainName: string;
  color: string;
  /** t = epoch ms (day or Monday-of-week), v = mean effective price (EUR). */
  points: { t: number; v: number | null }[];
}

export interface PriceHistory {
  granularity: "day" | "week";
  series: HistorySeries[];
  /**
   * true when this history was served from the fixture fallback (API
   * unreachable) — the chart must say so loudly (inline notice in PriceChart).
   */
  mockMode?: boolean;
  /**
   * #1232: true when THIS response is an availability failure — the history
   * service failed (429/5xx/timeout/network), NOT that the town has no
   * observations. The chart must render an outage state, never the
   * "Nema povijesnih podataka" absence claim. Absent/false = a genuine
   * answer from the API (which may honestly be an empty series).
   */
  unavailable?: boolean;
}

/**
 * GOAL F7 v3 (issue #263): the store-type categories the kosarica filter
 * knows. Petrol stations, kiosks and pet shops must not compete as
 * unlabelled grocery stores in the cheapest-single-store ranking — they
 * are shown only when they stock the whole cart, labelled by type, and
 * can be filtered out.
 *
 * DERIVED CLIENT-SIDE: the v2 basket endpoint's store rows carry no
 * store_type field (GET /v2/basket/ returns only chain/chain_name/
 * store_code/address — verified live 2026-12-07, evidence in
 * evidence/storetype-263/). Until the API exposes it (follow-up issue
 * filed), the category is derived from the chain code in lib/basket.ts.
 * When the API lands, this is the shape BasketStoreRow.storeType takes.
 */
export type StoreTypeCategory = "benzinska_postaja" | "kiosk" | "pet";

export interface BasketCell {
  ean: string;
  /** Effective price for `qty` units at this store, or null when unavailable. */
  price: number | null;
  /** EUR per base unit — qty-independent (real value from v2 basket items). */
  unitPrice: number | null;
  /** Real boolean: v2 basket items expose special_price (null → false). */
  special: boolean;
  /**
   * hr#1433 ([A2-KUPUJEM#1]): the PER-ITEM price date (v2 basket item
   * `price_date`), never the row's latestDate — an item may be priced on a
   * different day than its siblings. null when the item carries no date
   * (older API, missing/null field, or the fixture fallback): render nothing,
   * never a guess.
   */
  date: string | null;
}

export interface BasketStoreRow {
  store: Store;
  chainCode: string;
  /**
   * #1327 (RC1-T4b, epic crawler#264): provenance of this store row's offer —
   * "nearby" means the priced store sits in a fellow settlement, not the
   * selected town (v2 `stores[].offer_scope`). Undefined on rows served by an
   * older API (the web ships BEFORE the API): render nothing, never a guess.
   */
  offerScope?: "town" | "nearby";
  /**
   * #1327 (RC1-T4b): straight-line distance in km from the selected town's
   * centre to this store (v2 `stores[].distance_km`). Undefined when the API
   * did not label the row (older API) or the distance is unknown — render
   * nothing, never a guess.
   */
  distanceKm?: number;
  /** All basket items available at this store. */
  complete: boolean;
  missingCount: number;
  /** Sum over available items (qty-weighted); null when the basket is incomplete. */
  total: number | null;
  cells: BasketCell[];
  latestDate: string | null;
  stale: boolean;
}

/**
 * Which store set produced a basket response and the radius applied (issue
 * #962). Mirrors the additive v2 keys `store_source` / `radius_km` /
 * `radius_widened`, which GET /v2/basket/ and POST /v2/basket/plan/ both
 * serve (verified live 2026-12-09 against the demo API, evidence/ below;
 * contract documented in lib/api.ts and web/lib/api-schema.ts).
 *
 * `storeSource: "town_radius"` means the town's own store list was empty and
 * the store set is a geospatial fallback around the town centre — i.e. the
 * stores are NEARBY, not IN the settlement. `radiusKm` is the widening radius
 * applied in km (null when the town's own stores were used). The UI must
 * disclose this instead of presenting nearby branches as in-town coverage.
 */
export interface RadiusCoverage {
  /** "store_town" = the town's own mapped stores; "town_radius" = geospatial
   *  fallback for storeless towns; null when the response omits the field. */
  storeSource: "store_town" | "town_radius" | null;
  /** The widening radius applied, in km; null when own stores were used. */
  radiusKm: number | null;
  /** true only when the 15 km ring was empty and 30 km was applied. */
  radiusWidened: boolean;
}

export interface BasketPrices {
  rows: BasketStoreRow[];
  dataDate: string | null;
  townHasData: boolean;
  /** EANs the API did not recognise at all (v2 unknown_eans) — surfaced, not hidden. */
  unknownEans?: string[];
  /**
   * Additive radius coverage from GET /v2/basket/ (issue #962): which store
   * set produced `rows` and the radius applied. Null when the response does
   * not carry the fields (older API or fixture fallback) — callers must treat
   * null as "unknown", never as "in town".
   */
  radius?: RadiusCoverage | null;
  /**
   * true when THIS response was served from the fixture fallback (kosarica must
   * show an inline notice — loud, never silent). Own-function state, unlike
   * DatasetFreshness.mockMode (global).
   */
  mockMode?: boolean;
  /**
   * Set when getBasketPrices threw and the page shows a local error state
   * (empty rows). Not part of the API contract — a UI-level flag.
   */
  error?: string;
}

/** One store in a two-store plan (v2 basket/plan `store_a`/`store_b`/`single`). */
export interface TwoStorePlanStore {
  storeId: string;
  storeCode: string | null;
  address: string | null;
  chain: string;
  chainName: string | null;
}

/** One line of the two-store split: which store buys which item, at what price. */
export interface TwoStorePlanSplitLine {
  ean: string;
  storeId: string;
  storeName: string;
  unitPrice: number | null;
  qty: number;
  lineTotal: number | null;
}

/** Coverage of the basket across the considered stores (v2 `coverage`). */
export interface TwoStorePlanCoverage {
  basketSize: number;
  comparableItems: number;
  coverageFraction: number;
  thin: boolean;
}

/**
 * A real two-store offer from POST /v2/basket/plan/ (issue #120, F8).
 * Only ever returned when the endpoint recommends "pair" with a positive
 * saving (or a completion under degraded coverage) — see getTwoStorePlan.
 */
export interface TwoStorePlan {
  town: string;
  townName: string | null;
  asOf: string | null;
  /** true when the offer carries a caveat (thin coverage) or is a completion. */
  degraded: boolean;
  /** Backend's finished sentence for the offer (rendered verbatim, not re-worded). */
  note: string | null;
  storeA: TwoStorePlanStore;
  storeB: TwoStorePlanStore;
  /** Pair total in EUR (exact arithmetic over the split). */
  total: number | null;
  /** EUR saved vs the best single store; null when no single store completes. */
  savingVsSingle: number | null;
  /** Best single-store total ("answer A"); null when no single store completes. */
  singleTotal: number | null;
  /** Display name of the best single store; null when none completes. */
  singleStoreName: string | null;
  trustworthy: boolean;
  untrustworthyReason: string | null;
  split: TwoStorePlanSplitLine[];
  coverage: TwoStorePlanCoverage;
}

export interface DatasetFreshness {
  /**
   * GLOBAL degradation flag: true while ANY api.ts function is serving fixture
   * data (module-level set). FreshnessBar renders the loud banner on every page
   * when true; self-heals when the failing function recovers.
   */
  mockMode: boolean;
  /** Latest price date across the whole dataset (ISO). */
  dataDate: string | null;
  chains: ChainFreshness[];
}

/** Result of POST /v2/users/ (register-path lane contract, frozen 2026-12-06). */
export interface RegisterResult {
  id: number;
  name: string;
  /** Returned ONCE, in the creating response only. Store in localStorage ("cjena_api_key"); send only as Authorization: Bearer (#67). */
  apiKey: string;
  createdAt: string;
}
// Issue #178: canonical product facts (EU 1169/2011), keyed by exact valid EAN.
// Served by GET /v2/products/{ean}/ as the `product_info` field (or null).
// Wire shape mirrors fork/service/product_info.py: `sources` carries one
// {source, retrieved} entry per whole field PLUS a nested per-nutrient map
// under the "nutrition" key.
export interface ProductInfoSource {
  source: string;
  retrieved?: string | null;
}

export interface ProductInfoSources {
  brand?: ProductInfoSource;
  net_qty?: ProductInfoSource;
  ingredients?: ProductInfoSource;
  allergens?: ProductInfoSource;
  storage?: ProductInfoSource;
  origin?: ProductInfoSource;
  producer?: ProductInfoSource;
  image_url?: ProductInfoSource;
  image_license?: ProductInfoSource;
  /** Per-nutrient provenance: nutrient key -> {source, retrieved}. */
  nutrition?: Record<string, ProductInfoSource>;
}

export interface ProductInfo {
  ean: string;
  brand: string | null;
  net_qty: string | null;
  ingredients: string | null;
  allergens: string[] | null;
  nutrition: {
    /** Declaration basis, e.g. "100 g/ml" (EU 1169/2011). */
    per?: string;
    energy_kJ?: number | null;
    energy_kcal?: number | null;
    fat_g?: number | null;
    saturates_g?: number | null;
    carbohydrates_g?: number | null;
    sugars_g?: number | null;
    protein_g?: number | null;
    salt_g?: number | null;
  } | null;
  storage: string | null;
  origin: string | null;
  producer: string | null;
  image_url: string | null;
  image_license: string | null;
  sources: ProductInfoSources | null;
  updated_at: string | null;
}
