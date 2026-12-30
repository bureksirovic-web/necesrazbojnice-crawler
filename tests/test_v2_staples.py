"""Regression coverage for the home grid's batched town search."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from asyncpg import QueryCanceledError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.routers import v2

HOME_TERMS = ("mlijeko", "kruh", "jaja", "ulje", "šećer", "brašno", "kava", "sol")


def _first_priced_tile(products):
    for product in products:
        offers = [
            offer
            for offer in product["chains"]
            if offer["min_price"] is not None and offer["price_date"] is not None
        ]
        if offers:
            cheapest = min(offers, key=lambda offer: offer["min_price"])
            return {
                "status": "hit",
                "hit": {
                    "product": {
                        "ean": product["ean"],
                        "name": product["name"]
                        if product["name"] is not None
                        else product["ean"],
                    },
                    "cheapest": {
                        "price": cheapest["min_price"],
                        "date": cheapest["price_date"],
                        "chainCode": cheapest["chain"],
                    },
                },
            }
    return {"status": "no-price"}


@pytest.mark.parametrize("town", ["zagreb", "begluci", "orahovica", "does-not-exist"])
def test_staples_matches_home_grid(client, town, monkeypatch):
    expected = []
    for query in HOME_TERMS:
        search = client.get(
            "/v2/search/", params={"q": query, "town": town, "limit": 24}
        )
        if town == "does-not-exist":
            assert search.status_code == 404
            expected.append({"status": "no-price"})
        else:
            assert search.status_code == 200
            assert not search.json().get("degraded")
            expected.append(_first_priced_tile(search.json()["products"]))

    db = v2._v2db()
    statements = []
    fetch = db.fetch

    async def counted_fetch(sql, *args, **kwargs):
        statements.append(sql)
        return await fetch(sql, *args, **kwargs)

    monkeypatch.setattr(db, "fetch", counted_fetch)
    response = client.get("/v2/staples", params={"town": town})
    assert response.status_code == 200, response.text
    assert response.json() == {"town": town, "tiles": expected, "outage": False}
    # One batch for the whole grid, never one per tile; the listings it finds
    # may ask for their reviewed pack sizes once.
    packs = [sql for sql in statements if "WITH scope AS MATERIALIZED" not in sql]
    assert len(statements) - len(packs) == 1
    assert len(packs) <= 1
    assert all("FROM cjena.offer_pack_active" in sql for sql in packs)
    if town == "zagreb":
        # The seeded prices are found: this comparison is not one of two
        # empty grids.
        assert any(tile["status"] == "hit" for tile in expected)


def test_staples_filters_each_store_before_choosing_minimum(monkeypatch):
    async def batch(sql, town, today, *args, **kwargs):
        stale = today - timedelta(days=8)
        cutoff = today - timedelta(days=7)
        return [
            {
                "matches": [(0, 1, 3)],
                "products": [(1, "3858001000003", None, "Mlijeko", 1, "L", None)],
                "listings": [
                    (10, 2, 1, "milk", "Mlijeko", None, None, "L", "1", "lidl")
                ],
                "offers": [
                    (10, 1, stale, 1, 1, None, None, None, None, None, None),
                    (10, 2, today, 2, 4, 2, None, None, None, "Club", None),
                    (10, 3, cutoff, 3, 3, None, None, None, None, None, None),
                ],
            }
        ]

    db = AsyncMock()
    db.fetch.side_effect = batch
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    tile = asyncio.run(v2.staples("zagreb")).tiles[0]
    assert tile.status == "hit"
    assert tile.hit.cheapest.price == 3
    db.fetch.assert_awaited_once()


def test_staples_openapi():
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    operation = app.openapi()["paths"]["/v2/staples"]["get"]
    assert {param["name"] for param in operation["parameters"]} == {"town", "profile"}
    assert next(p for p in operation["parameters"] if p["name"] == "town")["required"]
    responses = operation["responses"]
    assert set(responses) == {"200", "422", "503"}
    assert responses["200"]["content"]["application/json"]["schema"]["$ref"]


@pytest.mark.parametrize(
    "params", [{}, {"town": " "}, {"town": "zagreb", "profile": "other"}]
)
def test_staples_rejects_invalid_input_without_querying(params, monkeypatch):
    def unexpected_db():
        pytest.fail("invalid inputs should be rejected before database access")

    monkeypatch.setattr(v2, "_v2db", unexpected_db)
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        assert client.get("/v2/staples", params=params).status_code == 422


def test_staples_timeout_is_retryable(client, monkeypatch):
    async def timeout(*args, **kwargs):
        raise QueryCanceledError()

    monkeypatch.setattr(v2._v2db(), "fetch", timeout)
    response = client.get("/v2/staples", params={"town": "zagreb"})
    assert response.status_code == 503


def test_staples_selects_first_usable_price_and_breaks_chain_ties_by_code():
    products = [
        {"ean": "unpriced", "chains": [{"min_price": 0.1, "price_date": None}]},
        {
            "ean": "first",
            "name": None,
            "chains": [
                {"chain": "konzum", "min_price": 1.99, "price_date": "2026-12-01"},
                {"chain": "lidl", "min_price": 1.99, "price_date": "2026-12-06"},
            ],
        },
        {
            "ean": "cheaper",
            "chains": [
                {"chain": "lidl", "min_price": 0.90, "price_date": "2026-12-06"},
            ],
        },
    ]
    assert v2._first_priced_staple(products).model_dump(mode="json") == {
        "status": "hit",
        "hit": {
            "product": {"ean": "first", "name": "first"},
            "cheapest": {"chainCode": "konzum", "date": "2026-12-01", "price": 1.99},
        },
    }


def test_staples_ignores_reviewed_wholesale_pack(monkeypatch):
    """#679. A reviewed wholesale case never becomes the tile's cheapest price."""
    from service.product_facts import OfferPack

    async def batch(sql, town, today, *args, **kwargs):
        return [
            {
                "matches": [(0, 1, 3)],
                "products": [(1, "3858001000003", None, "Mlijeko", 1, "L", None)],
                "listings": [
                    (10, 1, 1, "milk-case", "Mlijeko", None, None, "L", "1", "lidl"),
                    (11, 1, 1, "milk", "Mlijeko", None, None, "L", "1", "lidl"),
                ],
                "offers": [
                    (10, 1, today, 1, 1, None, None, None, None, None, None),
                    (11, 1, today, 3, 3, None, None, None, None, None, None),
                ],
            }
        ]

    async def reviewed(cp_ids):
        assert {10, 11} <= set(cp_ids)
        return {10: OfferPack(10, "volume", 1, 6, 3, True, "rule", False, None, "test")}

    db = AsyncMock()
    db.fetch.side_effect = batch
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_reviewed_packs", reviewed)
    tile = asyncio.run(v2.staples("zagreb")).tiles[0]
    assert tile.status == "hit"
    assert tile.hit.cheapest.price == 3


