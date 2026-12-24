"""#753: the akcija own-history read (_HISTORY_PRICES_SQL, service/routers/
v2.py) reads the shop's own price history from cjena.price_spans instead of
public.prices, so the raw table's retention can be shortened to the
cleaning tool's minimum. Verdicts stay identical for the same data.

Seed (guide): chain `hsp`, stores S1/S2, chain products A/B/C/D (no
product_id). Spans (reg/special/available):

    A,S1 [12-01,12-04) 2.00/-, [12-04,12-07) 1.50/-, [12-07,12-08) 2.00/1.20,
         [12-08,open) 2.00/-
    A,S2 [12-01,12-05) 3.00 TRUE, [12-05,12-07) 3.00 FALSE, [12-07,open) 3.00 TRUE
    B,S1 [12-02,12-03) 5.00, [12-09,12-10) 5.50
    C,S1 [12-01,open) 4.00
    D: none

Raw rows mirror every day of each A and B span up to and including 12-10
with the same values; C only 12-01 (4.00); D 12-01..12-10 reg 6.00. The
legacy raw read is kept verbatim as `_LEGACY_HISTORY_PRICES_SQL` and both
queries run with the same $1..$5.

1. test_history_spans_rows_identical_to_raw_rows — daily-published history
   (A, B): the legacy raw read and the new spans read return IDENTICAL
   sorted rows for every window x $4 x $5 combination; the guide's exact
   counts (20 A rows, 18 with $5 False, A,S1 12-07 eff 1.20, the two B
   rows) are pinned.
2. test_history_spans_carries_price_over_publication_free_days — C's open
   span carries 4.00 over the quiet days 12-02..12-10 (10 rows new, 1 row
   raw): the documented #753 difference.
3. test_history_spans_listing_without_spans_returns_no_rows — D (raw rows,
   no spans): 0 rows new, 10 rows raw (honest empty history).
4. test_history_spans_window_is_half_open — A,S1 window (12-04,12-07):
   exactly the 3 days 12-04,12-05,12-06, all eff 1.50.
5. test_history_spans_read_searches_by_listing_only — with
   enable_seqscan off, every Index Cond in the EXPLAIN plan names
   chain_product_id only, for both $4 branches.
6. test_history_spans_duplicate_ids_and_stores_give_rows_once — a
   listing or shop repeated in $1 / $4 gives the same rows, once.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal

import pytest

import service.routers.v2 as v2
from tests._db_provision import (
    _pg,
    deprovision,
    provision_scratch,
    reload_cjena_schema,
    require_local_postgres,
)

# The legacy (pre-#753) raw read, verbatim (tests/test_history_prices_query_
# 683.py oracle), kept here as the parity oracle.
_LEGACY_HISTORY_PRICES_SQL = """
    SELECT p.chain_product_id, p.store_id, p.price_date,
           LEAST(COALESCE(p.regular_price, p.special_price),
               COALESCE(p.special_price, p.regular_price)) AS eff_price
    FROM public.prices p
    WHERE p.chain_product_id = ANY($1::int[])
      AND p.price_date >= $2::date
      AND p.price_date < $3::date
      AND ($4::int[] IS NULL OR p.store_id = ANY($4::int[]))
      AND ($5::bool OR p.available IS DISTINCT FROM FALSE)
