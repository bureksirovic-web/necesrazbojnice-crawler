"""The facts refresh reads the last price day from the price history (#753).

The raw table public.prices goes away; cjena.price_spans keeps every change.
Both must name the same day for a listing, for every bound the refresh uses.
"""

import asyncio
from datetime import date

import asyncpg
import pytest

from scripts.facts.refresh import LISTINGS_SQL
from tests._db_provision import (
    deprovision,
    provision_scratch,
    require_local_postgres,
)
from tests.test_provenance_db import _su
from tests.test_sample_articles_845 import _CJENA_MIRROR_DDL

DAYS = [date(2026, 12, d) for d in range(10, 16)]  # the chain's import days
LAST = DAYS[-1]

# listing -> the days on which its two stores published a price
SEEN = {
    "ongoing": (DAYS, DAYS[2:]),
    "left on the 13th": (DAYS[:3], []),
    "left, then came back": (DAYS[:2] + DAYS[4:], []),
    "one store left": (DAYS[:2], DAYS[1:4]),
    "came on the last day": ([], [LAST]),
    "never priced": ([], []),
}

# What the refresh asked before, on the raw rows.
RAW_SQL = """
SELECT cp.name, max(pr.price_date) AS last_day
FROM public.chain_products cp
LEFT JOIN public.prices pr
  ON pr.chain_product_id = cp.id AND pr.price_date <= $1
GROUP BY cp.name
"""


def _spans(days):
    """The fold's half-open spans for the days one store published."""
    spans, start = [], None
    for day in DAYS:
        if day in days and start is None:
            start = day
        elif day not in days and start is not None:
            spans.append((start, day))
            start = None
    return spans + ([(start, None)] if start else [])


async def _seed(conn):
    chain = await conn.fetchval(
        "INSERT INTO public.chains (code) VALUES ('lidl') RETURNING id"
    )
    await conn.execute(
        "INSERT INTO cjena.chain_latest_price VALUES ($1, $2)", chain, LAST
    )
    stores = [
        await conn.fetchval(
            "INSERT INTO public.stores (chain_id, code) VALUES ($1, $2) RETURNING id",
            chain,
            code,
        )
        for code in ("a", "b")
    ]
    for n, (name, per_store) in enumerate(SEEN.items()):
        product = await conn.fetchval(
            "INSERT INTO public.products (ean, name) VALUES ($1, $2) RETURNING id",
            f"385000000000{n}",
            name,
        )
        listing = await conn.fetchval(
            "INSERT INTO public.chain_products (chain_id, product_id, code, name) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            chain,
            product,
            str(n),
            name,
        )
        for store, days in zip(stores, per_store):
            for day in days:
                await conn.execute(
                    "INSERT INTO public.prices (chain_product_id, store_id, "
                    "price_date, regular_price) VALUES ($1, $2, $3, 1.99)",
                    listing,
                    store,
                    day,
                )
            for valid_from, valid_to in _spans(days):
                await conn.execute(
                    "INSERT INTO cjena.price_spans (chain_product_id, store_id, "
                    "chain_id, valid_from, valid_to, regular_price) "
                    "VALUES ($1, $2, $3, $4, $5, 1.99)",
                    listing,
                    store,
                    chain,
                    valid_from,
                    valid_to,
                )


@pytest.fixture(scope="module")
def scratch():
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _su(
            _CJENA_MIRROR_DDL + "CREATE TABLE IF NOT EXISTS cjena.chain_latest_price "
            "(chain_id integer PRIMARY KEY, latest_price date NOT NULL);"
            f"GRANT USAGE ON SCHEMA public, cjena TO {prov.role};"
            "GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA public, cjena "
            f"TO {prov.role};"
            f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {prov.role};",
            prov.database,
        )

        async def seed():
            conn = await asyncpg.connect(prov.dsn)
            try:
                await _seed(conn)
            finally:
                await conn.close()

        asyncio.run(seed())
        yield prov
    finally:
        deprovision(prov)


@pytest.mark.parametrize("bound", [*DAYS, date(2026, 12, 9), date.max])
def test_the_history_names_the_same_last_day_as_the_raw_rows(scratch, bound):
    async def both():
        conn = await asyncpg.connect(scratch.dsn)
        try:
            rows = await conn.fetch(LISTINGS_SQL, ["lidl"], ["lidl"], [bound])
            return rows, await conn.fetch(RAW_SQL, bound)
        finally:
            await conn.close()

    rows, raw = asyncio.run(both())
    assert len(rows) == len(SEEN)  # one row per listing, priced or not
    assert {r["name"]: r["price_basis_date"] for r in rows} == {
        r["name"]: r["last_day"] for r in raw
    }
    assert all(r["price_dependent"] == bool(r["price_basis_date"]) for r in rows)
