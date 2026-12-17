"""Typed basket response (crawler#596) — every pick a validated model.

POST /v2/basket/lines answers with ``BasketLinesResponse``: nested Pydantic
models for stores, lines, chosen offers, suggestions, nearby offers, ranking
and split. DECISION (comment 7675017249): ``conditional`` is True iff the
diacritic-folded lowercased ``special_sale_type`` contains a loyalty/coupon
token (kartica, card, vjeran, loyalty, club, coupon, voucher, bonus, plus,
gratis, poklon, 1+1, 2+1, 3+1, n+1); ordinary ``is_special`` discounts stay
conditional=False. A ``complete=True`` store must carry a non-null total.
"""

from __future__ import annotations

import asyncio
import copy
from decimal import Decimal

import pytest
from pydantic import ValidationError

import service.basket_lines as bl
from tests.test_basket_lines import _make_client


def _lidl_client(monkeypatch, matches=None):
    """The guide fixture: fakestown, Lidl store_id=1, product id=10
    ean="111", listing id=100 product_id=10 "BRAŠNO 500 g" @ 1.40."""
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown"}
    store = {"store_id": 1, "chain_code": "lidl"}
    products = [{"id": 10, "ean": "111"}]
    chain_products = [{"id": 100, "product_id": 10, "name": "BRAŠNO 500 g"}]
    return _make_client(
        monkeypatch,
        town,
        [store],
        products,
        chain_products,
        {100: {1: Decimal("1.40")}},
        matches or {},
    )