def test_staples_passes_reviewed_packs_to_assembly(monkeypatch):
    """#716: the tile aggregation sees the same reviewed packs the
    eligibility filter used (packs_by_cp reaches _assemble_products)."""
    from service.product_facts import OfferPack

    async def batch(sql, town, today, *args, **kwargs):
        return [
            {
                "matches": [(0, 1, 3)],
                "products": [(1, "3858001000003", None, "Mlijeko", 1, "L", None)],
                "listings": [
                    (10, 1, 1, "milk-case", "Mlijeko", None, None, "L", "1", "lidl"),
                    (11, 1, 1, "milk", "Mlijeko", None, None, "L", "1", "lidl"),
                ],
                "offers": [
                    (10, 1, today, 1, 1, None, None, None, None, None, None),
                    (11, 1, today, 3, 3, None, None, None, None, None, None),
                ],
            }
        ]

    packs = {10: OfferPack(10, "volume", 1, 6, 3, True, "rule", False, None, "test")}

    async def reviewed(cp_ids):
        assert {10, 11} <= set(cp_ids)
        return packs

    captured: dict = {}
    real_assemble = v2._assemble_products

    def assemble(*args, **kwargs):
        captured.update(kwargs)
        return real_assemble(*args, **kwargs)

    db = AsyncMock()
    db.fetch.side_effect = batch
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_reviewed_packs", reviewed)
    monkeypatch.setattr(v2, "_assemble_products", assemble)
    tile = asyncio.run(v2.staples("zagreb")).tiles[0]
    assert tile.status == "hit"
    assert tile.hit.cheapest.price == 3
    assert captured.get("packs_by_cp") == packs
