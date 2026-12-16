import { parseRetailerQuantity } from "./one-result-mapper";
import { fold } from "./diacritics";
import { formatPackSize, formatUnitPrice, labelNumber } from "./format";
import type { SearchHit } from "./types";
import { resolveUnitPrice } from "./one-result-mapper";

type BaseUnit = "kg" | "l" | "kom";
type PackSize = { size: number; unit: BaseUnit };
type UnitPrice = { value: number; unit: BaseUnit };

export interface ProductPack {
  hit: SearchHit;
  label: string | null;
  size: number | null;
  unitPrice: UnitPrice | null;
}

export interface ProductGroup {
  key: string;
  first: SearchHit;
  name: string;
  brand: string | null;
  retail: ProductPack[];
  wholesale: ProductPack[];
  sizes: string[];
  best: ProductPack | null;
}

const PACK = String.raw`\d+(?:[.,]\d+)?\s*(?:kg|ml|kom|g|l)`;
const PACK_TOKEN = new RegExp(String.raw`(?<![\p{L}\d])(?<!\d[.,])${PACK}(?![\p{L}\d])`, "giu");
const MULTIPACK = new RegExp(
  String.raw`(?<![\p{L}\d])(?:(\d+)\s*[x×]\s*(${PACK})|(${PACK})\s*[x×]\s*(\d+))(?![\p{L}\d])`,
  "iu",
);
const PIECES = /(?<![\p{L}\d/])(\d+)\s*\/\s*1(?![\p{L}\d/])/u;
const CARTON = /\(\s*([2-9]|[1-9]\d)\s*\)/u;
const GASTRO = /\bgastro\b/iu;

const ABBREVIATIONS: Record<string, string> = {
  mlj: "mljevena",
  mljev: "mljevena",
  // hydrogen S2 (review of PR #1621): display-name.ts expands the
  // dot-terminated "MLJE." — the grouping map needs the same entry or an
  // abbreviated name normalizes differently in the two layers and the
  // variant never groups.
  mlje: "mljevena",
  slat: "slatka",
  slatk: "slatka",
  zač: "začinska",
  zac: "začinska",
};

const PAPRIKA_WORDS: Record<string, string> = {
  paprik: "paprika",
  sl: "slatka",
  sla: "slatka",
  lj: "ljuta",
};

const PAPRIKA_VARIANTS = new Set([
  "paprika", "mljevena", "slatka", "ljuta", "tucana", "čili", "delikat", "extra",
]);

// hr#1568: the closed coffee-descriptor set. Canonical order doubles as the
// grouping key normalizer; the pack qualifiers are non-identifying (same-EAN
// rows drop them) and are filtered out before the key is built.
const COFFEE_VARIANT_ORDER: readonly string[] = ["kava", "mljevena"];
const COFFEE_PACK_QUALIFIERS = new Set(["vre", "vr", "vrec"]);

