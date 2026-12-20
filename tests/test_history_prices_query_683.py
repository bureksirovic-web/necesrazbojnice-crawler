"""#683: the akcija own-history read (_HISTORY_PRICES_SQL, service/routers/
v2.py) must descend UNIQUE (chain_product_id, store_id, price_date) —
prices_chain_product_id_store_id_price_date_key — with the same
CROSS JOIN LATERAL / ORDER BY chain_product_id, store_id pattern as the
#684 freshness completeness probe (_FRESHNESS_COMPLETENESS_SQL), plus a
store-expanding LATERAL (unnest COALESCE($4, the product's own stores))
so store_id is an index condition on the unique key in BOTH $4 branches.

The legacy plain `FROM public.prices p WHERE p.chain_product_id = ANY($1)`
read let the planner take idx_prices_price_date_chain_product (price_date
leading) and filter chain_product_id per row — the same skip-scan shape
that cost 0.96-1.3 s per listing on prod for #684.

Pinned here, no-DB for the shape and against the scratch cjena_api_test DB
(cjena_ro) for the plan and row-equivalence:

1. The formatted SQL is a LATERAL descent: unnest($1) -> listing, ONE
   CROSS JOIN LATERAL over public.prices keyed by chain_product_id =
   listing.id, ORDER BY chain_product_id, store_id (index prefix).
2. All five parameters keep their exact slots and semantics: $1 listing
   ids, $2/>= date window start, $3/< date window end, $4 store filter
   (NULL = the product's own stores, any history), $5 availability flag.
3. EXPLAIN on the scratch DB uses the unique key index on BOTH store-filter
   branches — the PROD-SHAPED non-NULL $4 branch (the town request #683
   timed out on) AND the original UNFILTERED $4=NULL branch. The proof is
   deterministic on a fresh repo-seeded DB: the store-join form gives the
   unique key a store_id index condition in both branches, and CI
   provisioning (ci.yml step 4c) ANALYZEs public.prices as postgres and
   fails loudly on error — the test does not ANALYZE itself. Measured on
   PG18.6 with BOTH the 59,388-row/4-date CI seed and a 6,188-row/32-date
   homogeneous scratch: the main scan takes the unique key and never the
   price_date-leading idx_prices_price_date_chain_product.
4. The rewritten query returns EXACTLY the same rows as the legacy ANY()
   read (EXCEPT ALL symmetric, both store-filter branches), with duplicate
   $1 ids deduplicated like ANY() did.
"""

import asyncio
from datetime import date

import service.routers.v2 as v2

# The legacy (pre-#683) read, verbatim, kept here as the equivalence oracle.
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


def _formatted_history_sql() -> str:
    return v2._HISTORY_PRICES_SQL.format(eff=v2._EFF.format(a="p"))


def test_history_prices_sql_is_lateral_descent_of_unique_index():
    """Shape pin: the history read descends
    prices_chain_product_id_store_id_price_date_key via the #684 pattern —
    unnest($1) listing ids, CROSS JOIN LATERAL over public.prices keyed by
    chain_product_id = listing.id, ORDER BY chain_product_id, store_id."""
    sql = _formatted_history_sql()
    assert "CROSS JOIN LATERAL" in sql, (
        f"history read is not a LATERAL descent (planner may skip-scan the "
        f"price_date-leading index): {sql}"
    )
    assert "unnest($1::int[])" in sql, (
        f"$1 must feed the per-listing LATERAL via unnest: {sql}"
    )
    assert "chain_product_id = listing.id" in sql, (
        f"the LATERAL must key on the index leading column per listing: {sql}"
    )
    # ORDER BY matches the index prefix (chain_product_id, store_id, ...)
    # so each descent is ONE index scan, no re-sort of the history.
    order_at = sql.find("ORDER BY")
    assert order_at != -1, f"no ORDER BY in the LATERAL: {sql}"
    tail = sql[order_at:]
    assert "chain_product_id" in tail and "store_id" in tail, (
        f"ORDER BY must lead with the index columns chain_product_id, store_id: {tail}"
    )
    # Same columns and same eff expression as before.
    assert "p.chain_product_id, p.store_id, p.price_date" in sql
    assert "LEAST(COALESCE(p.regular_price, p.special_price)" in sql
    # Same parameter slots and semantics: window [>= $2, < $3), store
    # filter = ANY(COALESCE($4, the product's own stores)), availability
    # $5-or-not-false.
    for fragment in (
        "price_date >= $2::date",
        "price_date < $3::date",
        "COALESCE($4::int[],",
        "p.store_id = st.store_id",
        "$5::bool OR",
        "available IS DISTINCT FROM FALSE",
    ):
        assert fragment in sql, f"lost semantics fragment {fragment!r}: {sql}"