def test_basket_offer_identity_and_complete_total(monkeypatch):
    client = _lidl_client(monkeypatch)
    response = client.post(
        "/v2/basket/lines",
        json={"town": "fakestown", "lines": [{"ean": "111", "qty": 2}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()

    # The payload validates against the typed response model as-is.
    validated = bl.BasketLinesResponse.model_validate(body)
    assert validated.stores[0].complete is True

    store = body["stores"][0]
    assert store["complete"] is True
    assert store["total"] == 2.80
    line = store["lines"][0]
    assert line["missing"] is False
    assert line["price"] == 2.80
    chosen = line["chosen"]
    assert chosen["store_id"] == 1
    assert chosen["chain_product_id"] == 100
    assert chosen["price"] == 1.40
    assert chosen["conditional"] is False
    assert chosen["wholesale_case"] is False

    # complete=True requires a non-null total on each store.
    broken = copy.deepcopy(body)
    broken["stores"][0]["total"] = None
    with pytest.raises(ValidationError):
        bl.BasketLinesResponse.model_validate(broken)


def test_fuzzy_suggestion_carries_identity_and_price(monkeypatch):
    """Fuzzy "brasnno": the suggestion carries the same listing identity and
    €1.40, while the line stays missing and the ranking stays empty."""
    client = _lidl_client(monkeypatch, matches={("brasnno", True): [(10, 0.9)]})
    response = client.post(
        "/v2/basket/lines",
        json={"town": "fakestown", "lines": [{"query": "brasnno"}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stores"][0]["missing"] == [0]
    assert body["ranking"] == []
    assert body["ambiguous"][0]["suggestions"] == [
        {
            "ean": "111",
            "name": "BRAŠNO 500 g",
            "pack": "0,5 kg",
            "pack_quantity": 0.5,
            "pack_count": 1,
            "unit": "kg",
            "store_id": 1,
            "chain_product_id": 100,
            "price": 1.40,
            "conditional": False,
            "wholesale_case": False,
        }
    ]


def test_shared_quotes_preserve_each_winning_store_identity(monkeypatch):
    """Two stores share one quote group; each store's chosen keeps its OWN
    store_id while the listing identity (chain_product_id) is shared."""
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown"}
    stores = [
        {"store_id": 1, "chain_code": "lidl"},
        {"store_id": 2, "chain_code": "lidl"},
    ]
    products = [{"id": 10, "ean": "111"}]
    chain_products = [{"id": 100, "product_id": 10, "name": "BRAŠNO 500 g"}]
    client = _make_client(
        monkeypatch,
        town,
        stores,
        products,
        chain_products,
        {100: {1: Decimal("1.40"), 2: Decimal("1.40")}},
        {},
    )
    response = client.post(
        "/v2/basket/lines",
        json={"town": "fakestown", "lines": [{"ean": "111", "qty": 1}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    by_store = {s["store_id"]: s for s in body["stores"]}
    assert set(by_store) == {1, 2}
    for sid in (1, 2):
        chosen = by_store[sid]["lines"][0]["chosen"]
        assert chosen["store_id"] == sid
        assert chosen["chain_product_id"] == 100
        assert chosen["price"] == 1.40
        assert by_store[sid]["total"] == 1.40
    assert body["ranking"] == [
        {"store_id": 1, "total": 1.40},
        {"store_id": 2, "total": 1.40},
    ]


def test_conditional_and_wholesale_offers_cannot_win_retail(monkeypatch):
    """A loyalty-card listing and a wholesale case lose to the ordinary
    retail listing of the same EAN in the same store — even when cheaper.
    With only a conditional offer left, it wins and is flagged."""
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown"}
    stores = [
        {"store_id": 1, "chain_code": "lidl"},
        {"store_id": 2, "chain_code": "lidl"},
    ]
    products = [{"id": 10, "ean": "111"}]
    chain_products = [
        {"id": 100, "product_id": 10, "name": "BRAŠNO 500 g"},
        # Cheaper, but a loyalty-card (conditional) quote.
        {"id": 101, "product_id": 10, "name": "BRAŠNO 500 g"},
        # Cheapest overall: a wholesale case (gastro + case marker).
        {"id": 102, "product_id": 10, "name": "BRAŠNO 500 g GASTRO 4/1"},
    ]
    client = _make_client(
        monkeypatch,
        town,
        stores,
        products,
        chain_products,
        {
            100: {1: Decimal("1.50")},
            # Store 2 only carries the conditional offer.
            101: {
                1: {
                    "eff_price": Decimal("1.20"),
                    "special_sale_type": "VJERNOSTNA KARTICA",
                },
                2: {
                    "eff_price": Decimal("1.20"),
                    "special_sale_type": "2+1 BESPLATNO",
                },
            },
            102: {1: Decimal("0.90")},
        },
        {},
    )
    response = client.post(
        "/v2/basket/lines",
        json={"town": "fakestown", "lines": [{"ean": "111", "qty": 1}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    by_store = {s["store_id"]: s for s in body["stores"]}

    # Store 1: the ordinary retail listing (1.50) beats the cheaper
    # conditional (1.20) and wholesale (0.90) offers.
    chosen = by_store[1]["lines"][0]["chosen"]
    assert chosen["chain_product_id"] == 100
    assert chosen["price"] == 1.50
    assert chosen["conditional"] is False
    assert chosen["wholesale_case"] is False
    assert by_store[1]["total"] == 1.50

    # Store 2: only the conditional offer exists — it wins, flagged.
    chosen2 = by_store[2]["lines"][0]["chosen"]
    assert chosen2["chain_product_id"] == 101
    assert chosen2["price"] == 1.20
    assert chosen2["conditional"] is True
    assert chosen2["wholesale_case"] is False
    assert by_store[2]["total"] == 1.20


def test_nearby_suggestion_and_cell_mirror_agree(monkeypatch):
    """The unknown-EAN nearby suggestion (canonical list) and the line's
    cell mirror carry the same offer identity, and neither contributes to
    the store totals (the store stays incomplete/total=None)."""
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown", "lat": 45.0, "lon": 18.0}
    stores = [{"store_id": 1, "chain_code": "lidl", "distance_m": 100.0}]
    products = [{"id": 10, "ean": "111"}]
    chain_products = [{"id": 100, "product_id": 10, "name": "BRAŠNO 500 g"}]

    class NearbyDb:
        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql:
                return town if args[0] == town["slug"] else None
            return None

        async def fetch(self, sql, *args):
            if "cjena.store_town" in sql:
                return stores
            if "earth_box" in sql:
                radius, lat, lon = args
                return [s for s in stores if s.get("distance_m", 0) <= radius]
            if "public.products" in sql and "ean = ANY" in sql:
                return [p for p in products if p["ean"] in args[0]]
            if "public.products" in sql:
                ids = set(args[0])
                return [p for p in products if p["id"] in ids]
            if "public.chain_products" in sql:
                pids = set(args[0])
                return [cp for cp in chain_products if cp["product_id"] in pids]
            # No in-scope price row: the EAN line stays unresolved in scope
            # so the nearby fallback fires (current_store_prices -> []).
            return []

    import service.routers.v2 as v2mod

    async def fake_nearby(scope, key_by_listing, latest, date, include_unavailable):
        # One offer 4 km away on a store outside the list's scope.
        return [
            {
                "chain_product_id": 100,
                "store_id": 7,
                "eff_price": Decimal("1.30"),
                "special_sale_type": "AKCIJA",
            }
        ]

    monkeypatch.setattr(v2mod, "_v2db", lambda: NearbyDb())
    monkeypatch.setattr(v2mod, "_nearby_prices_for_missing", fake_nearby)

    class NearbyScope:
        stores = {1: {"store_id": 1, "chain_code": "lidl", "distance_m": 100.0}}

        async def nearby_stores(self):
            return {
                7: {
                    "store_id": 7,
                    "chain_code": "spar",
                    "store_code": "S7",
                    "town_name": "Fakestown",
                    "distance_m": 4000.0,
                }
            }

    monkeypatch.setattr(v2mod, "_TownOfferScope", lambda *a, **k: NearbyScope())

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    client = TestClient(app)
    response = client.post(
        "/v2/basket-lines/?town=fakestown&radius_km=20",
        json={"lines": [{"ean": "111", "qty": 1}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    store = body["stores"][0]
    line = store["lines"][0]
    # Nearby never contributes to totals: store stays incomplete.
    assert line["missing"] is True
    assert store["complete"] is False
    assert store["total"] is None
    assert body["ranking"] == []
    mirror = line["nearby"]
    canonical = body["nearby_suggestions"][0]
    for key in (
        "chain",
        "store_code",
        "town_name",
        "distance_km",
        "price",
        "offer_scope",
        "store_id",
        "chain_product_id",
        "conditional",
        "wholesale_case",
    ):
        assert mirror[key] == canonical[key], key
    assert mirror["store_id"] == 7
    assert mirror["chain_product_id"] == 100
    assert mirror["price"] == 1.30
    assert mirror["conditional"] is False  # plain AKCIJA is not conditional
    assert canonical["line"] == 0
    assert canonical["ean"] == "111"


def test_openapi_200_references_basket_lines_response():
    from service.main import app

    spec = app.openapi()
    post = spec["paths"]["/v2/basket/lines"]["post"]
    schema = post["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema.get("$ref", "").endswith("/BasketLinesResponse")
    assert "BasketLinesResponse" in spec["components"]["schemas"]


def test_conditional_token_ruling():
    """DECISION (comment 7675017249): the exact token set, diacritic-folded."""
    assert bl._is_conditional_sale("Vjerna KArtica") is True
    assert bl._is_conditional_sale("2+1") is True
    assert bl._is_conditional_sale("BESPLATNO — POKON") is False
    assert bl._is_conditional_sale("Poklon uz kupnju") is True
    assert bl._is_conditional_sale("AKCIJA") is False
    assert bl._is_conditional_sale("Akcija") is False
    assert bl._is_conditional_sale(None) is False
    assert bl._is_conditional_sale(" Loyalty Club ") is True


def test_basket_timeout_group_maps_to_503_not_500():
    """cjena-crawler#638 (Luna FIX): a basket TaskGroup blowup driven by the
    server statement_timeout is a transient 503 even when the cancelled
    statement (QueryCanceledError) is mixed with bare TimeoutError siblings —
    the old guard re-raised that mix as a 500, which is what loaded CI runners
    hit on the seeded trgm queries."""
    from asyncpg import QueryCanceledError

    # Pure cancellation -> timeout (503).
    assert bl._basket_group_is_timeout(ExceptionGroup("g", [QueryCanceledError("c")]))
    # Cancellation + bare TimeoutError siblings -> still timeout (503). This is
    # the case the old `split(QueryCanceledError)[1] is None` guard missed.
    assert bl._basket_group_is_timeout(
        ExceptionGroup("g", [QueryCanceledError("c"), TimeoutError("t")])
    )
    # Luna #640 r2: a cancelled sibling (asyncio.CancelledError) mixed with the
    # query timeout is still timeout-driven -> 503, not an unhandled 500.
    # CancelledError is a BaseException, so the TaskGroup surfaces a
    # BaseExceptionGroup — the classifier must accept that too.
    assert bl._basket_group_is_timeout(
        BaseExceptionGroup(
            "g", [QueryCanceledError("c"), TimeoutError("t"), asyncio.CancelledError()]
        )
    )
    assert bl._basket_group_is_timeout(
        BaseExceptionGroup("g", [asyncio.CancelledError(), TimeoutError("t")])
    )
    # A genuine non-timeout error -> re-raised (500).
    assert not bl._basket_group_is_timeout(
        ExceptionGroup("g", [QueryCanceledError("c"), ValueError("v")])
    )
    assert not bl._basket_group_is_timeout(ExceptionGroup("g", [ValueError("v")]))
