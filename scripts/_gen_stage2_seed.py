#!/usr/bin/env python3
"""One-off: emit a cjena_api_test seed slice for the stage-2 cart oracle test.

Replicates, from the frozen pilot DB, the exact town membership + store/chain/
product/price rows the stage-2 exact-EAN cart test needs so that
POST /v2/basket/lines reproduces the committed stage2-oracle.json (which was
computed from 2026-12-11.zip against this same pilot DB).

Scope: towns djakovo, zagreb (+ its Grad Zagreb settlement scope), and
gornji-bogicevci; the 18 fixture EANs; latest price row per (store,
chain_product) on/before 2026-12-11.
"""

import asyncio
import datetime as dt
import json
import re
from pathlib import Path

import asyncpg

PILOT = "postgresql:///cjena_scratchdb_pilot_20261212"
DATA_DATE = dt.date(2026, 12, 11)
TOWNS = ["djakovo", "zagreb", "gornji-bogicevci"]
OUT = Path("service/db/cjena_seed_stage2.sql")

FIXTURE = json.load(open("tests/fixtures/stage2_exact_carts.json", encoding="utf-8"))
CARTS = FIXTURE["carts"] if isinstance(FIXTURE, dict) else FIXTURE
EANS = sorted({str(line["ean"]).strip() for c in CARTS for line in c["lines"]})


def q(s):
    return "'" + str(s).replace("'", "''") + "'"


