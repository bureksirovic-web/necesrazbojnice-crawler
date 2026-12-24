"""#683 + #753: the akcija own-history read (_HISTORY_PRICES_SQL, service/
routers/v2.py) reads cjena.price_spans in one pass per listing: the inner
query conditions on the listing only (chain_product_id) and ends with
OFFSET 0, so the planner uses the index that starts with the listing and
does not count one jump per shop. #753 moved the read from public.prices
to cjena.price_spans so the raw table's retention can be shortened; the
five parameter slots and the output columns are unchanged.

Pinned here, no-DB for the shape:

1. test_history_prices_sql_reads_spans_not_raw_prices (no DB): the
   formatted SQL reads cjena.price_spans and NEVER public.prices, keeps the
   routing marker `p.price_date >= $2::date`, the CROSS JOIN LATERAL
   descent, the five parameter slots, the $4 store filter and the
   availability rule, and keeps OFFSET 0 on the inner query.

The plan is pinned in tests/test_history_spans_parity.py
(test_history_spans_read_searches_by_listing_only); row parity of the
spans read against the legacy raw read is pinned there too (#753).
"""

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
    assert "$4::int[] IS NULL OR s.store_id = ANY($4::int[])" in sql, (
        f"$4 store filter missing: {sql}"
    )
    assert "OFFSET 0" in sql, f"inner query OFFSET 0 missing: {sql}"