const UNKNOWN_BRAND = /^(?:no brand|bez marke|nepoznato|unknown|n\/a|[-#]+)$/;

// hr#1568 (S1, owner live test 2026-12-11, Đakovo): products.brand is NULL
// on every row, so the variant grouping had no brand to key on and the same
// coffee never collapsed. These are the coffee brands MEASURED on the kava
// crawl rows (evidence/audit-cepin, evidence/audit-crikvenica,
// e2e/fixtures/search-kava.json: FRANCK/GLORIA/ILLY/ULTRA/DINOS/DAMAS/SAN)
// plus the owner-confirmed fixture brands (fixtures-hr1568-dakovo.json:
// Barcaffe, Anamaria). Recovery is conservative: a name qualifies only when
// it ALSO carries a coffee token and exactly ONE known brand token appears
// in it — two brand tokens (or none) recover nothing, and an unknown brand
// stays unknown. Never an invented expansion.
const COFFEE_BRANDS: Record<string, string> = {
  anamaria: "Anamaria",
  barcaffe: "Barcaffe",
  damas: "Damas",
  dinos: "Dinos",
  franck: "Franck",
  gloria: "Gloria",
  illy: "Illy",
  san: "San",
  ultra: "Ultra",
};

const COFFEE_TOKENS = new Set(["kava", "kave", "espresso", "coffee"]);

/**
 * Recover the brand of an unambiguous coffee name. Whole-token, folded
 * match against the measured brand vocabulary; requires a coffee token in
 * the same name so a non-coffee product that happens to carry one of these
 * words never gets a recovered brand.
 */
function recoverCoffeeBrand(text: string | null | undefined): string | null {
  if (!text) return null;
  const words = fold(text).split(/[^a-z0-9]+/);
  const found = new Set<string>();
  let coffee = false;
  for (const word of words) {
    if (COFFEE_TOKENS.has(word)) coffee = true;
    const brand = COFFEE_BRANDS[word];
    if (brand !== undefined) found.add(brand);
  }
  return coffee && found.size === 1 ? found.values().next().value! : null;
}

/** Preserve just the retailer fields needed to identify the priced pack. */
export function searchPackEvidence(
  rows: readonly { brand?: string | null }[],
  cheapest: { name?: string | null; quantity?: string | null; unit: string | null } | null,
): Pick<SearchHit, "retailerBrand" | "retailerPack"> {
  const brands = new Map<string, string>();
  for (const row of rows) {
    if (typeof row.brand !== "string") continue;
    const brand = row.brand.trim();
    const key = fold(brand);
    if (brand && !brands.has(key)) brands.set(key, brand);
  }
  // hr#1568: when NO chain row carries a brand (the common case — the
  // catalog brand is NULL and chain rows disagree or stay empty), an
  // unambiguous coffee name on the cheapest row recovers the brand so
  // variant grouping has one to key on. Chains that DO agree keep their
  // own brand; anything ambiguous keeps the field absent.
  const recovered = brands.size === 0 ? recoverCoffeeBrand(cheapest?.name) : null;
  const retailerBrand = brands.size === 1 ? brands.values().next().value : recovered;
  return {
    ...(retailerBrand && { retailerBrand }),
    ...(cheapest && {
      retailerPack: {
        name: cheapest.name ?? null,
        quantity: cheapest.quantity ?? null,
        unit: cheapest.unit,
      },
    }),
  };
}

function packSize(text: string | null | undefined, inheritedUnit?: string | null): PackSize | null {
  const parsed = parseRetailerQuantity(text);
  if (!parsed) return null;
  switch (parsed.unit ?? inheritedUnit?.trim().toLowerCase()) {
    case "g": return { size: parsed.size / 1000, unit: "kg" };
    case "kg": return { size: parsed.size, unit: "kg" };
    case "ml": return { size: parsed.size / 1000, unit: "l" };
    case "l": return { size: parsed.size, unit: "l" };
    case "ko":
    case "kom": return Number.isInteger(parsed.size) ? { size: parsed.size, unit: "kom" } : null;
    default: return null;
  }
}

function labelForPack({ size, unit }: PackSize): string {
  if (size < 1 && unit !== "kom") {
    return `${labelNumber(Number((size * 1000).toPrecision(12)))} ${unit === "kg" ? "g" : "ml"}`;
  }
  return `${labelNumber(size)} ${unit}`;
}

function variantName(clean: string, brand: string | null): string {
  let name = clean.toLocaleLowerCase("hr").replace(/[.,*()]+(?!\d)/g, " ").trim();
  if (brand) {
    // Match whole brand words against folded text, then remove the same
    // words from the display text so the Croatian spelling stays intact.
    const brandWords = fold(brand).split(/\s+/);
    const words = name.split(/\s+/);
    const start = words.findIndex((_, i) =>
      brandWords.every((word, offset) => fold(words[i + offset] ?? "") === word),
    );
    if (start >= 0) words.splice(start, brandWords.length);
    name = words.join(" ");
  }
  const expanded = name.split(/\s+/).map((word) => ABBREVIATIONS[word] ?? word);

  // Retailers reorder and truncate the same paprika descriptors. Only the
  // closed spice vocabulary gets this treatment. A recipe, smoked paprika,
  // or a product flavoured with paprika keeps its original qualifiers/order.
  const paprika = expanded.join(" ").replace(/(?<!\p{L})[šs] ex(?:tra)?\b/gu, "extra");
  const spiceWords = paprika.split(/\s+/)
    .filter((word) => !["začin", "začinska", "vrećica", "vrecica", "vr"].includes(word))
    .map((word) => PAPRIKA_WORDS[word] ?? (word === "cili" ? "čili" : word));
  if (spiceWords.includes("paprika") && spiceWords.every((word) => PAPRIKA_VARIANTS.has(word))) {
    const order = [...PAPRIKA_VARIANTS];
    return spiceWords.sort((a, b) => order.indexOf(a) - order.indexOf(b)).join(" ");
  }

  // hr#1568: coffee descriptors get the same closed-vocabulary treatment
  // paprika gets above. Retailers reorder the same qualifiers ("GLORIA
  // MLJEVENA KAVA" vs "KAVA GLORIA MLJEVENA" — the two Đakovo rows of
  // issue #1568), and the bag qualifier "vre"/"vr" is non-identifying:
  // same-EAN rows drop it ("KAVA GLORIA MLJEVENA 400g" vs "KAVA GLORIA
  // MLJEVENA VR 400g", EAN 3850291052380). Canonical order keeps equal
  // descriptor sets on one grouping key. A name carrying ANY word outside
  // the closed set (a subtype like zrno/instant, a line name, "&go") keeps
  // its original order — ground stays distinct from beans, instant and
  // decaffeinated (product decision: subtypes never merge).
  const coffeeWords = expanded.filter(
    (word) => COFFEE_VARIANT_ORDER.includes(word) || COFFEE_PACK_QUALIFIERS.has(word),
  );
  if (
    coffeeWords.length === expanded.length &&
    COFFEE_VARIANT_ORDER.every((word) => coffeeWords.includes(word))
  ) {
    return COFFEE_VARIANT_ORDER.filter((word) => coffeeWords.includes(word)).join(" ");
  }
  return expanded.join(" ");
}

function withoutPack(name: string): string {
  return name.replace(MULTIPACK, " ").replace(PACK_TOKEN, " ").replace(PIECES, " ");
}

function describeHit(hit: SearchHit) {
  const { product, cheapest, retailerPack } = hit;
  // hr#1568: the catalog brand is NULL on every row and chain rows disagree
  // (FRANCK vs GLORIA for the same EAN), so the brand is frequently missing
  // here. An unambiguous coffee name recovers it — the product name first,
  // then the retailer pack name. Everything else keeps its own EAN.
  const brand = product.brand?.trim() || hit.retailerBrand?.trim() ||
    recoverCoffeeBrand(product.name) || recoverCoffeeBrand(retailerPack?.name) || null;
  const brandKey = brand && !UNKNOWN_BRAND.test(fold(brand)) ? fold(brand) : null;
  const raw = product.name;
  const multiple = MULTIPACK.exec(raw) ?? MULTIPACK.exec(retailerPack?.name ?? "");
  const hasGastro = GASTRO.test(raw) || GASTRO.test(retailerPack?.name ?? "");
  const caseSeller = cheapest?.chainCode === "metro" || cheapest?.chainCode === "roto";
  const sizes = [...raw.matchAll(PACK_TOKEN)];
  const pieceToken = PIECES.exec(raw)?.[0];
  const declared = multiple
    ? packSize(multiple[2] ?? multiple[3])
    : sizes.length === 1
      ? packSize(sizes[0][0])
      : packSize(pieceToken);
  const rowSize = packSize(retailerPack?.quantity, retailerPack?.unit);
  const carton = CARTON.exec(raw) ?? (caseSeller ? CARTON.exec(retailerPack?.name ?? "") : null);
  const ratio = declared && rowSize?.unit === declared.unit ? rowSize.size / declared.size : 0;
  const rowCount = Math.round(ratio);
  const inferredCase = (caseSeller || hasGastro || carton != null) && rowCount >= 2 &&
    Math.abs(ratio - rowCount) < 0.001;
  const explicitCount = Number(multiple?.[1] ?? multiple?.[4] ?? 0);
  const wholesale = explicitCount > 1 || hasGastro || inferredCase ||
    (caseSeller && carton != null && declared != null);
  const count = explicitCount > 1 ? explicitCount : inferredCase ? rowCount : 1;

  let clean = withoutPack(raw);
  if (wholesale) clean = clean.replace(GASTRO, " ").replace(CARTON, " ");
  const groupingBrand = brandKey ? brand : null;
  let name = variantName(clean, groupingBrand);
  // Short Šafram carton names use the retail label "paprika slatka/ljuta"
  // for the plain ground spice. For other rows, an exact-EAN alias must
  // confirm any omitted descriptor.
  if (name.startsWith("paprika ") && !name.includes("mljevena")) {
    const fullName = variantName(`${clean} mljevena`, groupingBrand);
    const shortSaframCarton = wholesale && brandKey === "safram" &&
      /^paprika (?:slatka|ljuta)$/.test(name);
    if (shortSaframCarton ||
        hit.altNames?.some((alt) => variantName(withoutPack(alt), groupingBrand) === fullName)) {
      name = fullName;
    }
  }
  const baseQuantity = cheapest?.casePackSize ?? product.baseQuantity;
  const fallback = formatPackSize({
    baseQuantity, unit: product.unit, price: cheapest?.price, unitPrice: cheapest?.unitPrice,
  });
  const pack = declared ?? (sizes.length === 0 ? packSize(fallback) : null);
  const packageSize = pack && pack.size * count;
  const label = pack
    ? (count > 1 ? `${count} × ` : "") + labelForPack(pack)
    : fallback;
  const resolved = cheapest && resolveUnitPrice({
    price: cheapest.price,
    unitPrice: cheapest.unitPrice,
    unit: cheapest.unit ?? product.unit,
    baseQuantity,
    name: raw,
  });
  let unitPrice: UnitPrice | null = null;
  if (cheapest && pack && packageSize && Number.isFinite(cheapest.price) && cheapest.price > 0) {
    if (declared != null) {
      // The sellable quantity declared in the title (or explicit case)
      // also repairs mislabeled retailer numbers such as €/pack under kg.
      unitPrice = { value: cheapest.price / packageSize, unit: pack.unit };
    } else if (resolved) {
      const shown = formatUnitPrice(resolved.value, resolved.unit, {
        price: cheapest.price, productUnit: product.unit, baseQuantity,
      });
      if (shown.endsWith(`€/${pack.unit}`)) {
        unitPrice = { value: resolved.value, unit: pack.unit };
      }
    }
  }

  // Products with multiple different declarations (net/drained weight or
  // mixed units) and products with ambiguous brands retain their own EAN.
  const comparable = brandKey && name && pack && sizes.length <= 1 &&
    !(sizes.length && pieceToken) && Boolean(declared || pack.unit !== "kom");
  const key = comparable ? JSON.stringify([brandKey, fold(name), pack.unit]) : product.ean;
  return { key, name, brand, wholesale, pack: { hit, label, size: packageSize, unitPrice } };
}

function comparePacks(a: ProductPack, b: ProductPack): number {
  return (a.unitPrice?.value ?? Infinity) - (b.unitPrice?.value ?? Infinity) ||
    (a.hit.cheapest?.price ?? Infinity) - (b.hit.cheapest?.price ?? Infinity) || 0;
}

/** Preserves the rank of the first matching EAN in the caller's ordered results. */
export function groupProductHits(hits: readonly SearchHit[]): ProductGroup[] {
  const groups = new Map<string, ProductGroup>();
  for (const hit of hits) {
    const { key, name, brand, wholesale, pack } = describeHit(hit);
    let group = groups.get(key);
    if (!group) {
      group = { key, name: name || hit.product.name, brand, first: hit, retail: [], wholesale: [], sizes: [], best: null };
      groups.set(key, group);
    }
    (wholesale ? group.wholesale : group.retail).push(pack);
  }
  for (const group of groups.values()) {
    group.retail.sort(comparePacks);
    group.wholesale.sort(comparePacks);
    group.best = group.retail[0]?.unitPrice ? group.retail[0] : null;
    group.sizes = [...new Set(
      [...group.retail].sort((a, b) => (a.size ?? Infinity) - (b.size ?? Infinity))
        .flatMap((pack) => pack.label ? [pack.label] : []),
    )];
  }
  return [...groups.values()];
}
