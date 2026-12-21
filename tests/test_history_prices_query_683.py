"""#683 + #753: the akcija own-history read (_HISTORY_PRICES_SQL, service/
routers/v2.py) reads cjena.price_spans and must descend PRIMARY KEY
(chain_product_id, store_id, valid_from) — price_spans_pkey — with the same
CROSS JOIN LATERAL / ORDER BY chain_product_id, store_id pattern as the
#684 freshness completeness probe, plus a store-expanding LATERAL
(unnest COALESCE($4, the product's own spans' stores)) so store_id is an
index condition on the spans primary key in BOTH $4 branches. #753 moved
the read from public.prices to cjena.price_spans so the raw table's
retention can be shortened; the five parameter slots and the output columns
are unchanged.

Pinned here, no-DB for the shape and against the seeded test DB (`v2_dsn`)
for the plan:

1. test_history_prices_sql_reads_spans_not_raw_prices (no DB): the
   formatted SQL reads cjena.price_spans and NEVER public.prices, keeps the
   routing marker `p.price_date >= $2::date`, the CROSS JOIN LATERAL
   descent, the five parameter slots and the availability rule.
2. test_history_prices_sql_can_use_price_spans_index (`v2_dsn`): with
   enable_seqscan off, EXPLAIN with literal ARRAY[171833,176416] uses an
   index scan on price_spans s (alias of cjena.price_spans) on BOTH $4
   branches and never seq-scans price_spans.

Row parity of the spans read against the legacy raw read is pinned in
tests/test_history_spans_parity.py (#753).
"""

import asyncio
import re

import service.routers.v2 as v2


def _formatted_history_sql() -> str:
    return v2._HISTORY_PRICES_SQL.format(eff=v2._EFF.format(a="p"))


def test_history_prices_sql_reads_spans_not_raw_prices():
    """Shape pin (#753): the history read comes from cjena.price_spans and
    never from public.prices; the routing marker, the LATERAL descent, the
    five parameter slots and the availability rule are unchanged."""
    sql = _formatted_history_sql()
    assert "public.prices" not in sql, (
        f"history read still queries the raw table: {sql}"
    )
    assert "cjena.price_spans" in sql, (
        f"history read does not read cjena.price_spans: {sql}"
    )
    assert "CROSS JOIN LATERAL" in sql, f"history read is not a LATERAL descent: {sql}"
    # The router and the fake DBs route on this literal — it must stay the
    # outer filter on alias p.
    assert "p.price_date >= $2::date" in sql, (
        f"routing marker `p.price_date >= $2::date` missing: {sql}"
    )
    assert "p.price_date < $3::date" in sql, f"window end literal missing: {sql}"
    assert "$5::bool OR" in sql, f"availability rule changed: {sql}"
    assert "COALESCE($4::int[]," in sql, f"$4 store expansion missing: {sql}"


def test_history_prices_sql_can_use_price_spans_index(v2_dsn):
    """With enable_seqscan off, EXPLAIN with literal listing ids uses an
    index scan on price_spans s on BOTH $4 branches and never seq-scans
    price_spans — the per-(listing, store) LATERAL descends
    price_spans_pkey (chain_product_id, store_id, valid_from)."""
    sql = _formatted_history_sql()
    sql = sql.replace("$1::int[]", "ARRAY[171833,176416]")
    sql = sql.replace("$2::date", "DATE '2026-12-01'")
    sql = sql.replace("$3::date", "DATE '2026-12-11'")
    sql = sql.replace("$5::bool", "true")
    branches = {
        "NULL $4": sql.replace("$4::int[]", "NULL"),
        "non-NULL $4": sql.replace("$4::int[]", "ARRAY[100776]"),
    }

    async def explain(literal_sql):
        import asyncpg

        conn = await asyncpg.connect(v2_dsn)
        try:
            await conn.execute("SET enable_seqscan = off")
            rows = await conn.fetch("EXPLAIN " + literal_sql)
            return "\n".join(r[0] for r in rows)
        finally:
            await conn.close()

    for label, literal_sql in branches.items():
        plan = asyncio.run(explain(literal_sql))
        assert re.search(r"Index (Only )?Scan using \w+ on price_spans s", plan), (
            f"main descent does not use an index scan on price_spans s "
            f"({label}):\n{plan}"
        )
        assert "Seq Scan on price_spans" not in plan, (
            f"main descent seq-scans price_spans ({label}):\n{plan}"
        )
