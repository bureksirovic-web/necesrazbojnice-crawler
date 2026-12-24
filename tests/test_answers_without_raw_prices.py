"""Answers without the raw price table: current prices + spans only.

Seed (public.prices EMPTY unless a test says otherwise):
chains 1 fresh / 2 boundary / 3 no chain_latest_price row, two shops each
for chains 1-2. current_store_prices.price_date is the day of the last
CHANGE; chain_latest_price.latest_price is the chain's last import.
Asked day D = 2026-12-10; chain 1 last imported 2026-12-09.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import pathlib
import re
from decimal import Decimal
from unittest.mock import patch

import asyncpg
import pytest

import service.routers.v2 as v2
from service.db.psql import PostgresDatabase
from service.db.ro import ReadOnlyDatabase
from tests._db_provision import (
    _pg,
    deprovision,
    provision_scratch,
    reload_cjena_schema,
)

D = dt.date(2026, 12, 10)
LATEST_1 = dt.date(2026, 12, 9)
LATEST_2_14 = dt.date(2026, 11, 26)  # exactly 14 days before D
LATEST_2_15 = dt.date(2026, 11, 25)  # 15 days before D

# (chain_product_id, store_id, chain_id, price_date, regular, special,
#  unit, best30, anchor, anchor_date, sale_type, available)
_CURRENT = [
    (
        1,
        1,
        1,
        dt.date(2026, 12, 1),
        "3.00",
        None,
        "1.50",
        "2.80",
        "2.50",
        dt.date(2026, 11, 1),
        None,
        True,
    ),
    (2, 2, 1, dt.date(2026, 11, 20), "3.20", None, None, None, None, None, None, True),
    (3, 3, 2, dt.date(2026, 11, 15), "2.00", None, None, None, None, None, None, True),
    (4, 4, 2, dt.date(2026, 12, 2), "2.10", None, None, None, None, None, None, False),
    (5, 5, 3, dt.date(2026, 12, 1), "5.00", None, None, None, None, None, None, True),
    (6, 3, 2, dt.date(2026, 11, 18), "4.00", None, None, None, None, None, None, True),
    (7, 1, 1, dt.date(2026, 12, 3), "4.50", None, None, None, None, None, None, True),
]

# (chain_product_id, store_id, chain_id, valid_from, valid_to, regular, special,
#  unit, best30, anchor, available, sale_type, anchor_date)
_SPANS = [
    (
        1,
        1,
        1,
        dt.date(2026, 11, 20),
        dt.date(2026, 12, 1),
        "2.00",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
    (
        1,
        1,
        1,
        dt.date(2026, 12, 1),
        None,
        "3.00",
        None,
        "1.50",
        "2.80",
        "2.50",
        True,
        None,
        dt.date(2026, 11, 1),
    ),
    (
        2,
        2,
        1,
        dt.date(2026, 11, 1),
        dt.date(2026, 11, 20),
        "3.10",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
    (
        2,
        2,
        1,
        dt.date(2026, 11, 20),
        None,
        "3.20",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
    (
        3,
        3,
        2,
        dt.date(2026, 11, 1),
        None,
        "2.00",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
    (
        4,
        4,
        2,
        dt.date(2026, 11, 1),
        dt.date(2026, 12, 2),
        "2.00",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
    (
        4,
        4,
        2,
        dt.date(2026, 12, 2),
        None,
        "2.10",
        None,
        None,
        None,
        None,
        False,
        None,
        None,
    ),
    (
        5,
        5,
        3,
        dt.date(2026, 11, 20),
        None,
        "5.00",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
    (
        6,
        3,
        2,
        dt.date(2026, 11, 1),
        dt.date(2026, 11, 18),
        "3.80",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
    (
        6,
        3,
        2,
        dt.date(2026, 11, 18),
        None,
        "4.00",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
    (
        7,
        1,
        1,
        dt.date(2026, 11, 1),
        dt.date(2026, 12, 3),
        "4.40",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
    (
        7,
        1,
        1,
        dt.date(2026, 12, 3),
        None,
        "4.50",
        None,
        None,
        None,
        None,
        True,
        None,
        None,
    ),
]


def _money(value: str | None) -> Decimal | None:
    return Decimal(value) if value else None


async def _seed(conn):
    await conn.execute(
        "INSERT INTO chains (id, code) VALUES (1,'fresh'),(2,'boundary'),(3,'nolatest')"
    )
    await conn.execute(
        "INSERT INTO stores (id, chain_id, code) VALUES "
        "(1,1,'s1'),(2,1,'s2'),(3,2,'s3'),(4,2,'s4'),(5,3,'s5')"
    )
    await conn.execute(
        "INSERT INTO products (id, ean, name) VALUES "
        "(1,'1111111111111','Mlijeko'),(2,'2222222222222','Kruh')"
    )
    # chain_products: 1..5 mlijeko, 6 kruh (chain 2 only), 7 kruh (chain 1)
    await conn.execute(
        "INSERT INTO chain_products (id, chain_id, product_id, code, name) VALUES "
        "(1,1,1,'c1','Mlijeko 1 l'),(2,1,1,'c2','Mlijeko 1 l'),"
        "(3,2,1,'c3','Mlijeko 1 l'),(4,2,1,'c4','Mlijeko 1 l'),"
        "(5,3,1,'c5','Mlijeko 1 l'),(6,2,2,'c6','Kruh 1 kg'),"
        "(7,1,2,'c7','Kruh 1 kg')"
    )
    for row in _CURRENT:
        await conn.execute(
            "INSERT INTO cjena.current_store_prices (chain_product_id, store_id, "
            "product_id, chain_id, price_date, regular_price, special_price, "
            "unit_price, best_price_30, anchor_price, anchor_price_date, "
            "special_sale_type, available) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)",
            row[0],
            row[1],
            1 if row[0] != 6 and row[0] != 7 else 2,
            row[2],
            row[3],
            Decimal(row[4]),
            _money(row[5]),
            _money(row[6]),
            _money(row[7]),
            _money(row[8]),
            row[9],
            row[10],
            row[11],
        )
    for row in _SPANS:
        await conn.execute(
            "INSERT INTO cjena.price_spans (chain_product_id, store_id, chain_id, "
            "valid_from, valid_to, regular_price, special_price, unit_price, "
            "best_price_30, anchor_price, available, special_sale_type, "
            "anchor_price_date) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)",
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            Decimal(row[5]),
            _money(row[6]),
            _money(row[7]),
            _money(row[8]),
            _money(row[9]),
            row[10],
            row[11],
            row[12],
        )
    await conn.execute(
        "INSERT INTO cjena.chain_latest_price (chain_id, latest_price) "
        "VALUES (1,$1),(2,$2)",
        LATEST_1,
        LATEST_2_14,
    )
    await conn.execute("ANALYZE")


@pytest.fixture(scope="module")
def seeded():
    provision = provision_scratch(with_schema=True)
    try:
        reload_cjena_schema(provision)
        _pg(
            f"GRANT USAGE ON SCHEMA public, cjena TO {provision.role}; "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public, cjena TO {provision.role}; "
            f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public, cjena TO {provision.role}",
            database=provision.database,
        )

        async def main():
            conn = await asyncpg.connect(provision.dsn)
            try:
                await _seed(conn)
            finally:
                await conn.close()

        asyncio.run(main())
        yield provision
    finally:
        deprovision(provision)


async def _fetch(dsn, sql, *args):
    conn = await asyncpg.connect(dsn)
    try:
        return [dict(r) for r in await conn.fetch(sql, *args)]
    finally:
        await conn.close()


def _latest_prices(seeded, ids, day, stores=None, include=False):
    async def run():
        db = ReadOnlyDatabase(seeded.dsn, min_size=1, max_size=1)
        await db.connect()
        try:
            import service.routers.v2 as _v2

            with patch.object(_v2, "_v2db", lambda: db):
                return await _v2._latest_prices(ids, day, stores, include)
        finally:
            await db.close()

    return asyncio.run(run())


def test_public_prices_empty(seeded):
    assert (
        asyncio.run(_fetch(seeded.dsn, "SELECT count(*) AS n FROM public.prices"))[0][
            "n"
        ]
        == 0
    )


def test_current_answer_shows_last_import_date(seeded):
    rows = _latest_prices(seeded, [1, 2, 3, 5, 7], D)
    by = {(r["chain_product_id"], r["store_id"]): r for r in rows}
    assert by[(1, 1)]["eff_price"] == Decimal("3.00")
    assert by[(1, 1)]["price_date"] == LATEST_1, (
        "date must be last import, not 2026-12-01 change"
    )
    assert by[(2, 2)]["price_date"] == LATEST_1
    assert by[(3, 3)]["price_date"] == LATEST_2_14
    assert by[(5, 5)]["price_date"] == dt.date(2026, 12, 1), (
        "no latest row: price_date itself"
    )


def test_search_and_basket_match_show_fresh_and_boundary(seeded):
    async def run():
        db = ReadOnlyDatabase(seeded.dsn, min_size=1, max_size=1)
        await db.connect()
        try:
            import service.routers.v2 as _v2

            with patch.object(_v2, "_v2db", lambda: db):
                milk = await _v2._search_matched_product_ids(
                    "mlijeko",
                    20,
                    None,
                    False,
                    store_ids=[1, 2, 3, 4, 5],
                    price_date=D,
                    basket_patterns=("mlijeko", "mlijeko"),
                )
                bread = await _v2._search_matched_product_ids(
                    "kruh",
                    20,
                    None,
                    False,
                    store_ids=[1, 2, 3, 4, 5],
                    price_date=D,
                    basket_patterns=("kruh", "kruh"),
                )
        finally:
            await db.close()
        return milk, bread

    milk, bread = asyncio.run(run())
    assert [p for p, _ in milk] == [1]
    assert [p for p, _ in bread] == [2]


def test_town_offers_scoped_and_staples_and_nearby(seeded):
    # Town offers: scoped _latest_prices over the town's shops.
    rows = _latest_prices(seeded, [1, 2], D, stores=[1, 2])
    assert {(r["store_id"], str(r["eff_price"]), r["price_date"]) for r in rows} == {
        (1, "3.00", LATEST_1),
        (2, "3.20", LATEST_1),
    }
    # Staples: _scoped_latest_prices_sql over listings/stores.
    sql = v2._scoped_latest_prices_sql(
        "ARRAY[1,2]", "ARRAY[1,2]", "'2026-12-10'", "FALSE"
    )
    rows = asyncio.run(_fetch(seeded.dsn, sql))
    assert {(r["chain_product_id"], r["price_date"]) for r in rows} == {
        (1, LATEST_1),
        (2, LATEST_1),
    }
    # Nearby: _LATEST_LISTING_STORE_SQL for one listing/shop.
    sql = v2._LATEST_LISTING_STORE_SQL.format(
        listing_id="1", store_id="1", date="'2026-12-10'"
    )
    row = asyncio.run(_fetch(seeded.dsn, sql))[0]
    assert row["regular_price"] == Decimal("3.00")
    assert row["price_date"] == LATEST_1


def test_stale_boundary_14_present_15_gone(seeded):
    # Exactly 14 days: present (seed state).
    assert _latest_prices(seeded, [3, 6], D)

    async def set_latest(value):
        conn = await asyncpg.connect(seeded.dsn)
        try:
            await conn.execute(
                "UPDATE cjena.chain_latest_price SET latest_price=$1 WHERE chain_id=2",
                value,
            )
        finally:
            await conn.close()

    try:
        asyncio.run(set_latest(LATEST_2_15))
        assert _latest_prices(seeded, [3, 6], D) == []
        # Fresh chain stays.
        assert _latest_prices(seeded, [1], D)

        # Search for chain-2-only bread disappears.
        async def run():
            db = ReadOnlyDatabase(seeded.dsn, min_size=1, max_size=1)
            await db.connect()
            try:
                import service.routers.v2 as _v2

                with patch.object(_v2, "_v2db", lambda: db):
                    return await _v2._search_matched_product_ids(
                        "kruh",
                        20,
                        None,
                        False,
                        store_ids=[3, 4],
                        price_date=D,
                        basket_patterns=("kruh", "kruh"),
                    )
            finally:
                await db.close()

        assert asyncio.run(run()) == []
    finally:
        asyncio.run(set_latest(LATEST_2_14))


def test_past_day_between_changes_and_before_first(seeded):
    rows = _latest_prices(seeded, [1], dt.date(2026, 11, 25), stores=[1])
    assert len(rows) == 1
    assert rows[0]["eff_price"] == Decimal("2.00")
    assert rows[0]["price_date"] <= dt.date(2026, 11, 25)
    assert _latest_prices(seeded, [1], dt.date(2026, 11, 19), stores=[1]) == []


def test_unavailable_offer_treated_as_today(seeded):
    # cp 4 store 4 is unavailable in the current row: hidden by default,
    # present with the flag, with the current (not the older available) price.
    assert _latest_prices(seeded, [4], D, stores=[4]) == []
    rows = _latest_prices(seeded, [4], D, stores=[4], include=True)
    assert len(rows) == 1 and rows[0]["eff_price"] == Decimal("2.10")


def test_no_raw_prices_statement_in_server_code():
    # Statements only: comments and docstrings are not sent to the server.
    import ast

    def statement_strings(text: str) -> str:
        tree = ast.parse(text)
        doc_ids = set()
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                ):
                    doc_ids.add(id(node.body[0].value))
        parts = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in doc_ids
            ):
                parts.append(node.value)
        return "\n".join(parts)

    root = pathlib.Path(__file__).resolve().parents[1]
    for path in sorted((root / "service" / "routers").glob("*.py")) + [
        root / "service" / "basket_lines.py"
    ]:
        code = statement_strings(path.read_text())
        assert "public.prices" not in code, path
        assert not re.search(r"\bFROM\s+prices\b", code, re.I), path
        assert not re.search(r"\bJOIN\s+prices\b", code, re.I), path
    text = (root / "service" / "db" / "psql.py").read_text()
    fn = next(
        n
        for n in ast.walk(ast.parse(text))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_product_store_prices"
    )
    source = ast.get_source_segment(text, fn)
    assert source is not None
    code = statement_strings(source)
    assert "public.prices" not in code
    assert not re.search(r"\b(FROM|JOIN)\s+prices\b", code, re.I)
    assert "cjena.current_store_prices" in code
    assert "chains_dates.last_price_date" in code


@pytest.mark.parametrize("age,shown", [(14, True), (15, False)])
def test_v1_store_prices_hide_a_chain_no_longer_imported(age, shown):
    provision = _new_provision()
    try:

        async def main():
            conn = await asyncpg.connect(provision.dsn)
            try:
                await conn.execute(
                    """
                    INSERT INTO chains (id, code) VALUES (1,'one');
                    INSERT INTO stores (id, chain_id, code) VALUES (1,1,'s1');
                    INSERT INTO products (id, ean, name) VALUES (1,'111','Mlijeko');
                    INSERT INTO chain_products (id, chain_id, product_id, code, name)
                    VALUES (1,1,1,'c1','Mlijeko 1 l');
                    INSERT INTO cjena.current_store_prices (chain_product_id, store_id,
                        product_id, chain_id, price_date, regular_price, available)
                    VALUES (1,1,1,1,CURRENT_DATE - 40,3.00,TRUE);
                    """
                )
                await conn.execute(
                    "INSERT INTO chain_stats (chain_id, price_date, price_count, "
                    "store_count) VALUES (1, CURRENT_DATE - $1::int, 1, 1)",
                    age,
                )
                last = await conn.fetchval("SELECT CURRENT_DATE - $1::int", age)
            finally:
                await conn.close()
            db = PostgresDatabase(provision.dsn, min_size=1, max_size=1)
            await db.connect()
            try:
                return last, await db.get_product_store_prices([1])
            finally:
                await db.close()

        last, rows = asyncio.run(main())
        # The day shown is the last import, not the day of the last change.
        expected = [(Decimal("3.00"), last)] if shown else []
        assert [(r.regular_price, r.price_date) for r in rows] == expected
    finally:
        deprovision(provision)


def test_latest_listing_store_explain_index_scans_only():
    # Default planner settings (no enable_seqscan override): with a padded
    # table the (listing, store) lookups must be index scans, and the plan
    # must not touch the raw public.prices table at all.
    provision = _new_provision()
    try:

        async def main():
            conn = await asyncpg.connect(provision.dsn)
            try:
                await conn.execute("INSERT INTO chains (id, code) VALUES (1,'fresh')")
                await conn.execute(
                    "INSERT INTO stores (id, chain_id, code) VALUES (1,1,'s1')"
                )
                await conn.execute(
                    "INSERT INTO products (id, ean, name) VALUES (1,'111','Mlijeko')"
                )
                await conn.execute(
                    "INSERT INTO chain_products (id, chain_id, product_id, code, name) "
                    "VALUES (1,1,1,'c1','Mlijeko 1 l')"
                )
                await conn.execute(
                    "INSERT INTO cjena.current_store_prices (chain_product_id, store_id, "
                    "product_id, chain_id, price_date, regular_price, available) "
                    "VALUES (1,1,1,1,'2026-12-01',3.00,TRUE)"
                )
                await conn.execute(
                    "INSERT INTO cjena.price_spans (chain_product_id, store_id, chain_id, "
                    "valid_from, valid_to, regular_price, available) "
                    "VALUES (1,1,1,'2026-11-01','2026-12-01',2.00,TRUE)"
                )
                await conn.execute(
                    "INSERT INTO cjena.chain_latest_price (chain_id, latest_price) "
                    "VALUES (1,'2026-12-09')"
                )
                # Pad both price tables so a sequential scan is not the
                # planner's cheapest choice for a single (listing, store).
                await conn.execute(
                    "INSERT INTO chain_products (id, chain_id, product_id, code, name) "
                    "SELECT g, 1, 1, 'pad' || g, 'Pad' FROM generate_series(100, 5000) AS g"
                )
                await conn.execute(
                    "INSERT INTO cjena.current_store_prices (chain_product_id, store_id, "
                    "product_id, chain_id, price_date, regular_price, available) "
                    "SELECT g, 1, 1, 1, '2026-12-01', 1.00, TRUE "
                    "FROM generate_series(100, 5000) AS g"
                )
                await conn.execute(
                    "INSERT INTO cjena.price_spans (chain_product_id, store_id, chain_id, "
                    "valid_from, valid_to, regular_price, available) "
                    "SELECT g, 1, 1, '2026-11-01', NULL, 1.00, TRUE "
                    "FROM generate_series(100, 5000) AS g"
                )
                await conn.execute("ANALYZE cjena.current_store_prices")
                await conn.execute("ANALYZE cjena.price_spans")
                await conn.execute("ANALYZE cjena.chain_latest_price")
            finally:
                await conn.close()

        asyncio.run(main())
        sql = v2._LATEST_LISTING_STORE_SQL.format(
            listing_id="1", store_id="1", date="'2026-11-25'"
        )

        async def run():
            conn = await asyncpg.connect(provision.dsn)
            try:
                rows = await conn.fetch("EXPLAIN " + sql)
                return "\n".join(r[0] for r in rows)
            finally:
                await conn.close()

        plan = asyncio.run(run())
        assert "public.prices" not in plan, plan
        assert not re.search(r"\bon prices\b", plan), plan
        assert "Seq Scan" not in plan, plan
        assert "Index" in plan, plan
        assert "current_store_prices" in plan, plan
        assert "price_spans" in plan, plan
    finally:
        deprovision(provision)


def _new_provision():
    provision = provision_scratch(with_schema=True)
    reload_cjena_schema(provision)
    _pg(
        f"GRANT USAGE ON SCHEMA public, cjena TO {provision.role}; "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public, cjena TO {provision.role}; "
        f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public, cjena TO {provision.role}",
        database=provision.database,
    )
    return provision


def _set_latest(dsn, chain_id, value):
    async def run():
        conn = await asyncpg.connect(dsn)
        try:
            if value is None:
                await conn.execute(
                    "DELETE FROM cjena.chain_latest_price WHERE chain_id=$1", chain_id
                )
            else:
                await conn.execute(
                    "INSERT INTO cjena.chain_latest_price (chain_id, latest_price) "
                    "VALUES ($1,$2) ON CONFLICT (chain_id) DO UPDATE SET latest_price=EXCLUDED.latest_price",
                    chain_id,
                    value,
                )
        finally:
            await conn.close()

    asyncio.run(run())


def _listing_store(dsn, listing_id, store_id, day):
    sql = v2._LATEST_LISTING_STORE_SQL.format(
        listing_id=str(listing_id), store_id=str(store_id), date=f"'{day}'"
    )
    return asyncio.run(_fetch(dsn, sql))


def _scoped_listing(dsn, listing_id, store_id, day):
    sql = v2._scoped_latest_prices_sql(
        f"ARRAY[{listing_id}]", f"ARRAY[{store_id}]", f"'{day}'", "FALSE"
    )
    return asyncio.run(_fetch(dsn, sql))


def test_second_arm_stale_gate_future_dated_listing_store():
    # Future-dated current row (price_date 2027-01-20) with a span valid on
    # 2026-12-16: the second arm must obey the same 14-day gate as the first.
    # This is the shared SQL behind staples, nearby and town offers.
    provision = _new_provision()
    try:

        async def main():
            conn = await asyncpg.connect(provision.dsn)
            try:
                await conn.execute("INSERT INTO chains (id, code) VALUES (1,'fresh')")
                await conn.execute(
                    "INSERT INTO stores (id, chain_id, code) VALUES (1,1,'s1')"
                )
                await conn.execute(
                    "INSERT INTO products (id, ean, name) VALUES (1,'111','Mlijeko')"
                )
                await conn.execute(
                    "INSERT INTO chain_products (id, chain_id, product_id, code, name) "
                    "VALUES (1,1,1,'c1','Mlijeko 1 l')"
                )
                await conn.execute(
                    "INSERT INTO cjena.current_store_prices (chain_product_id, store_id, "
                    "product_id, chain_id, price_date, regular_price, available) "
                    "VALUES (1,1,1,1,'2027-01-20',9.00,TRUE)"
                )
                await conn.execute(
                    "INSERT INTO cjena.price_spans (chain_product_id, store_id, chain_id, "
                    "valid_from, valid_to, regular_price, available) "
                    "VALUES (1,1,1,'2026-11-01','2027-01-20',3.00,TRUE)"
                )
                await conn.execute(
                    "INSERT INTO cjena.chain_latest_price (chain_id, latest_price) "
                    "VALUES (1,'2026-12-01')"
                )
            finally:
                await conn.close()

        asyncio.run(main())
        day = dt.date(2026, 12, 16)
        # 15 days before the asked day: gone via _latest_prices, the
        # single listing/store SQL and the scoped (staples) SQL.
        assert _latest_prices(provision, [1], day, stores=[1]) == []
        assert _listing_store(provision.dsn, 1, 1, "2026-12-16") == []
        assert _scoped_listing(provision.dsn, 1, 1, "2026-12-16") == []
        # Exactly 14 days before: the span price is shown.
        _set_latest(provision.dsn, 1, dt.date(2026, 12, 2))
        rows = _latest_prices(provision, [1], day, stores=[1])
        assert len(rows) == 1 and rows[0]["eff_price"] == Decimal("3.00")
        assert rows[0]["price_date"] <= day
        listing = _listing_store(provision.dsn, 1, 1, "2026-12-16")
        assert len(listing) == 1
        assert listing[0]["regular_price"] == Decimal("3.00")
        assert listing[0]["price_date"] <= day
        assert _scoped_listing(provision.dsn, 1, 1, "2026-12-16")
        # No chain_latest_price row: nothing breaks, the span is shown.
        _set_latest(provision.dsn, 1, None)
        assert _latest_prices(provision, [1], day, stores=[1])
        assert _listing_store(provision.dsn, 1, 1, "2026-12-16")

        # First arm of the listing/store SQL: stale current row is gone,
        # the 14-day boundary shows the current price with the import date.
        async def set_price_date(value):
            conn = await asyncpg.connect(provision.dsn)
            try:
                await conn.execute(
                    "UPDATE cjena.current_store_prices SET price_date=$1 "
                    "WHERE chain_product_id=1 AND store_id=1",
                    value,
                )
            finally:
                await conn.close()

        asyncio.run(set_price_date(dt.date(2026, 12, 1)))
        _set_latest(provision.dsn, 1, dt.date(2026, 12, 1))
        assert _listing_store(provision.dsn, 1, 1, "2026-12-16") == []
        assert _latest_prices(provision, [1], day, stores=[1]) == []
        _set_latest(provision.dsn, 1, dt.date(2026, 12, 2))
        listing = _listing_store(provision.dsn, 1, 1, "2026-12-16")
        assert len(listing) == 1
        assert listing[0]["regular_price"] == Decimal("9.00")
        assert listing[0]["price_date"] == dt.date(2026, 12, 2)
    finally:
        deprovision(provision)


def test_old_way_answers_same_with_and_without_raw_prices():
    # Old way: current_store_prices.price_date = last import, prices filled.
    provision = provision_scratch(with_schema=True)
    try:
        reload_cjena_schema(provision)
        _pg(
            f"GRANT USAGE ON SCHEMA public, cjena TO {provision.role}; "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public, cjena TO {provision.role}; "
            f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public, cjena TO {provision.role}",
            database=provision.database,
        )

        async def main():
            conn = await asyncpg.connect(provision.dsn)
            try:
                await conn.execute("INSERT INTO chains (id, code) VALUES (1,'old')")
                await conn.execute(
                    "INSERT INTO stores (id, chain_id, code) VALUES (1,1,'s1')"
                )
                await conn.execute(
                    "INSERT INTO products (id, ean, name) VALUES (1,'111','Mlijeko')"
                )
                await conn.execute(
                    "INSERT INTO chain_products (id, chain_id, product_id, code, name) VALUES (1,1,1,'c1','Mlijeko 1 l')"
                )
                # old way: the only price row is dated at the last import.
                await conn.execute(
                    "INSERT INTO public.prices (chain_product_id, store_id, price_date, regular_price, available) "
                    "VALUES (1,1,'2026-12-09',3.00,TRUE)"
                )
                # Let the projection trigger build current_store_prices, then
                # seed spans/latest as the new import would: an earlier span
                # (2.50) so a past day goes through the second arm.
                await conn.execute(
                    "INSERT INTO cjena.price_spans (chain_product_id, store_id, chain_id, valid_from, valid_to, regular_price, available) "
                    "VALUES (1,1,1,'2026-11-20','2026-12-09',2.50,TRUE)"
                )
                await conn.execute(
                    "INSERT INTO cjena.price_spans (chain_product_id, store_id, chain_id, valid_from, valid_to, regular_price, available) "
                    "VALUES (1,1,1,'2026-12-09',NULL,3.00,TRUE)"
                )
                await conn.execute(
                    "INSERT INTO cjena.chain_latest_price (chain_id, latest_price) VALUES (1,'2026-12-09')"
                )
            finally:
                await conn.close()

        asyncio.run(main())

        def snapshot(latest_value):
            _set_latest(provision.dsn, 1, latest_value)
            return {
                "latest_current": _latest_prices(provision, [1], D),
                "latest_past": _latest_prices(
                    provision, [1], dt.date(2026, 11, 25), stores=[1]
                ),
                "listing_current": _listing_store(provision.dsn, 1, 1, "2026-12-10"),
                "listing_past": _listing_store(provision.dsn, 1, 1, "2026-11-25"),
                "scoped_current": _scoped_listing(provision.dsn, 1, 1, "2026-12-10"),
                "scoped_past": _scoped_listing(provision.dsn, 1, 1, "2026-11-25"),
            }

        latest_values = [
            dt.date(2026, 12, 9),  # fresh
            dt.date(2026, 11, 26),  # exactly 14 days before D
            dt.date(2026, 11, 25),  # 15 days before D
            dt.date(2026, 11, 10),  # 15 days before the past day too
        ]
        with_raw = [snapshot(value) for value in latest_values]
        fresh = with_raw[0]
        assert fresh["latest_current"][0]["eff_price"] == Decimal("3.00")
        assert fresh["latest_current"][0]["price_date"] == dt.date(2026, 12, 9)
        assert fresh["latest_past"][0]["eff_price"] == Decimal("2.50")
        assert fresh["latest_past"][0]["price_date"] <= dt.date(2026, 11, 25)
        assert fresh["listing_current"][0]["regular_price"] == Decimal("3.00")
        assert fresh["listing_past"][0]["regular_price"] == Decimal("2.50")
        assert fresh["scoped_current"] and fresh["scoped_past"]
        # Boundary: shown, dated at the last import.
        assert with_raw[1]["latest_current"][0]["price_date"] == dt.date(2026, 11, 26)
        assert with_raw[1]["listing_current"]
        # 15 days before D: current answers gone, past-day answer stays
        # (its own asked day is the last import).
        assert with_raw[2]["latest_current"] == []
        assert with_raw[2]["listing_current"] == []
        assert with_raw[2]["scoped_current"] == []
        assert with_raw[2]["latest_past"]
        # 15 days before the past day: the second arm hides it too.
        assert with_raw[3]["latest_past"] == []
        assert with_raw[3]["listing_past"] == []
        assert with_raw[3]["scoped_past"] == []
        # Empty the raw table without firing the projection triggers.
        _pg(
            "ALTER TABLE public.prices DISABLE TRIGGER ALL; "
            "DELETE FROM public.prices; "
            "ALTER TABLE public.prices ENABLE TRIGGER ALL",
            database=provision.database,
        )
        without_raw = [snapshot(value) for value in latest_values]
        assert without_raw == with_raw
    finally:
        deprovision(provision)