def test_history_prices_explains_unique_index_descent(v2_dsn):
    """Plan proof on the scratch DB, BOTH store-filter branches, with
    statistics guaranteed by provisioning: ci.yml step 4c ANALYZEs
    public.prices as postgres and fails loudly on error (cjena_ro stays
    SELECT-only; no test-side ANALYZE, nothing swallowed). The prod-shaped
    NON-NULL $4 branch (the /v2/products/<ean>/?town=... request #683
    timed out on) AND the original UNFILTERED $4=NULL branch must both
    descend prices_chain_product_id_store_id_price_date_key on the main
    scan, never the price_date-leading idx_prices_price_date_chain_product."""
    store_rows = asyncio.run(
        _fetch(
            v2_dsn,
            "SELECT store_id FROM public.prices"
            " WHERE chain_product_id = ANY($1::int[])"
            "   AND price_date >= $2::date AND price_date < $3::date"
            " GROUP BY store_id ORDER BY store_id LIMIT 2",
            [171833, 176416],
            date(2026, 12, 5),
            date(2026, 12, 17),
        )
    )
    assert store_rows, "scratch window carries no stores to filter on"
    store_filter = "ARRAY[" + ",".join(str(r["store_id"]) for r in store_rows) + "]"
    base = (
        _formatted_history_sql()
        .replace("$1::int[]", "ARRAY[171833,176416]::int[]")
        .replace("$2::date", "DATE '2026-12-05'")
        .replace("$3::date", "DATE '2026-12-17'")
        .replace("$5::bool", "true")
    )
    for label, store_literal in (
        # The prod-shaped branch: /v2/products/<ean>/?town=... carries the
        # town's NON-NULL store list.
        ("non-NULL $4", store_filter),
        # The original unfiltered branch: no town -> $4 IS NULL.
        ("$4 NULL", "NULL"),
    ):
        sql = "EXPLAIN " + base.replace("$4::int[]", f"{store_literal}::int[]")
        rows = asyncio.run(_fetch(v2_dsn, sql))
        plan = "\n".join(r["QUERY PLAN"] for r in rows)
        # Scope to the MAIN scan (alias p): the store-expansion subquery may
        # legitimately use any index to collect the product's stores.
        assert "prices_chain_product_id_store_id_price_date_key on prices p" in plan, (
            f"history read ({label}) does not descend the unique index:\n{plan}"
        )
        assert "idx_prices_price_date_chain_product on prices p" not in plan, (
            f"planner still takes the price_date-leading index ({label}):\n{plan}"
        )


def test_history_prices_rows_identical_to_legacy_read(v2_dsn):
    """Semantics proof: same rows, same columns, both store-filter
    branches, and duplicate $1 ids deduplicated exactly like ANY($1) did.
    Window covers the seeded history (2026-12-05..16 on the scratch DB)."""
    legacy = _LEGACY_HISTORY_PRICES_SQL
    new = _formatted_history_sql()
    ids = [171833, 176416]
    # Both store-filter branches of the docstring claim: $4=NULL (no town)
    # AND a NON-NULL store list (the town-shaped request #683 timed out
    # on). The store list comes from the scratch DB itself, so the filtered
    # branch always carries rows to compare.
    store_rows = asyncio.run(
        _fetch(
            v2_dsn,
            "SELECT store_id FROM public.prices"
            " WHERE chain_product_id = ANY($1::int[])"
            "   AND price_date >= $2::date AND price_date < $3::date"
            " GROUP BY store_id ORDER BY store_id",
            ids,
            date(2026, 12, 5),
            date(2026, 12, 17),
        )
    )
    assert store_rows, "scratch window carries no stores to filter on"
    filtered_stores = [r["store_id"] for r in store_rows[:2]]
    params_cases = [
        # (store filter, availability) -> (legacy args, new args)
        (None, True),
        (None, False),
        (filtered_stores, True),
        (filtered_stores, False),
    ]
    unfiltered_counts: dict[bool, int] = {}
    for store_ids, unavailable in params_cases:
        old_rows = asyncio.run(
            _fetch(
                v2_dsn,
                legacy,
                ids,
                date(2026, 12, 5),
                date(2026, 12, 17),
                store_ids,
                unavailable,
            )
        )
        new_rows = asyncio.run(
            _fetch(
                v2_dsn,
                new,
                ids,
                date(2026, 12, 5),
                date(2026, 12, 17),
                store_ids,
                unavailable,
            )
        )
        assert old_rows, f"scratch window empty for {store_ids}/{unavailable}"
        key = lambda r: (  # noqa: E731
            r["chain_product_id"],
            r["store_id"],
            r["price_date"],
            r["eff_price"],
        )
        assert sorted(map(key, old_rows)) == sorted(map(key, new_rows)), (
            f"row sets differ for store_ids={store_ids}, unavailable={unavailable}"
        )
        if store_ids is None:
            unfiltered_counts[unavailable] = len(old_rows)
        else:
            # The filtered branch must actually filter: every returned row
            # is in the list, and the list is a strict subset of the
            # unfiltered history (the window spans more stores).
            assert all(r["store_id"] in store_ids for r in old_rows), (
                f"store filter leaked rows outside {store_ids}"
            )
            if len(store_rows) > len(filtered_stores):
                # Only meaningful when the window spans more stores than
                # the filter; a two-store window is the full history.
                assert len(old_rows) < unfiltered_counts[unavailable], (
                    f"store filter {store_ids} returned the full history "
                    f"({len(old_rows)} rows) — branch not filtering"
                )
    # Duplicate $1 ids: ANY($1) deduplicated; the unnest read must too.
    dup_rows = asyncio.run(
        _fetch(
            v2_dsn,
            new,
            [171833, 171833],
            date(2026, 12, 5),
            date(2026, 12, 17),
            None,
            True,
        )
    )
    single_rows = asyncio.run(
        _fetch(
            v2_dsn,
            new,
            [171833],
            date(2026, 12, 5),
            date(2026, 12, 17),
            None,
            True,
        )
    )
    assert len(dup_rows) == len(single_rows), (
        f"duplicate $1 ids repeated history rows: {len(dup_rows)} vs {len(single_rows)}"
    )


async def _fetch(dsn: str, sql: str, *args):
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        return [dict(r) for r in await conn.fetch(sql, *args)]
    finally:
        await conn.close()
