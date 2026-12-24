"""Issue #979: scoped offer lookup stops after one history row per pair."""

import asyncio
import datetime as dt
import os
from decimal import Decimal

import asyncpg
import pytest

from service.routers import v2

AS_OF = dt.date(2026, 12, 9)


@pytest.fixture
def scoped_query(monkeypatch):
    queries = []

    class RecordingDB:
        async def fetch(self, sql, *args, set_config=()):
            queries.append((sql, args))
            return []

    monkeypatch.setattr(v2, "_v2db", RecordingDB)
    asyncio.run(v2._latest_prices([1, 1, 2], AS_OF, [10, 10, 20, 40]))
    assert len(queries) == 1
    return queries[0]


def test_basket_979_uses_a_bounded_probe_per_distinct_pair(scoped_query):
    sql, args = scoped_query
    assert args == ([1, 2], AS_OF, [10, 20, 40], False)
    assert "CROSS JOIN LATERAL" in sql
    assert "FROM cjena.current_store_prices" in sql
    assert "p.price_date > $2::date" in sql
    assert "candidate.chain_product_id = p.chain_product_id" in sql
    assert "candidate.store_id = p.store_id" in sql
    assert "candidate.valid_from <= $2::date" in sql
    assert "(candidate.valid_to IS NULL OR candidate.valid_to > $2::date)" in sql
    assert "ORDER BY candidate.valid_from DESC" in sql
    assert "LIMIT 1" in sql
    assert "public.prices" not in sql


def test_basket_979_no_scoped_stores_needs_no_query(monkeypatch):
    def unexpected_db():
        pytest.fail("an empty store scope must avoid the database")

    monkeypatch.setattr(v2, "_v2db", unexpected_db)
    assert asyncio.run(v2._latest_prices([1], AS_OF, [])) == []


def _run_fixture_query(sql, *args):
    """Run the synthetic-fixture query on a reachable postgres.

    With CJENA_CI_DSN set (the Check harness / GitHub CI) use that
    server directly: the fixture is pure CTEs, so no seeded database
    is needed. Otherwise fall back to the session ``dbq`` fixture
    (the seeded cjena_api_test database, rig only).
    """
    dsn = os.environ.get("CJENA_CI_DSN", "").strip()
    if not dsn:
        return None

    async def fetch():
        conn = await asyncpg.connect(dsn)
        try:
            return [dict(r) for r in await conn.fetch(sql, *args)]
        finally:
            await conn.close()

    return asyncio.run(fetch())


@pytest.mark.parametrize("include_unavailable", [False, True])
def test_basket_979_preserves_latest_offer_semantics(
    dbq, scoped_query, include_unavailable
):
    sql, args = scoped_query
    full_sql = """
        WITH fixture_prices AS (
            SELECT v.*, NULL::numeric AS special_price, NULL::numeric AS unit_price,
                   NULL::numeric AS anchor_price, NULL::date AS anchor_price_date,
                   NULL::text AS special_sale_type, NULL::numeric AS best_price_30
            FROM (VALUES
                (1, 10, DATE '2026-12-08', TRUE,  1.00, 1),
                (1, 10, DATE '2026-12-09', FALSE, 2.00, 1),
                (1, 20, DATE '2026-12-08', NULL,  0.72, 1),
                (1, 20, DATE '2026-12-10', TRUE,  0.01, 1),
                (1, 30, DATE '2026-12-09', TRUE,  0.01, 1),
                (2, 20, DATE '2026-12-09', TRUE,  1.68, 2),
                (3, 20, DATE '2026-12-09', TRUE,  0.01, 3)
            ) AS v(chain_product_id, store_id, price_date, available, regular_price, chain_id)
        ), fixture_current AS (
            SELECT DISTINCT ON (chain_product_id, store_id) *,
                   LEAST(regular_price, special_price) AS eff_price
            FROM fixture_prices
            ORDER BY chain_product_id, store_id, price_date DESC
        ), fixture_price_spans AS (
            SELECT chain_product_id, store_id, chain_id, price_date AS valid_from,
                   LEAD(price_date) OVER (
                       PARTITION BY chain_product_id, store_id ORDER BY price_date
                   ) AS valid_to,
                   regular_price, special_price, unit_price, anchor_price,
                   anchor_price_date, special_sale_type, best_price_30, available
            FROM fixture_prices
        ), fixture_chain_latest_price AS (
            SELECT chain_id, MAX(price_date) AS latest_price
            FROM fixture_prices GROUP BY chain_id
        )
        """ + sql.replace("cjena.current_store_prices", "fixture_current").replace(
        "cjena.price_spans", "fixture_price_spans"
    ).replace("cjena.chain_latest_price", "fixture_chain_latest_price")
    if os.environ.get("CJENA_CI_DSN", "").strip():
        rows = _run_fixture_query(full_sql, *args[:-1], include_unavailable)
    else:
        rows = dbq(full_sql, *args[:-1], include_unavailable)
    expected = [(1, 20, Decimal("0.72")), (2, 20, Decimal("1.68"))]
    if include_unavailable:
        expected.insert(0, (1, 10, Decimal("2.00")))
    assert [
        (r["chain_product_id"], r["store_id"], r["eff_price"]) for r in rows
    ] == expected
