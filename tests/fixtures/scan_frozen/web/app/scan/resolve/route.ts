// Only the JSON response factory is needed in the offline replay.
const NextResponse = Response;
import { eanIdentity, getBasketPrices, getFreshness, getProductDetail } from "@/lib/api";
import { isKnownChainCode, isValidGtin } from "@/lib/product-id";
import type { ScanOffer, ScanOffers } from "@/lib/scan-prices";

// GET /scan/resolve?ean=<digits>[&town=<slug>] resolves the canonical product
// and, in store mode, its dated offers from the existing one-item basket.
// The browser matches the selected branch locally.
// Validation mirrors the product page's own id grammar
// (/proizvod/<slug>-<ean>); retail scans are 8–14 digits, anything else ->
// 400. hr#1784 (SCAN S3): 6–7 digits are not retail GTINs (400, no lookup);
// a 14-digit GTIN-14 is a wholesale case code (found:false, reason
// "case_code"); the client forwards the detector `format` so an 8-digit
// UPC-E is distinguished from a genuine EAN-8.
//
// Issue #183 (2): the v2 price API is EAN-13-keyed (13 digits), but the
// scanner accepts UPC-A (12 digits) and UPC-E (8 digits) — sent unpadded
// they always miss. Normalize AT THIS DATA BOUNDARY before the lookup:
//   - a UPC-A is an EAN-13 with a leading 0 -> pad to 13 digits;
//   - a UPC-E is expanded to its 12-digit UPC-A (GS1 zero-suppression
//     rules, validated by the shared check digit), then padded the same
//     way. A genuine EAN-8 is looked up raw FIRST; UPC-E expansion is only
//     attempted for an explicit upc_e format (tried before the raw form,
//     Luna PR #1795).
// Issue #1364 (RC7-T8): before ANY API call, an 8-13 digit code must be a
// real GTIN, validated with the shared isValidGtin (lib/product-id.ts);
// all-zero codes are degenerate. Codes that fail answer {found:false, ean}
// without an API call (RC7-T4 is the server-side belt for the same policy).
// Candidates are tried in order; the first hit wins and the code that hit
// is returned, so the client redirects to the canonical product page.

// GTIN-12/UPC-A check digit: mod-10 with weights 3,1,3,1,… over the first
// 11 digits. The same check digit is carried by a UPC-A and its UPC-E form.
function gtin12CheckDigit(first11: string): number {
  let sum = 0;
  for (let i = 0; i < 11; i++) {
    sum += Number(first11[i]) * (i % 2 === 0 ? 3 : 1);
  }
  return (10 - (sum % 10)) % 10;
}

// Best-effort UPC-E (8 digits) -> EAN-13 (13 digits) expansion. The rule is
// selected by the 7th digit (index 6) per the GS1 zero-suppression rules;
// the expansion is accepted only when its check digit validates. Returns
// null for anything unexpected (issue #183 marks UPC-E expansion as
// best-effort; the caller falls back to the raw 8-digit lookup).
// hr#1784 (SCAN S3): for selector 0–2 the rule digit d[6] is placed
// immediately after e1e2e3, followed by four zeros and e4e5e6 (the old
// "e1e2e3|00000|e4e5e6" dropped d[6] and mis-expanded 01234514).
function upceToEan13(code8: string): string | null {
  const d = code8;
  let upca11: string;
  switch (d[6]) {
    case "0":
    case "1":
    case "2":
      // e1 e2 e3 | d[6] | 0000 | e4 e5 e6
      upca11 = d.slice(0, 3) + d[6] + "0000" + d.slice(3, 6);
      break;
    case "3":
      // e1 e2 e3 e4 | 00000 | e5 e6
      upca11 = d.slice(0, 4) + "00000" + d.slice(4, 6);
      break;
    case "4":
      // e1 e2 e3 e4 e5 | 00000 | e6
      upca11 = d.slice(0, 5) + "00000" + d.slice(5, 6);
      break;
    case "5":
    case "6":
    case "7":
    case "8":
    case "9":
      // e1..e6 | 0000 | e7
      upca11 = d.slice(0, 6) + "0000" + d.slice(6, 7);
      break;
    default:
      return null;
  }
  const check = gtin12CheckDigit(upca11);
  if (check !== Number(d[7])) return null; // check digit does not validate
  return "0" + upca11 + String(check);
}