async def main():
    conn = await asyncpg.connect(PILOT, timeout=600)
    try:
        # Town scope: the three towns plus any settlement that shares the seat's
        # municipality+county (mirrors v2._town_settlements_sql / oracle scope).
        town_rows = await conn.fetch(
            """
            WITH picked AS (SELECT * FROM cjena.towns WHERE slug = ANY($1::text[])),
            seat AS (
                SELECT *, regexp_replace(municipality,
                    '^(Grad |Op\\u010dina |Town of |Municipality of )', '', 'i') AS mn
                FROM picked)
            SELECT t.* FROM cjena.towns t
            WHERE t.slug = ANY($1::text[])
               OR EXISTS (
                    SELECT 1 FROM seat s
                    WHERE t.county = s.county AND t.county <> ''
                      AND regexp_replace(t.municipality,
                          '^(Grad |Op\\u010dina |Town of |Municipality of )', '', 'i') = s.mn)
            """,
            TOWNS,
        )
        slugs = [r["slug"] for r in town_rows]

        st_rows = await conn.fetch(
            """
            SELECT st.town_slug, c.code AS chain_code, st.store_code,
                   st.city, st.zipcode
            FROM cjena.store_town st
            JOIN public.chains c ON c.code = st.chain_code
            WHERE st.town_slug = ANY($1::text[])
            ORDER BY st.town_slug, c.code, st.store_code
            """,
            slugs,
        )
        # stores referenced by the scoped store_town rows
        store_pairs = sorted({(r["chain_code"], r["store_code"]) for r in st_rows})
        store_rows = []
        seen_store_ids = set()
        chain_ids: dict[str, int] = {}
        for cc in sorted({r["chain_code"] for r in st_rows}):
            row = await conn.fetchrow("SELECT id FROM public.chains WHERE code=$1", cc)
            chain_ids[cc] = row["id"]
        for cc, sc in store_pairs:
            row = await conn.fetchrow(
                "SELECT id, chain_id, code, city, zipcode, lat, lon, address "
                "FROM public.stores WHERE chain_id=$1 AND code=$2",
                chain_ids[cc],
                sc,
            )
            if row and row["id"] not in seen_store_ids:
                seen_store_ids.add(row["id"])
                store_rows.append(dict(row))

        # products (fixture EANs) + chain_products per chain
        prod_rows = await conn.fetch(
            "SELECT id, ean, name, quantity, unit FROM public.products "
            "WHERE ean = ANY($1::text[]) ORDER BY id",
            EANS,
        )
        cp_rows = await conn.fetch(
            """
            SELECT cp.id AS cp_id, cp.chain_id, cp.product_id, cp.code, cp.brand,
                   cp.name, cp.category, cp.unit, cp.quantity, p.ean
            FROM public.chain_products cp
            JOIN public.products p ON p.id = cp.product_id
            WHERE p.ean = ANY($1::text[])
            ORDER BY cp.id
            """,
            EANS,
        )

        # latest price per (store, chain_product) <= DATA_DATE for fixture EANs
        price_rows = await conn.fetch(
            """
            SELECT DISTINCT ON (pr.store_id, pr.chain_product_id)
                   pr.store_id, pr.chain_product_id, pr.price_date,
                   pr.regular_price, pr.special_price, pr.special_sale_type,
                   pr.available, pr.published_date
            FROM public.prices pr
            JOIN public.chain_products cp ON cp.id = pr.chain_product_id
            JOIN public.products p ON p.id = cp.product_id
            WHERE p.ean = ANY($1::text[])
              AND pr.price_date <= $2::date
            ORDER BY pr.store_id, pr.chain_product_id, pr.price_date DESC
            """,
            EANS,
            DATA_DATE,
        )

        # Pilot query-world for kaufland Đakovo (store 1330): the owner's
        # eight-line basket test (test_api_basket_lines_produce_realdb.py)
        # runs text queries through /v2/basket/lines against this store, so
        # the store's full priced listing set must exist in the test DB.
        kp_rows = await conn.fetch(
            """
        SELECT cp.id AS cp_id, cp.chain_id, cp.product_id, cp.code, cp.brand,
               cp.name, cp.category, cp.unit, cp.quantity, p.ean
        FROM public.chain_products cp
        JOIN public.products p ON p.id = cp.product_id
        JOIN public.chains c ON c.id = cp.chain_id
        JOIN public.stores st ON st.chain_id = c.id AND st.code = '1330'
        WHERE c.code = 'kaufland'
        ORDER BY cp.id
        """
        )
        kp_store = dict(
            await conn.fetchrow(
                "SELECT id FROM public.stores WHERE chain_id = (SELECT id FROM public.chains WHERE code = 'kaufland') AND code = '1330'"
            )
        )
        kp_prices = await conn.fetch(
            """
          SELECT DISTINCT ON (pr.chain_product_id)
                 pr.store_id, pr.chain_product_id, pr.price_date,
                 pr.regular_price, pr.special_price, pr.special_sale_type,
                 pr.available, pr.published_date
          FROM public.prices pr
          WHERE pr.store_id = $1 AND pr.price_date <= $2::date
          ORDER BY pr.chain_product_id, pr.price_date DESC
          """,
            kp_store["id"],
            DATA_DATE,
        )
        # Keep only listings that actually carry a price at the Đakovo store,
        # so every seeded kaufland product has a priced chain (the search
        # tests assert each matched product has >=1 priced chain).
        kp_priced_cp = {r["chain_product_id"] for r in kp_prices}
        kp_rows = [r for r in kp_rows if r["cp_id"] in kp_priced_cp]
        # Base cjena_seed.sql inserts 15 products on a bare serial (ids 1-15
        # in file order); pilot-world EANs already present there must map to
        # those serial ids, not to offset duplicates (products_ean_key).
        base_eans = re.findall(
            r"\('([0-9]{13})'",
            Path("service/db/cjena_seed.sql").read_text(encoding="utf-8"),
        )
        base_pid = {e: i + 1 for i, e in enumerate(dict.fromkeys(base_eans))}
        kp_eans = sorted({r["ean"] for r in kp_rows if r["ean"]} - set(base_pid))
        kp_prods = await conn.fetch(
            "SELECT id, ean, name, quantity, unit FROM public.products WHERE ean = ANY($1::text[]) ORDER BY id",
            kp_eans,
        )
        kp_rows = [dict(r) for r in kp_rows]
        kp_prices = [dict(r) for r in kp_prices]
        kp_prods = [dict(r) for r in kp_prods]

        # Any store referenced by a fixture-EAN price must exist even if it is
        # not in a requested town's scope, so the prices FK is satisfied.
        extra_store_ids = sorted({r["store_id"] for r in price_rows} - seen_store_ids)
        if extra_store_ids:
            for row in await conn.fetch(
                "SELECT id, chain_id, code, city, zipcode, lat, lon, address "
                "FROM public.stores WHERE id = ANY($1::int[]) ORDER BY id",
                extra_store_ids,
            ):
                store_rows.append(dict(row))
                seen_store_ids.add(row["id"])

        # Chains must cover every store we insert (town scope + price refs).
        all_chain_ids = sorted(
            {r["chain_id"] for r in store_rows} | {r["chain_id"] for r in cp_rows}
        )
        for row in await conn.fetch(
            "SELECT id, code FROM public.chains WHERE id = ANY($1::int[]) ORDER BY id",
            all_chain_ids,
        ):
            chain_ids.setdefault(row["code"], row["id"])

        # Offset every entity id out of the base cjena_seed.sql serial range
        # (chains 1-6, ~60 stores, ~15 products) so the two seeds coexist in
        # one CI database without PK collisions.
        OFF = 100000
        for k in chain_ids:
            chain_ids[k] += OFF
        store_rows = [dict(r) for r in store_rows]
        prod_rows = [dict(r) for r in prod_rows]
        cp_rows = [dict(r) for r in cp_rows]
        price_rows = [dict(r) for r in price_rows]
        for r in store_rows:
            r["id"] += OFF
            r["chain_id"] += OFF
        for r in prod_rows:
            r["id"] += OFF
        for r in cp_rows:
            r["cp_id"] += OFF
            r["chain_id"] += OFF
            r["product_id"] += OFF
        for r in price_rows:
            r["store_id"] += OFF
            r["chain_product_id"] += OFF
        for r in kp_rows:
            r["cp_id"] += OFF
            r["chain_id"] += OFF
            r["product_id"] += OFF
        for r in kp_prices:
            r["store_id"] += OFF
            r["chain_product_id"] += OFF
        for r in kp_prods:
            r["id"] += OFF

        # GET /v2/chains lists every public.chains row and #763 requires every
        # listed chain to carry a latest_price_date (GREATEST(newest folded
        # fold_run, newest price)). The base seed folds only its 6 chains; the
        # pilot store scope covers the rest. Insert the full grocery scope so
        # no listed chain is left undated, and fold every chain at the data
        # date below so each carries a date.
        import sys as _sys
        from pathlib import Path as _P

        _sys.path.insert(0, str(_P(__file__).resolve().parent.parent))
        from service.grocery_scope import load_grocery_scope

        grocery_codes = load_grocery_scope()
        grocery_rows = await conn.fetch(
            "SELECT code, id FROM public.chains WHERE code = ANY($1::text[])",
            grocery_codes,
        )
        for row in grocery_rows:
            chain_ids.setdefault(row["code"], row["id"])

        chain_codes = sorted(chain_ids, key=lambda c: chain_ids[c])

        lines = []
        lines.append("-- Stage-2 exact-EAN cart oracle seed slice (crawler#645).")
        lines.append("-- Generated from the frozen pilot DB; mirrors the town scope +")
        lines.append(
            "-- store membership + fixture-EAN prices behind stage2-oracle.json."
        )
        lines.append("BEGIN;")

        # The base cjena_seed.sql (loaded first in CI) created the shared chain
        # codes with low serial ids. Suffix those codes, insert the offset
        # chains, re-point every referencing row (stores, chain_stats,
        # chain_products, price_spans) at the offset ids, then drop the
        # suffixed rows so each code maps to exactly one chain id.
        repoint_vals = ", ".join(f"({q(cc)}, {chain_ids[cc]})" for cc in chain_codes)
        code_list = ", ".join(q(cc) for cc in chain_codes)
        lines.append(
            "UPDATE public.chains SET code = code || '-stage2-base' "
            "WHERE id < 100000 AND code IN (" + code_list + ");"
        )
        lines.append("INSERT INTO public.chains (id, code, category) VALUES")
        lines.append(
            ",\n".join(f"({chain_ids[cc]}, {q(cc)}, NULL)" for cc in chain_codes)
            + " ON CONFLICT (code) DO NOTHING;"
        )
        lines.append(
            "UPDATE public.stores SET chain_id = m.new_id "
            "FROM (VALUES " + repoint_vals + ") AS m(code, new_id) "
            "JOIN public.chains c ON c.code = m.code || '-stage2-base' "
            "WHERE public.stores.chain_id = c.id;"
        )
        lines.append(
            "UPDATE public.chain_stats SET chain_id = m.new_id "
            "FROM (VALUES " + repoint_vals + ") AS m(code, new_id) "
            "JOIN public.chains c ON c.code = m.code || '-stage2-base' "
            "WHERE public.chain_stats.chain_id = c.id;"
        )
        lines.append(
            "UPDATE public.chain_products SET chain_id = m.new_id "
            "FROM (VALUES " + repoint_vals + ") AS m(code, new_id) "
            "JOIN public.chains c ON c.code = m.code || '-stage2-base' "
            "WHERE public.chain_products.chain_id = c.id;"
        )
        lines.append(
            "UPDATE cjena.price_spans SET chain_id = m.new_id "
            "FROM (VALUES " + repoint_vals + ") AS m(code, new_id) "
            "JOIN public.chains c ON c.code = m.code || '-stage2-base' "
            "WHERE cjena.price_spans.chain_id = c.id;"
        )
        for tbl in (
            "cjena.fold_runs",
            "cjena.chain_daily",
            "cjena.chain_weekly",
            "cjena.chain_latest_price",
            "cjena.ingest_runs",
        ):
            lines.append(
                f"UPDATE {tbl} SET chain_id = m.new_id "
                "FROM (VALUES " + repoint_vals + ") AS m(code, new_id) "
                "JOIN public.chains c ON c.code = m.code || '-stage2-base' "
                f"WHERE {tbl}.chain_id = c.id;"
            )
        lines.append("DELETE FROM public.chains WHERE code LIKE '%-stage2-base';")
        lines.append(
            "SELECT setval(pg_get_serial_sequence('public.chains', 'id'), "
            "coalesce(max(id), 1)) FROM public.chains;"
        )

        # towns
        lines.append(
            "INSERT INTO cjena.towns (slug, name, municipality, county, lat, lon, source) VALUES"
        )
        vals = []
        for r in town_rows:
            vals.append(
                f"({q(r['slug'])}, {q(r['name'])}, {q(r['municipality'])}, "
                f"{q(r['county'])}, {r['lat'] if r['lat'] is not None else 'NULL'}, "
                f"{r['lon'] if r['lon'] is not None else 'NULL'}, 'stage2-seed')"
            )
        lines.append(",\n".join(vals) + " ON CONFLICT (slug) DO NOTHING;")

        # stores
        lines.append(
            "INSERT INTO public.stores (id, chain_id, code, city, zipcode, lat, lon, address) VALUES"
        )
        vals = []
        for r in store_rows:
            vals.append(
                f"({r['id']}, {r['chain_id']}, {q(r['code'])}, {q(r['city'])}, {q(r['zipcode'])}, "
                f"{r['lat'] if r['lat'] is not None else 'NULL'}, "
                f"{r['lon'] if r['lon'] is not None else 'NULL'}, {q(r['address'] or '')})"
            )
        lines.append(",\n".join(vals) + " ON CONFLICT (id) DO NOTHING;")

        # products
        lines.append(
            "INSERT INTO public.products (id, ean, name, quantity, unit) VALUES"
        )
        lines.append(
            ",\n".join(
                f"({r['id']}, {q(r['ean'])}, {q(r['name'] or '')}, "
                f"{r['quantity'] if r['quantity'] is not None else 'NULL'}, "
                f"{q('kom')})"
                for r in prod_rows
            )
            + " ON CONFLICT (ean) DO NOTHING;"
        )
        # products keep their pilot ids (explicit insert above)
        pid_map = {r["ean"]: r["id"] for r in prod_rows}

        # chain_products
        lines.append(
            "INSERT INTO public.chain_products (id, chain_id, product_id, code, brand, name, "
            "category, unit, quantity) VALUES"
        )
        vals = []
        for r in cp_rows:
            pid = pid_map[r["ean"]]
            vals.append(
                f"({r['cp_id']}, {r['chain_id']}, {pid}, {q(r['code'])}, {q(r['brand'] or '')}, "
                f"{q(r['name'])}, {q(r['category'] or '')}, {q(r['unit'] or '')}, "
                f"{q(r['quantity'] or '')})"
            )
        lines.append(",\n".join(vals) + " ON CONFLICT (id) DO NOTHING;")
        # cp ids are the explicit pilot ids inserted above
        cp_map = {(r["chain_id"], pid_map[r["ean"]]): r["cp_id"] for r in cp_rows}

        # prices
        lines.append(
            "INSERT INTO public.prices (chain_product_id, store_id, price_date, "
            "regular_price, special_price, special_sale_type, available, published_date) VALUES"
        )
        vals = []
        seen_price_keys = set()
        fixture_price_keys = set()
        for r in price_rows:
            cpid = cp_map.get((r["chain_product_id"], None))
            # resolve chain_product -> chain_id via cp_rows
            cp = next((c for c in cp_rows if c["cp_id"] == r["chain_product_id"]), None)
            if cp is None:
                continue
            cpid = cp_map[(cp["chain_id"], pid_map[cp["ean"]])]
            pkey = (cpid, r["store_id"], r["price_date"])
            if pkey in seen_price_keys:
                continue
            seen_price_keys.add(pkey)
            fixture_price_keys.add(pkey)
            vals.append(
                f"({cpid}, {r['store_id']}, {q(r['price_date'])}, "
                f"{r['regular_price'] if r['regular_price'] is not None else 'NULL'}, "
                f"{r['special_price'] if r['special_price'] is not None else 'NULL'}, "
                f"{q(r['special_sale_type'] or '')}, "
                f"{'NULL' if r['available'] is None else ('TRUE' if r['available'] else 'FALSE')}, "
                f"{q(r['published_date'] or r['price_date'])})"
            )
        lines.append(",\n".join(vals) + ";")

        # Pilot query-world listings for kaufland Đakovo (store 1330): the
        # eight-line basket test queries this store's full priced world.
        kp_pid_map = {e: pid for e, pid in base_pid.items()}
        kp_pid_map.update({r["ean"]: r["id"] for r in kp_prods})

        lines.append(
            "INSERT INTO public.products (id, ean, name, quantity, unit) VALUES"
        )
        lines.append(
            ",\n".join(
                f"({r['id']}, {q(r['ean'])}, {q(r['name'] or '')}, "
                f"{r['quantity'] if r['quantity'] is not None else 'NULL'}, "
                f"{q(r['unit'] or 'kom')})"
                for r in kp_prods
            )
            + " ON CONFLICT (id) DO NOTHING;"
        )

        lines.append(
            "INSERT INTO public.chain_products (id, chain_id, product_id, code, brand, name, "
            "category, unit, quantity) VALUES"
        )
        vals = []
        for r in kp_rows:
            if r["ean"] is None:
                continue
            pid = kp_pid_map.get(r["ean"])
            if pid is None:
                continue
            vals.append(
                f"({r['cp_id']}, {r['chain_id']}, {pid}, {q(r['code'])}, {q(r['brand'] or '')}, "
                f"{q(r['name'])}, {q(r['category'] or '')}, {q(r['unit'] or '')}, "
                f"{q(r['quantity'] or '')})"
            )
        lines.append(",\n".join(vals) + " ON CONFLICT (id) DO NOTHING;")

        lines.append(
            "INSERT INTO public.prices (chain_product_id, store_id, price_date, "
            "regular_price, special_price, special_sale_type, available, published_date) VALUES"
        )
        vals = []
        for r in kp_prices:
            if (
                r["chain_product_id"],
                r["store_id"],
                r["price_date"],
            ) in fixture_price_keys:
                continue
            vals.append(
                f"({r['chain_product_id']}, {r['store_id']}, {q(r['price_date'])}, "
                f"{r['regular_price'] if r['regular_price'] is not None else 'NULL'}, "
                f"{r['special_price'] if r['special_price'] is not None else 'NULL'}, "
                f"{q(r['special_sale_type'] or '')}, "
                f"{'NULL' if r['available'] is None else ('TRUE' if r['available'] else 'FALSE')}, "
                f"{q(r['published_date'] or r['price_date'])})"
            )
        lines.append(",\n".join(vals) + ";")

        # Keep sequences ahead of the explicit ids so later inserts don't clash.
        for tbl in ("chains", "products", "stores", "chain_products"):
            lines.append(
                f"SELECT setval(pg_get_serial_sequence('public.{tbl}', 'id'), "
                f"coalesce(max(id), 1)) FROM public.{tbl};"
            )

        # Rebuild the #180 projection the basket reads from (this DB vintage has
        # no statement triggers on public.prices), latest row per (listing,
        # store); regular_price is NOT NULL so special-only rows borrow special.
        lines.append(
            """
INSERT INTO cjena.current_store_prices (
    store_id, chain_product_id, product_id, chain_id, price_date,
    regular_price, special_price, unit_price, best_price_30,
    anchor_price, anchor_price_date, special_sale_type, available
)
SELECT latest.store_id, latest.chain_product_id, cp.product_id, cp.chain_id,
       latest.price_date, COALESCE(latest.regular_price, latest.special_price),
       latest.special_price,
                latest.unit_price, latest.best_price_30, latest.anchor_price,
       latest.anchor_price_date, latest.special_sale_type, latest.available
FROM (
    SELECT DISTINCT ON (p.chain_product_id, p.store_id) p.*
    FROM public.prices p
    WHERE COALESCE(p.regular_price, p.special_price) IS NOT NULL
    ORDER BY p.chain_product_id DESC, p.store_id DESC, p.price_date DESC
) latest
JOIN public.chain_products cp ON cp.id = latest.chain_product_id
ON CONFLICT (store_id, chain_product_id) DO NOTHING;"""
        )
        # The basket reads cjena.current_store_prices; without the migration's
        # covering indexes these lookups seq-scan and blow the 2s statement
        # timeout. Create them if the vintage lacks them.
        lines.append(
            "CREATE INDEX IF NOT EXISTS current_store_prices_product_store_idx "
            "ON cjena.current_store_prices (product_id, store_id) "
            "INCLUDE (eff_price, chain_id, price_date);"
        )
        lines.append(
            "CREATE INDEX IF NOT EXISTS current_store_prices_listing_store_idx "
            "ON cjena.current_store_prices (chain_product_id, store_id);"
        )

        # store_town
        lines.append(
            "INSERT INTO cjena.store_town (store_key, chain_code, store_code, city, "
            "zipcode, town_slug, town_name, method, confidence) VALUES"
        )
        vals = []
        for r in st_rows:
            key = f"{r['chain_code']}:{r['store_code']}"
            tname = next(
                (t["name"] for t in town_rows if t["slug"] == r["town_slug"]), ""
            )
            vals.append(
                f"({q(key)}, {q(r['chain_code'])}, {q(r['store_code'])}, "
                f"{q(r['city'] or '')}, {q(r['zipcode'] or '')}, {q(r['town_slug'])}, "
                f"{q(tname)}, 'manual', 1.0)"
            )
        lines.append(",\n".join(vals) + " ON CONFLICT (store_key) DO NOTHING;")

        # The base seed folds every chain at 2026-12-06, but this stage-2 slice
        # carries prices up to DATA_DATE (2026-12-11). GET /v2/freshness reports
        # GREATEST(newest folded day, newest price day) per chain, and the
        # shared-summary fixture upserts chain_latest_price to the max price
        # date, so a folded chain would report DATA_DATE while fold_runs still
        # says 2026-12-06 (test_freshness_from_fold_runs). Align the folded days
        # with the prices this seed actually carries.
        lines.append(
            "UPDATE cjena.fold_runs SET price_date = "
            f"DATE '{DATA_DATE.isoformat()}' WHERE verdict = 'folded';"
        )
        # Fold every grocery-scope chain at the data date so each listed chain
        # carries a latest_price_date (#763); the base seed folds only its 6.
        # fold_runs PK is (chain_id, price_date): drop any older folded row for
        # the chain, then insert the data-date fold.
        lines.append(
            "DELETE FROM cjena.fold_runs WHERE verdict = 'folded' AND chain_id IN ("
            + ", ".join(str(chain_ids[cc]) for cc in chain_codes)
            + ");"
        )
        lines.append(
            "INSERT INTO cjena.fold_runs (chain_id, price_date, verdict, gate_reason) "
            "SELECT c.id, "
            f"DATE '{DATA_DATE.isoformat()}', 'folded', NULL "
            "FROM public.chains c WHERE c.code = ANY(ARRAY["
            + ", ".join(q(cc) for cc in chain_codes)
            + "]::text[]);"
        )

        lines.append("COMMIT;")
        OUT.write_text("\n".join(lines), encoding="utf-8")
        print(
            f"wrote {OUT}: {len(town_rows)} towns, {len(st_rows)} store_town, "
            f"{len(store_rows)} stores, {len(cp_rows)} chain_products, "
            f"{len(price_rows)} prices"
        )
    finally:
        await conn.close()


asyncio.run(main())
