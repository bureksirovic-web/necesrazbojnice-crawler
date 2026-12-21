"""RC4-T7 (cjena-crawler#288): basket-lines per-request read budget.

One overall per-request budget for ``basket_lines_response`` (all reads,
Astra E amendment): a stalled read cancels the whole request into a 503
carrying ``Retry-After: 2``, and the five direct fetches in
``_line_listing_data`` / ``_ean_line_prices`` carry the transaction-local
``statement_timeout = 5000`` override (sized by RC4-T0, hr#1338).

Offline by construction: the same FakeV2Db + helper-stub pattern as
tests/test_basket_lines.py::_make_client, on the real v2 router. The
stall test exercises the COMPLETE request through the route with a fake DB
that stalls the second ``public.products`` listing read (line 1's read,
inside the TaskGroup) — not just a recorded ``set_config``.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from decimal import Decimal

from asyncpg import QueryCanceledError
from fastapi import FastAPI
from fastapi.testclient import TestClient

import service.basket_lines as bl
import service.routers.v2 as v2mod
from service.config import settings
from service.ratelimit import SlidingWindowRateLimiter

TOWN = {
    "id": 1,
    "slug": "fakestown",
    "name": "Fakestown",
    "lat": 45.0,
    "lon": 18.0,
}
STORES = [
    {
        "store_id": 1,
        "chain_code": "lidl",
        "store_code": "S1",
        "address": "Ulica 1",
        "lat": 45.0,
        "lon": 18.0,
    },
    {
        "store_id": 2,
        "chain_code": "spar",
        "store_code": "S2",
        "address": "Ulica 2",
        "lat": 45.1,
        "lon": 18.1,
    },
]
PRODUCTS = [
    {"id": 10, "ean": "111", "name": None},
    {"id": 40, "ean": "444", "name": None},
]
CHAIN_PRODUCTS = [
    {
        "id": 100,
        "product_id": 10,
        "code": "c10",
        "name": "MLIJEKO 2,4 L",
        "unit": "L",
        "quantity": "2,4",
    },
    {
        "id": 400,
        "product_id": 40,
        "code": "c40",
        "name": "KRUH",
        "unit": "kg",
        "quantity": "0,5",
    },
]
PRICES = {100: {1: Decimal("2.40")}, 400: {2: Decimal("1.20")}}
MATCHES = {"mlijeko": [(10, 0.9)], "kruh": [(40, 0.8)]}
LINES = [{"query": "mlijeko", "amount": 2}, {"query": "kruh"}]
# #679 eligibility window: the fake quote must be recent (<= 7 days old),
# the same convention as tests/test_basket_lines.py on main.
RECENT_PRICE_DATE = date.today() - timedelta(days=1)


def _make_timeout_client(
    monkeypatch, *, stall_second_products_read=False, cancel_products_reads=False
):
    """A TestClient on the real v2 router with a recording fake pool.

    ``fetch`` accepts and records ``set_config`` kwargs; when
    ``stall_second_products_read`` is set, the SECOND ``public.products``
    fetch (line 1 "kruh"'s listing read, inside the TaskGroup) stalls for
    2 s — far past the test's 0.2 s request budget. When
    ``cancel_products_reads`` is set, EVERY per-line ``public.products``
    listing read raises ``QueryCanceledError`` — the asyncpg pool-
    cancellation shape (e.g. a DB-side statement_timeout cancel) that
    reaches the handler as an ExceptionGroup inside the TaskGroup.

    Returns ``(client, set_config_calls, lemma_set_config_calls)``; the
    last list holds only the ``set_config`` entries recorded on
    ``public.product_name_lemmas`` fetches.
    """
    products_reads = 0
    set_config_calls: list[tuple[str, str]] = []
    lemma_set_config_calls: list[tuple[str, str]] = []

    class FakeV2Db:
        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql:
                return TOWN if args[0] == TOWN["slug"] else None
            return None

        async def fetch(self, sql, *args, set_config=()):
            nonlocal products_reads
            if set_config:
                set_config_calls.extend(set_config)
                if "public.product_name_lemmas" in sql:
                    lemma_set_config_calls.extend(set_config)
            if "cjena.store_town" in sql:
                return STORES
            if "public.products" in sql and "ean = ANY" in sql:
                ean = args[0][0]
                return [p for p in PRODUCTS if p["ean"] == ean]
            if "public.products" in sql:
                products_reads += 1
                if cancel_products_reads:
                    raise QueryCanceledError(
                        "canceling statement due to statement timeout"
                    )
                if stall_second_products_read and products_reads == 2:
                    await asyncio.sleep(2.0)
                ids = set(args[0])
                return [p for p in PRODUCTS if p["id"] in ids]
            if "public.chain_products" in sql:
                pids = set(args[0])
                return [cp for cp in CHAIN_PRODUCTS if cp["product_id"] in pids]
            return []

    async def fake_matched(q, limit, chain_ids, fuzzy, **kwargs):
        return MATCHES.get((q, fuzzy), MATCHES.get(q, []))[:limit]

    async def fake_latest(cp_ids, date, store_ids, include_unavailable=False):
        rows = []
        for cp_id in cp_ids:
            for sid, price in PRICES.get(cp_id, {}).items():
                if store_ids is None or sid in store_ids:
                    fields = price if isinstance(price, dict) else {"eff_price": price}
                    rows.append(
                        {
                            "chain_product_id": cp_id,
                            "store_id": sid,
                            "price_date": RECENT_PRICE_DATE,
                            **fields,
                        }
                    )
        return rows

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeV2Db())
    monkeypatch.setattr(v2mod, "_search_matched_product_ids", fake_matched)
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)

    async def fake_pack_for(ids):
        # #680 offer-eligibility read: _reviewed_packs -> pack_for reads
        # through settings.get_v2_db(), NOT the fake pool; keep it offline
        # with the "no reviewed pack row" answer.
        return [None] * len(ids)

    monkeypatch.setattr(v2mod, "pack_for", fake_pack_for)
    monkeypatch.setattr(
        v2mod, "_limiter", SlidingWindowRateLimiter(settings.v2_rate_limit_per_min)
    )
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    return TestClient(app), set_config_calls, lemma_set_config_calls


async def _no_facts(ids):
    return []


async def _no_lemma_lookup(db):
    return {}


def test_stalled_second_read_returns_503_with_retry_after(monkeypatch):
    """The amended (Astra E) test: the COMPLETE request through the alias
    route with a fake DB that stalls the second listing read. The overall
    per-request budget (shrunk to 0.2 s for the test) must cancel the whole
    read phase into a 503 carrying Retry-After: 2."""
    monkeypatch.setattr(bl, "_BASKET_LINES_BUDGET_S", 0.2)
    client, _, _ = _make_timeout_client(monkeypatch, stall_second_products_read=True)

    r = client.post("/v2/basket-lines/?town=fakestown", json={"lines": LINES})

    assert r.status_code == 503, r.text
    assert r.headers["retry-after"] == "2"
    assert r.json()["detail"] == "Basket comparison timed out"


def test_direct_fetches_carry_the_5000ms_statement_timeout(monkeypatch):
    """The five direct fetches (product_rows/cp_rows/lemma_rows in
    _line_listing_data; prod_rows/cp_rows in _ean_line_prices) carry the
    transaction-local statement_timeout=5000 override; the v2 helpers and
    the store/date probes keep the pool default."""
    client, recorded, _ = _make_timeout_client(monkeypatch)

    r = client.post(
        "/v2/basket/lines",
        json={"town": "fakestown", "lines": [*LINES, {"ean": "111"}]},
    )

    assert r.status_code == 200, r.text
    # 2 query lines x (product_rows + cp_rows) + 1 EAN line x
    # (prod_rows + cp_rows) = 6 direct fetches; facts off -> no lemma read.
    assert recorded == [("statement_timeout", "5000")] * 6


def test_control_completes_well_under_the_budget(monkeypatch):
    """Successful control: the same fixture without the stall completes
    200 under the shrunk budget, with no Retry-After header."""
    monkeypatch.setattr(bl, "_BASKET_LINES_BUDGET_S", 0.2)
    client, _, _ = _make_timeout_client(monkeypatch)

    r = client.post("/v2/basket-lines/?town=fakestown", json={"lines": LINES})

    assert r.status_code == 200, r.text
    assert "retry-after" not in r.headers
    body = r.json()
    by_id = {s["store_id"]: s for s in body["stores"]}
    # store 1 priced the milk line (2,40 € x 2 = 4,80 €); bread missing.
    assert by_id[1]["lines"][0]["chosen"]["name"] == "MLIJEKO 2,4 L"
    assert by_id[1]["lines"][0]["price"] == 4.8


def test_query_canceled_error_pool_cancellation_returns_503_with_retry_after(
    monkeypatch,
):
    """RC4-T7 guide (cr#288): an asyncpg pool cancellation mid-read shows
    up as QueryCanceledError inside the per-line TaskGroup — NOT as the
    outer asyncio.timeout expiry. The handler must collapse that
    ExceptionGroup into the same 503 carrying Retry-After: 2, never a
    bare 500. Pins the ``exc.split(QueryCanceledError)[1] is None``
    branch (service/basket_lines.py) that the stall test above cannot
    reach (it exercises the outer TimeoutError path)."""
    client, _, _ = _make_timeout_client(monkeypatch, cancel_products_reads=True)

    r = client.post("/v2/basket-lines/?town=fakestown", json={"lines": LINES})

    assert r.status_code == 503, r.text
    assert r.headers["retry-after"] == "2"
    assert r.json()["detail"] == "Basket comparison timed out"


def test_facts_on_lemma_fetch_carries_the_statement_timeout(monkeypatch):
    """The facts-on (BASKET_FACTS=1) per-line ``public.product_name_lemmas``
    read in ``_line_listing_data`` carries the transaction-local
    statement_timeout=5000 override. The recording test above runs facts
    OFF, so this hunk was unpinned: reverting its ``set_config`` left the
    suite green. One lemma read per query line -> two recorded entries."""
    monkeypatch.setenv("BASKET_FACTS", "1")
    monkeypatch.setattr(bl, "facts_for", _no_facts)
    monkeypatch.setattr("service.lemma_lookup.ensure_loaded", _no_lemma_lookup)
    client, _, lemma_recorded = _make_timeout_client(monkeypatch)

    r = client.post("/v2/basket-lines/?town=fakestown", json={"lines": LINES})

    assert r.status_code == 200, r.text
    assert lemma_recorded == [("statement_timeout", "5000")] * 2


def test_budget_exhausted_inside_reviewed_pack_read_returns_503_with_retry_after(
    monkeypatch,
):
    """PR #742 round 5 (reviewer ruling): the #680 offer-eligibility read
    (``_reviewed_packs`` -> ``pack_for``, after the per-line TaskGroup)
    sits inside the ONE per-request read budget. A request that exhausts
    the budget while that read is running answers the SAME bounded error
    as the other paths: 503, ``Basket comparison timed out``,
    ``Retry-After: 2`` — never a bare 500 and never a partial price."""
    monkeypatch.setattr(bl, "_BASKET_LINES_BUDGET_S", 0.2)
    client, _, _ = _make_timeout_client(monkeypatch)

    async def slow_pack_for(ids):
        await asyncio.sleep(2.0)
        return [None] * len(ids)

    monkeypatch.setattr(v2mod, "pack_for", slow_pack_for)

    r = client.post("/v2/basket-lines/?town=fakestown", json={"lines": LINES})

    assert r.status_code == 503, r.text
    assert r.headers["retry-after"] == "2"
    assert r.json()["detail"] == "Basket comparison timed out"