// #1364 (RC7-T8): the GTIN gate — decide the API candidates BEFORE any API
// call. A scanned 8-14 digit code must be a real GTIN:
//   - an all-zero code is degenerate (the API has a 0000000000000 row, but
//     it can never be a real product);
//   - a 12-digit UPC-A is validated in its padded EAN-13 form (a UPC-A and
//     its padded form carry the SAME check digit, so the raw form is valid
//     exactly when the padded one is);
//   - an 8-digit code is expanded as UPC-E FIRST (Astra blocker: validating
//     the raw UPC-E before expansion rejected supported scans); the
//     expansion carries its own validated check digit, and a degenerate
//     all-zero expansion is rejected. When no expansion applies, the raw
//     code is validated as a possible genuine EAN-8 (#183: keyed as-is);
//   - 13/14-digit GTINs validate directly; 9/10/11-digit codes are not
//     canonical GTIN lengths (lib/product-id.ts) and fail.
// Codes with no valid candidate answer the existing {found:false, ean}
// shape WITHOUT an API call. Returns null when the code is not a real GTIN.
// hr#1784 (SCAN S3): an 8-digit code is a genuine EAN-8 FIRST (raw lookup);
// UPC-E expansion is attempted ONLY for an explicit `upc_e` detector format
// (tried before the raw form), per Luna PR #1795. A valid EAN-8 wins before expansion. 14-digit
// codes are wholesale case codes (GTIN-14) and never resolve to a retail
// product. 6-7 digit codes are rejected by the caller with 400.
function scanCandidates(ean: string, format: string | null): string[] | null {
  if (/^0+$/.test(ean)) return null; // degenerate all-zero
  if (ean.length === 12) {
    return isValidGtin("0" + ean) ? ["0" + ean, ean] : null;
  }
  if (ean.length === 8) {
    const candidates: string[] = [];
    // Luna PR #1795 r2: ONLY the explicit upc_e detector format is the
    // expansion hint, tried FIRST — the same digits are also a valid EAN-8
    // and a raw-first or leading-0/1 heuristic could resolve to the wrong
    // product. Any other format value (or none) keeps raw-first (#183).
    if (format === "upc_e") {
      const expanded = upceToEan13(ean);
      if (expanded != null && !/^0+$/.test(expanded)) candidates.push(expanded);
    }
    // EAN-8 keyed as-is (#183).
    if (isValidGtin(ean) && !candidates.includes(ean)) candidates.push(ean);
    return candidates.length ? candidates : null;
  }
  return isValidGtin(ean) ? [ean] : null;
}

// hr#1787 (SCAN S7): GS1 Restricted Circulation Number detection, mirroring
// fork/common/barcodes.py _is_restricted. Restricted codes are chain-scoped
// (own-brand / in-store), so they never match a global product by raw digits.
function isRestrictedOwnBrand(ean: string): boolean {
  const n = ean.length;
  if (n <= 8) {
    const z = ean.padStart(8, "0");
    return z[0] === "0" || z[0] === "2";
  }
  if (n <= 13) {
    const p = ean.padStart(13, "0").slice(0, 2);
    return p === "02" || p === "04" || (p >= "20" && p <= "29");
  }
  const p = ean.padStart(14, "0").slice(1, 3);
  return p === "02" || p === "04" || (p >= "20" && p <= "29");
}

