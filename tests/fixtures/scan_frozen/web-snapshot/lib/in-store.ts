export const IN_STORE_KEY = "cjena.in-store";
const TWO_HOURS_MS = 2 * 60 * 60 * 1000;

export interface InStoreShop {
  chainCode: string;
  chainName: string;
  storeCode: string;
  address: string | null;
  // #1654 (owner ruling A): the numeric /v2/stores/ store_id — the ONLY
  // store identity the web app sends to /v2/search/. Optional so selections
  // saved before #1654 (legacy storage) stay valid; resolveInStoreStoreId
  // resolves a legacy selection against the store list, and callers fail
  // closed to chain-level scoping when it stays unresolved. The retailer
  // store_code is never trusted as a store id.
  storeId?: number;
}

export interface InStoreSelection extends InStoreShop {
  townSlug: string;
  expiresAt: number;
}

function nonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

type StorePage = {
  town: string;
  source: string;
  offset: number;
  has_more: boolean;
  stores: {
    chain_code: string;
    chain_name: string | null;
    store_code: string;
    address: string | null;
    store_id?: number;
  }[];
};

// #1654: a usable store id is a positive safe integer — the numeric id the
// /v2/stores/ rows carry. Anything else (missing on legacy rows, malformed,
// a stringified code) is not an identity; callers fail closed, never guess.
function usableStoreId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 1;
}

export async function fetchInStoreShops(
  townSlug: string,
  signal?: AbortSignal,
  fetchPage: typeof fetch = fetch,
): Promise<InStoreShop[]> {
  const shops = new Map<string, InStoreShop>();
  let offset = 0;
  while (true) {
    const query = new URLSearchParams({ town: townSlug, offset: String(offset) });
    const response = await fetchPage(`/api/v2/stores/?${query}`, { signal });
    if (!response.ok) throw new Error(`Store list HTTP ${response.status}`);

    const page: StorePage = await response.json();
    if (page.town !== townSlug) throw new Error("Store list town mismatch");
    // The endpoint may substitute nearby branches for towns with thin coverage.
    if (page.source === "town_radius") return [];
    if (
      page.source !== "store_town" || page.offset !== offset ||
      !Array.isArray(page.stores) || typeof page.has_more !== "boolean" ||
      (page.has_more && page.stores.length === 0)
    ) {
      throw new Error("Invalid store list page");
    }

    for (const row of page.stores) {
      if (!nonEmptyString(row.chain_code) || !nonEmptyString(row.store_code)) continue;
      const shop: InStoreShop = {
        chainCode: row.chain_code,
        chainName: row.chain_name?.trim() || row.chain_code,
        storeCode: row.store_code,
        address: row.address?.trim() || null,
      };
      // Retain the numeric store_id ONLY when the row carries a usable one.
      if (usableStoreId(row.store_id)) shop.storeId = row.store_id;
      shops.set(`${shop.chainCode}:${shop.storeCode}`, shop);
    }
    if (!page.has_more) return [...shops.values()];
    offset += page.stores.length;
  }
}

export function parseInStoreSelection(
  raw: string | null,
  townSlug: string,
  now = Date.now(),
): InStoreSelection | null {
  if (!raw) return null;
  try {
    const selection: InStoreSelection | null = JSON.parse(raw);
    if (
      !selection || selection.townSlug !== townSlug ||
      !nonEmptyString(selection.chainCode) || !nonEmptyString(selection.chainName) ||
      !nonEmptyString(selection.storeCode) ||
      (selection.address !== null && !nonEmptyString(selection.address)) ||
      !Number.isFinite(selection.expiresAt) ||
      selection.expiresAt <= now || selection.expiresAt > now + TWO_HOURS_MS ||
      // #1654: a storeId is trusted only when usable; a malformed one fails
      // closed with the whole selection (never half-trusted).
      (selection.storeId !== undefined && !usableStoreId(selection.storeId))
    ) return null;
    return selection;
  } catch {
    return null;
  }
}

// #1654 (owner ruling A): resolve the selection's numeric store id BEFORE
// searching. A selection that already carries one passes through untouched;
// a LEGACY selection (saved before #1654) is resolved against the store list
// by town + chain + store code. Anything unresolved — no matching row, a
// failed fetch, a row without a usable store_id — yields null and callers
// fail closed to chain-level scoping; the retailer store_code is never used
// as an id.
export async function resolveInStoreStoreId(
  selection: InStoreSelection,
  signal?: AbortSignal,
  fetchPage: typeof fetch = fetch,
): Promise<number | null> {
  if (usableStoreId(selection.storeId)) return selection.storeId;
  try {
    const shops = await fetchInStoreShops(selection.townSlug, signal, fetchPage);
    const match = shops.find(
      (shop) => shop.chainCode === selection.chainCode && shop.storeCode === selection.storeCode,
    );
    return match && usableStoreId(match.storeId) ? match.storeId : null;
  } catch {
    return null;
  }
}

const listeners = new Set<() => void>();
let volatileSelection: string | null | undefined;

export function subscribeToInStoreSelection(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function getInStoreSnapshot(): string | null {
  if (volatileSelection !== undefined) return volatileSelection;
  try {
    return sessionStorage.getItem(IN_STORE_KEY);
  } catch {
    return null;
  }
}

function writeSelection(raw: string | null) {
  try {
    if (raw === null) sessionStorage.removeItem(IN_STORE_KEY);
    else sessionStorage.setItem(IN_STORE_KEY, raw);
    volatileSelection = undefined;
  } catch {
    volatileSelection = raw;
  }
  listeners.forEach((listener) => listener());
}

export function saveInStoreSelection(townSlug: string, shop: InStoreShop) {
  writeSelection(JSON.stringify({ ...shop, townSlug, expiresAt: Date.now() + TWO_HOURS_MS }));
}

export function clearInStoreSelection() {
  writeSelection(null);
}