"""

DAY_1 = dt.date(2026, 12, 1)  # 12-01; day(n) = 12-01 + (n-1)


def _day(n: int) -> dt.date:
    return DAY_1 + dt.timedelta(days=n - 1)


def _formatted_history_sql() -> str:
    return v2._HISTORY_PRICES_SQL.format(eff=v2._EFF.format(a="p"))


def _key(rows) -> list:
    return sorted(
        (r["chain_product_id"], r["store_id"], r["price_date"], r["eff_price"])
        for r in rows
    )


# (cp, store, valid_from_day, valid_to_day_or_None, reg, special, available)
_SPANS = [
    ("A", "S1", 1, 4, Decimal("2.00"), None, None),
    ("A", "S1", 4, 7, Decimal("1.50"), None, None),
    ("A", "S1", 7, 8, Decimal("2.00"), Decimal("1.20"), None),
    ("A", "S1", 8, None, Decimal("2.00"), None, None),
    ("A", "S2", 1, 5, Decimal("3.00"), None, True),
    ("A", "S2", 5, 7, Decimal("3.00"), None, False),
    ("A", "S2", 7, None, Decimal("3.00"), None, True),
    ("B", "S1", 2, 3, Decimal("5.00"), None, None),
    ("B", "S1", 9, 10, Decimal("5.50"), None, None),
    ("C", "S1", 1, None, Decimal("4.00"), None, None),
]


async def _fetch(dsn: str, sql: str, *args):
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        return [dict(r) for r in await conn.fetch(sql, *args)]
    finally:
        await conn.close()


@pytest.fixture(scope="module")
def seeded():
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    reload_cjena_schema(provision)
    # Seed as the private role: it needs INSERT on the seeded tables, which
    # provision_scratch only grants for cjena.current_store_prices.
    _pg(
        f"GRANT USAGE ON SCHEMA public, cjena TO {provision.role}; "
        f"GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA public, cjena "
        f"TO {provision.role}; "
        f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public, cjena "
        f"TO {provision.role}",
        database=provision.database,
    )

    async def main():
        import asyncpg

        conn = await asyncpg.connect(provision.dsn)
        try:
            await conn.execute("INSERT INTO chains (code) VALUES ('hsp')")
            chain_id = await conn.fetchval("SELECT id FROM chains WHERE code = 'hsp'")
            store = {}
            for code in ("S1", "S2"):
                store[code] = await conn.fetchval(
                    "INSERT INTO stores (chain_id, code) VALUES ($1, $2) RETURNING id",
                    chain_id,
                    code,
                )
            cp = {}
            for code in ("A", "B", "C", "D"):
                cp[code] = await conn.fetchval(
                    "INSERT INTO chain_products (chain_id, code, name) "
                    "VALUES ($1, $2, $3) RETURNING id",
                    chain_id,
                    code,
                    code,
                )
            for cpc, sc, vf, vt, reg, spec, avail in _SPANS:
                await conn.execute(
                    "INSERT INTO cjena.price_spans (chain_product_id, "
                    "store_id, chain_id, valid_from, valid_to, regular_price, "
                    "special_price, available) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
                    cp[cpc],
                    store[sc],
                    chain_id,
                    _day(vf),
                    _day(vt) if vt is not None else None,
                    reg,
                    spec,
                    avail,
                )
            # Raw rows mirror every day of each A and B span up to and
            # including 12-10 (day 10), with the same values.
            for cpc, sc, vf, vt, reg, spec, avail in _SPANS:
                if cpc not in ("A", "B"):
                    continue
                end = vt if vt is not None else 11
                for n in range(vf, end):
                    await conn.execute(
                        "INSERT INTO prices (chain_product_id, store_id, "
                        "price_date, regular_price, special_price, available) "
                        "VALUES ($1,$2,$3,$4,$5,$6)",
                        cp[cpc],
                        store[sc],
                        _day(n),
                        reg,
                        spec,
                        avail,
                    )
            # C: only 12-01. D: 12-01..12-10 reg 6.00.
            await conn.execute(
                "INSERT INTO prices (chain_product_id, store_id, price_date, "
                "regular_price) VALUES ($1,$2,$3,$4)",
                cp["C"],
                store["S1"],
                _day(1),
                Decimal("4.00"),
            )
            for n in range(1, 11):
                await conn.execute(
                    "INSERT INTO prices (chain_product_id, store_id, "
                    "price_date, regular_price) VALUES ($1,$2,$3,$4)",
                    cp["D"],
                    store["S1"],
                    _day(n),
                    Decimal("6.00"),
                )
            return {
                "dsn": provision.dsn,
                "chain_id": chain_id,
                "store": store,
                "cp": cp,
            }
        finally:
            await conn.close()

    state = asyncio.run(main())
    try:
        yield state
    finally:
        deprovision(provision)


def test_history_spans_rows_identical_to_raw_rows(seeded):
    """Daily-published history (A, B): the legacy raw read and the new
    spans read return IDENTICAL sorted rows for every window x $4 x $5
    combination, and the guide's exact counts are pinned."""
    new = _formatted_history_sql()
    ids = [seeded["cp"]["A"], seeded["cp"]["B"]]
    windows = [
        (_day(1), _day(11)),  # (12-01, 12-11)
        (_day(5), _day(9)),  # (12-05, 12-09)
        (_day(8), _day(11)),  # (12-08, 12-11)
        (_day(4), _day(7)),  # (12-04, 12-07)
    ]
    s1 = seeded["store"]["S1"]
    a, b = seeded["cp"]["A"], seeded["cp"]["B"]
    for frm, to in windows:
        for stores in (None, [s1]):
            for unavailable in (True, False):
                legacy = asyncio.run(
                    _fetch(
                        seeded["dsn"],
                        _LEGACY_HISTORY_PRICES_SQL,
                        ids,
                        frm,
                        to,
                        stores,
                        unavailable,
                    )
                )
                spans = asyncio.run(
                    _fetch(seeded["dsn"], new, ids, frm, to, stores, unavailable)
                )
                assert legacy, f"empty parity oracle for {frm}..{to}"
                assert _key(spans) == _key(legacy), (
                    f"spans read diverges from raw read for {frm}..{to} "
                    f"stores={stores} unavailable={unavailable}:\n"
                    f"raw:   {_key(legacy)}\n"
                    f"spans: {_key(spans)}"
                )
    # Guide's exact counts for window (12-01,12-11), $4 None.
    full = asyncio.run(_fetch(seeded["dsn"], new, ids, _day(1), _day(11), None, True))
    a_rows = [r for r in full if r["chain_product_id"] == a]
    assert len(a_rows) == 20, f"expected 20 A rows, got {len(a_rows)}"
    b_keys = {
        (r["store_id"], r["price_date"], r["eff_price"])
        for r in full
        if r["chain_product_id"] == b
    }
    assert b_keys == {(s1, _day(2), Decimal("5.00")), (s1, _day(9), Decimal("5.50"))}, (
        f"B rows wrong: {b_keys}"
    )
    dropped = asyncio.run(
        _fetch(seeded["dsn"], new, ids, _day(1), _day(11), None, False)
    )
    a_dropped = [r for r in dropped if r["chain_product_id"] == a]
    assert len(a_dropped) == 18, (
        f"expected 18 A rows with $5 False (S2 12-05,12-06 dropped), "
        f"got {len(a_dropped)}"
    )
    a_s1_07 = [
        r
        for r in full
        if r["chain_product_id"] == a
        and r["store_id"] == s1
        and r["price_date"] == _day(7)
    ]
    assert len(a_s1_07) == 1 and a_s1_07[0]["eff_price"] == Decimal("1.20"), (
        f"A,S1 12-07 eff should be 1.20: {a_s1_07}"
    )