export async function GET(request: Request) {
  const { searchParams } = new URL(request.url);
  const ean = (searchParams.get("ean") ?? "").trim();
  const town = searchParams.get("town");
  // hr#1784 (SCAN S3): the client forwards the detector's symbology so an
  // 8-digit UPC-E can be told from a genuine EAN-8. Absent for manual entry.
  const format = searchParams.get("format");
  // hr#1787 (SCAN S7): the picked shop's chain, for chain-scoped restricted
  // codes. Only registered chains are accepted.
  const chain = searchParams.get("chain");
  if (chain != null && !isKnownChainCode(chain)) {
    return NextResponse.json({ error: "neispravan_lanac" }, { status: 400 });
  }

  if (!/^\d{6,14}$/.test(ean)) {
    return NextResponse.json(
      { error: "neispravan_ean", detail: "EAN mora imati 8 do 14 cifara." },
      { status: 400 },
    );
  }

  // hr#1784: 6-7 digits are not retail GTIN lengths — reject without lookup.
  if (ean.length < 8) {
    return NextResponse.json(
      { error: "neispravan_ean", detail: "EAN mora imati 8 do 14 cifara." },
      { status: 400 },
    );
  }

  // hr#1784: a 14-digit GTIN-14 is a wholesale case code, not a retail
  // product — answer the miss reason without an API call. Luna PR #1795 r5:
  // only a VALID GTIN-14 (check digit) gets the case-code answer; an invalid
  // 14-digit code falls through to the shared GTIN gate below.
  if (ean.length === 14) {
    if (isValidGtin(ean)) {
      return NextResponse.json({ found: false, ean, reason: "case_code" });
    }
  }

  if (town != null && (town.length > 64 || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(town))) {
    return NextResponse.json({ error: "neispravan_grad" }, { status: 400 });
  }

  // hr#1787 (SCAN S7): a 13-digit label in the weighed number-system range
  // (21-29) is sold by weight — never a fixed-price product. Answer without
  // any API call.
  if (ean.length === 13 && isValidGtin(ean) && ean[0] === "2" && ean[1] >= "1" && ean[1] <= "9") {
    return NextResponse.json({ found: false, ean, reason: "weighed" });
  }

  // #1364 (RC7-T8): validate BEFORE any API call — an 8-13 digit code that
  // is not a real GTIN (after UPC-E expansion) or is all-zero returns the
  // existing found:false shape without touching the API. #183/#1784: an
  // 8-digit code is a genuine EAN-8 first; UPC-E expansion only for an
  // explicit upc_e format (Luna PR #1795).
  const gated = scanCandidates(ean, format);
  if (gated == null) {
    return NextResponse.json({ found: false, ean });
  }
  // hr#1787 (SCAN S7): classify by the form that will actually be looked up
  // (the first candidate). An explicit UPC-E expansion yields a 13-digit
  // UPC-A that is NOT an own-brand code, so expansion still precedes
  // classification. A restricted code with a picked chain tries ONLY
  // `<chain>:<code>`; without a chain it answers own_brand — the raw digits
  // can match an unrelated global product.
  const canonical = gated[0]!;
  const restricted = isRestrictedOwnBrand(canonical);
  const candidates = restricted
    ? (chain != null ? [`${chain}:${ean}`] : [])
    : gated;
  if (candidates.length === 0) {
    return NextResponse.json({ found: false, ean, reason: "own_brand" });
  }

  // Resolve identity before fetching prices for the matched EAN.
  // hr#1788 (SCAN S8): with a town the lookup is TOWN-SCOPED — the town goes
  // independently of any shop pick. skipHistory: the 30-day town low is a
  // secondary concern; the basket/chain answer is the whole contract
  // (hr#1783), and the history round-trip is exactly what stage 1 hides.
  let detail = null;
  let matchedEan = ean;
  for (const candidate of candidates) {
    const d =
      town != null
        ? await getProductDetail(candidate, town, { skipHistory: true })
        : await getProductDetail(candidate);
    if (d != null) {
      detail = d;
      matchedEan = candidate;
      break;
    }
  }
  // #323: since #208 an API outage no longer yields a null detail — for any
  // product the fixture dataset does not cover, getProductDetail returns a
  // TRUTHY minimal detail with `error` set (ProductDetail.error, lib/types.ts;
  // lib/api.ts #177/#208 minimal-honest-detail shape). The old
  // `detail == null` outage check below was therefore dead code in
  // production: a failed lookup fell into the "found" branch and the client
  // redirected to a /proizvod error page instead of showing an outage.
  // Detect BOTH outage shapes and answer 503 (the /scan client, BarcodeScan
  // res.status === 503, already renders the outage/retry phase for it).
  // Wording is the route's own existing outage copy — no new strings.
  function outageResponse() {
    return NextResponse.json(
      {
        error: "veza_nedostupna",
        detail:
          "Veza s API-jem cijena nije uspostavljena — nije moguće potvrditi postoji li ovaj EAN.",
      },
      { status: 503 },
    );
  }

  // #323 shape 1 (#208): a truthy detail carrying `error` IS the outage —
  // the API was unreachable for this product; nothing was found.
  if (detail != null && (detail.error != null || (town != null && detail.mockMode))) {
    return outageResponse();
  }
  if (detail == null) {
    // Codex review (PR #110, P2): a null can mean TWO different things —
    // the API answered "no such product" (ApiNotFound, honest), or the API
    // is down and the EAN is not in the fixture set (fixtureProductDetail
    // returns null on an outage). Do not report an outage as "absent":
    // getFreshness().mockMode is the boundary's own loud flag — true while
    // ANY function serves fixtures, i.e. the lookup may have failed.
    // #323 shape 2 (pre-#208 / fixture-null outage): still handled here.
    const freshness = await getFreshness();
    if (freshness.mockMode) {
      return outageResponse();
    }
    // Not found: report the code as scanned, not the padded variant. hr#1787
    // (SCAN S7): a chain-scoped restricted miss is own_brand; an ordinary GTIN
    // miss is unknown.
    const reason = restricted ? "own_brand" : "unknown";
    return NextResponse.json({ found: false, ean, reason });
  }
  // Found: return the code that hit (the padded/expanded EAN-13 when the
  // raw scan was UPC-A/UPC-E) so /proizvod/<slug>-<ean> is canonical.
  const product = {
    found: true,
    ean: matchedEan,
    slug: detail.product.slug,
    ...(detail.product.name != null ? { name: detail.product.name } : {}),
  };
  if (town == null) return NextResponse.json(product);

  // hr#1783 (SCAN S2): the price answer no longer waits for history — the
  // basket is the whole contract here. The 30-day town history is a
  // secondary same-origin request (/scan/history) that FoundPanel makes
  // AFTER mounting, so the price renders immediately.
  const basket = await getBasketPrices(town, [{ ean: matchedEan, qty: 1 }]);
  if (basket.mockMode || basket.error) return outageResponse();

  // A chain can sell both codes. A missing published low stays missing.
  const offerKey = (chain: string, alias?: string) =>
    JSON.stringify([chain, alias ?? matchedEan]);
  const publishedLows = new Map<string, number>();
  for (const chain of detail.perChain ?? []) {
    const low = chain.akcija?.best_price_30;
    const key = offerKey(chain.chainCode, chain.alias_ean);
    if (low != null && Number.isFinite(low) && !publishedLows.has(key)) {
      publishedLows.set(key, low);
    }
  }

  const rows = basket.rows.flatMap((row): ScanOffer[] => {
    // hr#1784: match the basket cell by NORMALISED identity — a padded
    // UPC-A and its stripped form are the same product, so "0038000001086"
    // and "038000001086" share the offer row.
    const cell = row.cells.find((c) => eanIdentity(c.ean) === eanIdentity(matchedEan));
    const price = cell?.price;
    if (price == null || !Number.isFinite(price) || row.latestDate == null) return [];
    const low = publishedLows.get(offerKey(row.chainCode, cell?.alias_ean));
    return [{
      id: row.store.id,
      // hr#1789 (SCAN S10): the offering store's key, explicit so the scan
      // oracle pins this row to one archive row (price, date, store).
      storeId: row.store.id,
      ...(cell?.alias_ean ? { alias_ean: cell.alias_ean } : {}),
      chainCode: row.chainCode,
      name: row.store.name,
      price,
      date: row.latestDate,
      // hr#1422: unit price from the same basket cell.
      unitPrice: cell?.unitPrice ?? null,
      // hr#1788: preserve the wire provenance — map ONLY the keys the row
      // carries (older APIs leave them undefined; never fabricate).
      ...(row.offerScope != null ? { offerScope: row.offerScope } : {}),
      ...(row.distanceKm != null ? { distanceKm: row.distanceKm } : {}),
      ...(row.store.townName != null ? { townName: row.store.townName } : {}),
      ...(low != null ? { publishedLow: low } : {}),
    }];
  });
  // hr#1788 edge: empty offers preserve product identity AND show the
  // nearest available fallback — the town-scoped perChain rows (provenance
  // included) when the basket priced nothing for this EAN.
  if (rows.length === 0) {
    for (const chain of detail.perChain ?? []) {
      // Luna FIX 2 on PR #1808: only DATED fallback rows are offers — an
      // undated perChain minimum renders as factual without a date, so it
      // stays out; when nothing qualifies the panel shows the unavailable
      // state (empty rows), never an undated price.
      if (!Number.isFinite(chain.min) || chain.latestDate == null) continue;
      const low = publishedLows.get(offerKey(chain.chainCode, chain.alias_ean));
      rows.push({
        id: chain.alias_ean ? `chain:${chain.chainCode}:${chain.alias_ean}` : `chain:${chain.chainCode}`,
        ...(chain.alias_ean ? { alias_ean: chain.alias_ean } : {}),
        chainCode: chain.chainCode,
        // hr#1788 Luna FIX 3: the chain's DISPLAY name from the detail data;
        // absent when the API served none — never the raw chainCode.
        ...(chain.chainName != null && chain.chainName !== "" ? { name: chain.chainName } : {}),
        price: chain.min,
        date: chain.latestDate,
        unitPrice: chain.unitPriceAtMin ?? null,
        ...(chain.offerScope != null ? { offerScope: chain.offerScope } : {}),
        ...(chain.distanceKm != null ? { distanceKm: chain.distanceKm } : {}),
        ...(chain.townName != null ? { townName: chain.townName } : {}),
        ...(low != null ? { publishedLow: low } : {}),
      });
    }
  }
  const offers: ScanOffers = { source: basket.radius?.storeSource ?? null, rows };
  return NextResponse.json({ ...product, offers });
}
