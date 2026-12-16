#!/usr/bin/env python3
"""Stage-2 exact-EAN cart oracle (crawler#645, SCAN-CART B4·D).

Recomputes, for a pinned fixture of exact-EAN carts, the cheapest COMPLETE
store total per town directly from the published crawl archive — no service
pricing logic is imported. The test (tests/test_stage2_exact_carts.py) then
asserts the live ``POST /v2/basket/lines`` responses agree with this artifact
store-for-store, total-for-total.

Pricing rules mirror service/basket_lines.py + service/routers/v2.py:
  * effective price  eff = LEAST(COALESCE(price, special), COALESCE(special,
    price)); a row is payable only when eff > 0;
  * availability: rows with available = false are excluded, blank/null
    availability is retained (``available IS DISTINCT FROM FALSE``);
  * latest row per (store, listing) on or before the data date;
  * per (store, ean) the cheapest ordinary offer wins (conditional / loyalty
    quotes lose to an ordinary quote of the same store+ean), ties broken by
    the lowest product id;
  * line total = eff × qty, multiplied BEFORE cent rounding
    (Decimal, ROUND_HALF_UP, 0.01).

Town membership comes from cjena.store_town (the same table the live API
resolves stores from); prices, products and stores come from the ZIP so the
artifact is a true independent recomputation. Chains the published ZIP does
not carry at all (gavranovic, inovine, ...) — or chain stores/EANs absent
from the ZIP — fall back to the DB's own latest-row-per-(store, listing)
prices as of the data date, mirroring v2._offer_as_of_SQL: newest row on or
before the date wins, an unavailable latest row makes the line missing.

Usage:
  .venv/bin/python -B scripts/stage2_cart_oracle.py \
      --zip /mnt/e/cjena/archive/2026-12-11.zip \
      --out stage2-oracle.json
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import zipfile
from decimal import Decimal, ROUND_HALF_UP

PRICE_QUANT = Decimal("0.01")
DATA_DATE = dt.date(2026, 12, 11)

# Loyalty/conditional tokens (service/basket_lines.py _LOYALTY_CONDITIONAL_TOKENS).
LOYALTY_TOKENS = (
    "kartica",
    "card",
    "vjeran",
    "loyalty",
    "club",
    "coupon",
    "voucher",
    "bonus",
)

DEFAULT_DSN = os.environ.get(
    "CJENA_V2_TEST_DSN", "postgresql:///cjena_scratchdb_pilot_20261212"
)


def _fold(s: str) -> str:
    return (s or "").lower().replace("č", "c").replace("ć", "c").replace("ž", "z")


def is_conditional(sale_type) -> bool:
    folded = _fold(str(sale_type or ""))
    return any(tok in folded for tok in LOYALTY_TOKENS)


def load_carts(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    carts = data["carts"] if isinstance(data, dict) else data
    out = []
    for c in carts:
        out.append({"id": c["id"], "lines": c["lines"]})
    return out


def read_archive(zip_path: str) -> dict[str, dict]:
    """chain -> {"stores": {store_id: row}, "products": {product_id: row},
    "prices": [(store_id, product_id, row), ...]}"""
    chains: dict[str, dict] = {}
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        chain_dirs = sorted(
            {
                n.split("/")[0]
                for n in names
                if n.count("/") >= 1 and not n.endswith("/")
            }
        )
        for chain in chain_dirs:
            members = {
                f"{chain}/stores.csv": "stores",
                f"{chain}/products.csv": "products",
                f"{chain}/prices.csv": "prices",
            }
            present = {m: k for m, k in members.items() if m in names}
            if "prices" not in present.values():
                continue
            stores: dict[str, dict] = {}
            products: dict[str, dict] = {}
            prices: list[tuple[str, str, dict]] = []
            if "stores" in present.values():
                with zf.open(f"{chain}/stores.csv") as fh:
                    for row in csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8")):
                        stores[row["store_id"]] = row
            if "products" in present.values():
                with zf.open(f"{chain}/products.csv") as fh:
                    for row in csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8")):
                        products[row["product_id"]] = row
            with zf.open(f"{chain}/prices.csv") as fh:
                for row in csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8")):
                    prices.append((row["store_id"], row["product_id"], row))
            chains[chain] = {"stores": stores, "products": products, "prices": prices}
    return chains


def build_latest_index(chains: dict[str, dict], data_date: dt.date = DATA_DATE) -> dict:
    """(chain, store_id, product_id) -> latest payable price row on/before date.
    Computed once for the whole archive; compute_totals reads it per cart."""
    latest: dict[tuple[str, str, str], dict] = {}
    for chain, c in chains.items():
        best: dict[tuple[str, str], tuple[dt.date, dict]] = {}
        for sid, pid, row in c["prices"]:
            pd = str(row.get("published_date") or "").strip()
            try:
                pdate = dt.date.fromisoformat(pd) if pd else data_date
            except ValueError:
                pdate = data_date
            if pdate > data_date:
                continue
            key = (sid, pid)
            cur = best.get(key)
            if cur is None or pdate > cur[0]:
                best[key] = (pdate, row)
        for (sid, pid), (_, row) in best.items():
            # Payability and availability are applied to the SELECTED latest
            # row (Luna #645 r2: filtering unpayable rows during selection let
            # an older priced row win over a newer unpriced one, diverging
            # from v2._latest_prices' latest-row-wins semantics). An unpriced
            # or unavailable latest row makes the line missing, never falling
            # back to an older row. The archive spells it "1"/"0" (plodine)
            # and leaves it blank (kaufland); the DB import maps "1"->true,
            # "0"->false, blank->NULL.
            if eff_price(row) is None:
                continue
            avail = str(row.get("available") or "").strip().lower()
            if avail in ("false", "0"):
                continue
            latest[(chain, sid, pid)] = row
    return latest


def _f(x):
    if x is None:
        return None
    s = str(x).strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except Exception:
        return None


def eff_price(row: dict):
    regular = _f(row.get("price"))
    special = _f(row.get("special_price"))
    a = regular if regular is not None else special
    b = special if special is not None else regular
    if a is None and b is None:
        return None
    eff = min(x for x in (a, b) if x is not None)
    return eff if eff > 0 else None


def _norm_store(code: str) -> str:
    """Chain-local store identity exactly as the live API matches it:
    store_town.store_code = public.stores.code (case-insensitive, trimmed).
    A crawl store_id with a prefix (SUPER-0910) does NOT match a bare code
    (0910) — the same miss the live endpoint shows when the price rows hang
    off the prefixed store."""
    return str(code or "").strip().upper()


def _db_fill_missing(
    dsn: str,
    chains: dict[str, dict],
    town_stores: dict,
    carts: list[dict],
    data_date: dt.date = DATA_DATE,
) -> None:
    """Add DB-sourced rows for (chain, store) pairs / EANs the ZIP does not
    carry, shaped exactly like read_archive output so build_latest_index and
    compute_totals consume them unchanged. The live basket prices every
    town store from the DB regardless of ZIP coverage, so a ZIP-only oracle
    would undercount chains the crawl archive dropped (crawler#645:
    gavranovic/inovine are absent from 2026-12-11.zip entirely)."""
    import asyncio

    import asyncpg

    eans = sorted({str(line["ean"]).strip() for c in carts for line in c["lines"]})
    missing: dict[str, set[str]] = {}  # chain_code -> store_codes not in ZIP
    for store_list in town_stores.values():
        for chain_code, store_code in store_list:
            chain = chains.get(chain_code)
            if chain is None:
                missing.setdefault(chain_code, set()).add(store_code)
            elif not any(
                _norm_store(sid) == _norm_store(store_code) for sid in chain["stores"]
            ):
                missing.setdefault(chain_code, set()).add(store_code)
    if not missing:
        return

    async def _q():
        conn = await asyncpg.connect(dsn)
        try:
            for chain_code in sorted(missing):
                chain_row = await conn.fetchrow(
                    "SELECT id FROM public.chains WHERE code = $1", chain_code
                )
                if chain_row is None:
                    continue
                chain_id = chain_row["id"]
                store_codes = sorted(missing[chain_code])
                store_rows = await conn.fetch(
                    "SELECT id, code FROM public.stores"
                    " WHERE chain_id = $1 AND code = ANY($2::text[])",
                    chain_id,
                    store_codes,
                )
                prod_rows = await conn.fetch(
                    """
                    SELECT p.id AS product_id, p.ean, cp.id AS cp_id
                    FROM public.products p
                    JOIN public.chain_products cp ON cp.product_id = p.id
                    WHERE cp.chain_id = $1 AND p.ean = ANY($2::text[])
                    """,
                    chain_id,
                    eans,
                )
                if not store_rows or not prod_rows:
                    continue
                cp_ids = [r["cp_id"] for r in prod_rows]
                store_ids = [r["id"] for r in store_rows]
                price_rows = await conn.fetch(
                    """
                    SELECT DISTINCT ON (pr.store_id, pr.chain_product_id)
                           pr.store_id, pr.chain_product_id, pr.price_date,
                           pr.regular_price, pr.special_price,
                           pr.special_sale_type, pr.available
                    FROM public.prices pr
                    WHERE pr.chain_product_id = ANY($1::int[])
                      AND pr.store_id = ANY($2::int[])
                      AND pr.price_date <= $3::date
                    ORDER BY pr.store_id, pr.chain_product_id, pr.price_date DESC
                    """,
                    cp_ids,
                    store_ids,
                    data_date,
                )
                entry = chains.setdefault(
                    chain_code, {"stores": {}, "products": {}, "prices": []}
                )
                cp_by_id = {r["cp_id"]: r for r in prod_rows}
                store_by_id = {r["id"]: r for r in store_rows}
                for r in prod_rows:
                    pid = str(r["product_id"])
                    entry["products"].setdefault(pid, {"barcode": r["ean"]})
                for r in store_rows:
                    code = str(r["code"])
                    entry["stores"].setdefault(code, {"store_id": code})
                for r in price_rows:
                    st = store_by_id.get(r["store_id"])
                    cp = cp_by_id.get(r["chain_product_id"])
                    if st is None or cp is None:
                        continue
                    avail = r["available"]
                    entry["prices"].append(
                        (
                            str(st["code"]),
                            str(cp["product_id"]),
                            {
                                "price": ""
                                if r["regular_price"] is None
                                else str(r["regular_price"]),
                                "special_price": ""
                                if r["special_price"] is None
                                else str(r["special_price"]),
                                # build_latest_index drops "0"/"false"; the DB
                                # import maps "1"->true, "0"->false, blank->NULL.
                                "available": ""
                                if avail is None
                                else ("1" if avail else "0"),
                                "special_sale_type": r["special_sale_type"] or "",
                                "published_date": r["price_date"].isoformat(),
                            },
                        )
                    )
        finally:
            await conn.close()

    asyncio.run(_q())


def compute_totals(
    lines: list[dict],
    chains: dict[str, dict],
    town_stores: dict[str, list[tuple[str, str]]],
    data_date: dt.date = DATA_DATE,
) -> dict:
    """town_slug -> {"stores": {store_code: total}, "best": store_code|None,
    "best_total": float|None, "complete_count": int}"""
    # EAN -> chain-local product rows, per chain.
    ean_products: dict[str, dict[str, list[str]]] = {}  # chain -> ean -> [product_id]
    for chain, c in chains.items():
        m: dict[str, list[str]] = {}
        for pid, prow in c["products"].items():
            ean = str(prow.get("barcode") or "").strip()
            if ean:
                m.setdefault(ean, []).append(pid)
        ean_products[chain] = m

    latest = _LATEST_INDEX

    result: dict[str, dict] = {}
    for town_slug, store_list in town_stores.items():
        store_totals: dict[str, float] = {}
        for chain_code, store_code in store_list:
            chain = chains.get(chain_code)
            if chain is None:
                continue
            # Map store_code -> crawl store_id(s) in this chain.
            target_ids = [
                sid
                for sid in chain["stores"]
                if _norm_store(sid) == _norm_store(store_code)
            ]
            if not target_ids:
                continue
            # Per-line cheapest ordinary eff for this store.
            line_eff: list[Decimal] = []
            complete = True
            for line in lines:
                ean = line["ean"]
                qty = line.get("qty", 1)
                pids = ean_products.get(chain_code, {}).get(ean, [])
                best_eff = None
                best_pid = None
                for pid in pids:
                    for sid in target_ids:
                        row = latest.get((chain_code, sid, pid))
                        if row is None:
                            continue
                        if is_conditional(row.get("special_sale_type")):
                            continue  # ordinary-first
                        eff = eff_price(row)
                        if eff is None:
                            continue
                        if best_eff is None:
                            best_eff = eff
                            best_pid = pid
                        elif eff < best_eff or (
                            eff == best_eff and int(pid) < int(best_pid or 0)
                        ):
                            best_eff = eff
                            best_pid = pid
                if best_eff is None:
                    complete = False
                    break
                line_eff.append(best_eff * Decimal(qty))
            if not complete:
                continue
            total = sum(line_eff, Decimal("0")).quantize(
                PRICE_QUANT, rounding=ROUND_HALF_UP
            )
            store_totals[store_code] = float(total)
        best_store = None
        best_total = None
        if store_totals:
            best_store = min(store_totals, key=lambda k: (store_totals[k], k))
            best_total = store_totals[best_store]
        result[town_slug] = {
            "stores": store_totals,
            "best": best_store,
            "best_total": best_total,
            "complete_count": len(store_totals),
        }
    return result


# Filled by read_index()/main(); compute_totals reads it.
_LATEST_INDEX: dict = {}


def read_index(chains: dict[str, dict], data_date: dt.date = DATA_DATE) -> dict:
    global _LATEST_INDEX
    _LATEST_INDEX = build_latest_index(chains, data_date)
    return _LATEST_INDEX


def build_artifact(
    carts: list[dict],
    chains: dict[str, dict],
    town_stores: dict[str, list[tuple[str, str]]],
    towns: list[str],
    data_date: dt.date = DATA_DATE,
) -> dict:
    artifact = {
        "data_date": data_date.isoformat(),
        "towns": towns,
        "carts": {},
    }
    for cart in carts:
        per_town = {}
        for town in towns:
            totals = compute_totals(
                cart["lines"], chains, {town: town_stores[town]}, data_date
            )
            t = totals[town]
            per_town[town] = {
                "stores": t["stores"],
                "best": t["best"],
                "best_total": t["best_total"],
                "complete_count": t["complete_count"],
            }
        artifact["carts"][cart["id"]] = per_town
    return artifact


def _town_stores_from_db(
    dsn: str, towns: list[str]
) -> dict[str, list[tuple[str, str]]]:
    """store_town membership widened by the live town scope: Grad Zagreb's
    settlements (Sesvete, Lučko, Sesvetski Kraljevec, ...) share the seat's
    municipality, exactly like v2._TOWN_SETTLEMENTS_BY_SLUG."""
    import asyncpg
    import asyncio

    async def _q():
        conn = await asyncpg.connect(dsn)
        try:
            scope_rows = await conn.fetch(
                """
                WITH picked AS (SELECT * FROM cjena.towns WHERE slug = ANY($1::text[])),
                seat AS (
                    SELECT *, regexp_replace(municipality,
                        '^(Grad |Općina |Town of |Municipality of )', '', 'i')
                        AS municipality_name
                    FROM picked
                )
                SELECT member.slug AS member_slug, seat.slug AS seat_slug
                FROM seat
                JOIN cjena.towns member ON member.county = seat.county
                WHERE seat.municipality_name = seat.name AND seat.county <> ''
                  AND member.slug <> seat.slug
                  AND regexp_replace(member.municipality,
                      '^(Grad |Općina |Town of |Municipality of )', '', 'i')
                      = seat.municipality_name
                """,
                towns,
            )
            conn_scope_map = {r["member_slug"]: r["seat_slug"] for r in scope_rows}

            def _member_of(member_slug: str, towns_list: list[str], mapping: dict):
                seat = mapping.get(member_slug)
                if seat in towns_list:
                    return seat
                # The member's seat is a scope town; attribute it to the
                # requested town it was derived from (the first whose scope
                # contains it — with Grad Zagreb there is exactly one).
                for t in towns_list:
                    if (
                        member_slug in conn_scope_map
                        and conn_scope_map[member_slug] == t
                    ):
                        return t
                return None

            rows = await conn.fetch(
                """
                WITH picked AS (SELECT * FROM cjena.towns WHERE slug = ANY($1::text[])),
                seat AS (
                    SELECT *, regexp_replace(municipality,
                        '^(Grad |Općina |Town of |Municipality of )', '', 'i')
                        AS municipality_name
                    FROM picked
                ),
                scope AS (
                    SELECT id, slug FROM seat
                    UNION ALL
                    SELECT member.id, member.slug
                    FROM seat
                    JOIN cjena.towns member ON member.county = seat.county
                    WHERE seat.municipality_name = seat.name AND seat.county <> ''
                      AND member.slug <> seat.slug
                      AND regexp_replace(member.municipality,
                          '^(Grad |Općina |Town of |Municipality of )', '', 'i')
                          = seat.municipality_name
                )
                SELECT st.town_slug, c.code AS chain_code, st.store_code
                FROM cjena.store_town st
                JOIN public.chains c ON c.code = st.chain_code
                JOIN scope ON scope.slug = st.town_slug
                WHERE st.town_slug = ANY($1::text[])
                   OR st.town_slug IN (SELECT slug FROM scope)
                ORDER BY st.town_slug, c.code, st.store_code
                """,
                towns,
            )
            out: dict[str, list[tuple[str, str]]] = {t: [] for t in towns}
            for r in rows:
                # Attribute each scope town's stores to the requested town
                # that owns the scope (a settlement like Sesvete belongs to
                # Zagreb's scope; the API resolves it under the requested
                # town, so every scope town maps back to its requested town).
                scope_town = r["town_slug"]
                requested = None
                if scope_town in towns:
                    requested = scope_town
                else:
                    # A member settlement: find which requested town's scope
                    # contains it (municipality match) — re-derive cheaply.
                    requested = _member_of(scope_town, towns, conn_scope_map)
                if requested is None:
                    continue
                out[requested].append((r["chain_code"], r["store_code"]))
            return out
        finally:
            await conn.close()

    return asyncio.run(_q())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--carts", default="tests/fixtures/stage2_exact_carts.json")
    ap.add_argument("--towns", default="djakovo,zagreb,gornji-bogicevci")
    ap.add_argument("--dsn", default=DEFAULT_DSN)
    args = ap.parse_args()

    towns = [t.strip() for t in args.towns.split(",") if t.strip()]
    carts = load_carts(args.carts)
    chains = read_archive(args.zip)
    town_stores = _town_stores_from_db(args.dsn, towns)
    _db_fill_missing(args.dsn, chains, town_stores, carts)
    read_index(chains)
    artifact = build_artifact(carts, chains, town_stores, towns)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(artifact, fh, ensure_ascii=False, sort_keys=True, indent=1)
    print(f"wrote {args.out}: {len(artifact['carts'])} carts × {len(towns)} towns")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