def test_history_spans_carries_price_over_publication_free_days(seeded):
    """C's open span [12-01,open) carries 4.00 over the quiet days: the new
    read returns 12-01..12-10 (10 rows, all eff 4.00); the legacy raw read
    returns only the published day 12-01 (1 row)."""
    new = _formatted_history_sql()
    c = seeded["cp"]["C"]
    spans = asyncio.run(_fetch(seeded["dsn"], new, [c], _day(1), _day(11), None, True))
    legacy = asyncio.run(
        _fetch(
            seeded["dsn"],
            _LEGACY_HISTORY_PRICES_SQL,
            [c],
            _day(1),
            _day(11),
            None,
            True,
        )
    )
    assert len(legacy) == 1, f"expected one published raw day: {legacy}"
    assert _key(spans) == [
        (c, seeded["store"]["S1"], _day(n), Decimal("4.00")) for n in range(1, 11)
    ], f"span did not carry 4.00 over the quiet days: {spans}"


def test_history_spans_listing_without_spans_returns_no_rows(seeded):
    """D has raw rows 12-01..12-10 but no spans: the new read returns 0
    rows (honest empty history, never a guess); the legacy raw read returns
    its 10 rows."""
    new = _formatted_history_sql()
    d = seeded["cp"]["D"]
    spans = asyncio.run(_fetch(seeded["dsn"], new, [d], _day(1), _day(11), None, True))
    legacy = asyncio.run(
        _fetch(
            seeded["dsn"],
            _LEGACY_HISTORY_PRICES_SQL,
            [d],
            _day(1),
            _day(11),
            None,
            True,
        )
    )
    assert len(legacy) == 10, f"expected ten published raw days: {legacy}"
    assert spans == [], f"listing without spans returned history rows: {spans}"


def test_history_spans_window_is_half_open(seeded):
    """A,S1 window (12-04,12-07): exactly the 3 days 12-04,12-05,12-06, all
    eff 1.50 — the end date is excluded and the start is clamped by
    greatest(valid_from, $2)."""
    new = _formatted_history_sql()
    a, s1 = seeded["cp"]["A"], seeded["store"]["S1"]
    rows = asyncio.run(_fetch(seeded["dsn"], new, [a], _day(4), _day(7), [s1], True))
    assert _key(rows) == [(a, s1, _day(n), Decimal("1.50")) for n in (4, 5, 6)], (
        f"half-open window wrong: {rows}"
    )


def test_history_spans_read_searches_by_listing_only(seeded):
    """The plan searches price_spans by listing only: every Index Cond
    names chain_product_id, none names valid_from or store_id, and there
    is no Seq Scan on price_spans — for $4 NULL and for $4 with S1."""
    sql = _formatted_history_sql()
    ids = [seeded["cp"]["A"], seeded["cp"]["B"]]
    s1 = seeded["store"]["S1"]
    branches = {
        "NULL $4": "NULL::int[]",
        "S1 $4": f"ARRAY[{s1}]",
    }

    async def explain_all():
        import asyncpg

        conn = await asyncpg.connect(seeded["dsn"])
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL enable_seqscan = off")
                plans = {}
                for label, stores_literal in branches.items():
                    literal_sql = (
                        sql.replace("$1::int[]", f"ARRAY[{ids[0]}, {ids[1]}]")
                        .replace("$2::date", f"DATE '{_day(1).isoformat()}'")
                        .replace("$3::date", f"DATE '{_day(11).isoformat()}'")
                        .replace("$4::int[]", stores_literal)
                        .replace("$5::bool", "true")
                    )
                    rows = await conn.fetch("EXPLAIN " + literal_sql)
                    plans[label] = "\n".join(r[0] for r in rows)
                return plans
        finally:
            await conn.close()

    for label, plan in asyncio.run(explain_all()).items():
        cond_lines = [line for line in plan.splitlines() if "Index Cond:" in line]
        assert cond_lines, f"no Index Cond line ({label}):\n{plan}"
        for line in cond_lines:
            assert "chain_product_id" in line, (
                f"Index Cond does not name chain_product_id ({label}): {line}\n{plan}"
            )
            assert "valid_from" not in line and "store_id" not in line, (
                f"Index Cond names valid_from or store_id ({label}): {line}\n{plan}"
            )
        assert "Seq Scan on price_spans" not in plan, (
            f"Seq Scan on price_spans ({label}):\n{plan}"
        )


def test_history_spans_duplicate_ids_and_stores_give_rows_once(seeded):
    """A listing twice in $1 and a shop twice in $4 give the same rows
    as without the repeats."""
    new = _formatted_history_sql()
    a, b, s1 = seeded["cp"]["A"], seeded["cp"]["B"], seeded["store"]["S1"]
    base = asyncio.run(
        _fetch(seeded["dsn"], new, [a, b], _day(1), _day(11), [s1], True)
    )
    dup = asyncio.run(
        _fetch(seeded["dsn"], new, [a, a, b], _day(1), _day(11), [s1, s1], True)
    )
    assert _key(dup) == _key(base), f"duplicate ids/stores changed rows: {dup}"
