"""#772: a far shop is never called a shop in town.

The national fallback's store ids must join the price scope only
together with their locations. When the national pass finds no new
product (or is cancelled), the far shop's price must not leak into
the town-scoped answer as a ``town`` offer.
"""

import pytest
from asyncpg import QueryCanceledError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.routers import v2
from tests.test_search_store_identity_425 import (
    CHAIN_IDS,
    EAN,
    ELE_DATE,
    SECOND_EAN,
    SearchDB,
    STORES,
)

# A bigbang store IN Đakovo — the real town shop.
STORES[17] = {"store_code": "BBDAK", "chain_code": "bigbang", "town_name": "Đakovo"}
# A bigbang store in a neighbouring town — the nearby shop.
STORES[18] = {"store_code": "BBOSI", "chain_code": "bigbang", "town_name": "Osijek"}


class NationalScopeDB(SearchDB):
    def __init__(self):
        super().__init__()
        self.cancel_national_match = False

    async def fetch(self, sql, *args, **kwargs):
        if self.cancel_national_match and "AS score" in sql:
            scope_stores = None
            for arg in args[3:]:
                if isinstance(arg, list) and arg and isinstance(arg[0], int):
                    scope_stores = set(arg)
                    break
            # The national candidate set carries the far store (16) and
            # not the town store (17); the local pass carries only 17.
            if scope_stores and 16 in scope_stores and 17 not in scope_stores:
                raise QueryCanceledError
        return await super().fetch(sql, *args, **kwargs)


@pytest.fixture
def search(monkeypatch):
    db = NationalScopeDB()

    async def town_scope(town, chains, meta):
        return v2._TownOfferScope({"town_has_mapping": False}, db.locations, chains)

    async def chain_codes():
        return {1: "speed169", 2: "other", 3: "bigbang"}

    async def lemma_lookup(_db):
        return {}

    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_product_store_scope", town_scope)
    monkeypatch.setattr(v2, "_chain_id_to_code", chain_codes)
    monkeypatch.setattr(v2._lemma_lookup, "ensure_loaded", lemma_lookup)
    monkeypatch.setattr(v2._lemma_lookup, "listings_ready", lambda: False)
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client, db


def _search(client, *, town="djakovo", **params):
    query = {"q": "iphone", "date": ELE_DATE.isoformat(), **params}
    if town is not None:
        query["town"] = town
    return client.get("/v2/search/", params=query)


def _electronics(db, rows):
    db.electronics = True
    db.electronics_products = [
        (1, EAN, "Apple iPhone 15", 101, CHAIN_IDS["bigbang"]),
        (2, SECOND_EAN, "Maskica za iPhone 15", 102, CHAIN_IDS["bigbang"]),
    ]
    db.rows = list(rows)


def test_town_match_with_far_only_chain_keeps_far_price_out(search):
    client, db = search
    db.locations = {17: {"store_id": 17, "nearby": False, **STORES[17]}}
    # The town shop sells the iPhone for 649; the far shop for 599.
    _electronics(
        db,
        [
            (101, 17, ELE_DATE, "649.00", True),
            (101, 16, ELE_DATE, "599.00", True),
        ],
    )
    response = _search(
        client, q="iphone 15", category="elektronika", include_store_identity=True
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [p["ean"] for p in body["products"]] == [EAN]
    product = body["products"][0]
    assert product["has_town_offer"] is True
    assert product["national_fallback"] is False
    assert len(product["chains"]) == 1
    first = product["chains"][0]
    # Only the real town shop: the far, cheaper price is not in the answer.
    assert first["min_price"] == 649.0
    assert first["store_id"] == 17
    assert first["offer_scope"] == "town"
    assert first["town_name"] == "Đakovo"


def test_nearby_only_match_is_not_a_town_offer(search):
    client, db = search
    db.locations = {
        18: {"store_id": 18, "nearby": True, "distance_m": 5_000, **STORES[18]}
    }
    _electronics(
        db,
        [
            (101, 18, ELE_DATE, "649.00", True),
            (101, 16, ELE_DATE, "599.00", True),
        ],
    )
    response = _search(
        client, q="iphone 15", category="elektronika", include_store_identity=True
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [p["ean"] for p in body["products"]] == [EAN]
    product = body["products"][0]
    assert product["has_town_offer"] is False
    assert len(product["chains"]) == 1
    first = product["chains"][0]
    assert first["min_price"] == 649.0
    assert first["store_id"] == 18
    assert first["offer_scope"] == "nearby"
    assert first["town_name"] == "Osijek"


def test_cancelled_national_match_keeps_town_result(search):
    client, db = search
    db.locations = {17: {"store_id": 17, "nearby": False, **STORES[17]}}
    _electronics(
        db,
        [
            (101, 17, ELE_DATE, "649.00", True),
            (101, 16, ELE_DATE, "599.00", True),
        ],
    )
    db.cancel_national_match = True
    response = _search(
        client, q="iphone 15", category="elektronika", include_store_identity=True
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["degraded"] is True
    assert [p["ean"] for p in body["products"]] == [EAN]
    product = body["products"][0]
    assert product["has_town_offer"] is True
    assert len(product["chains"]) == 1
    first = product["chains"][0]
    assert first["min_price"] == 649.0
    assert first["store_id"] == 17
    assert first["offer_scope"] == "town"
    assert first["town_name"] == "Đakovo"


def test_national_pass_finding_a_new_product_is_nearby(search):
    client, db = search
    _electronics(
        db,
        [
            (101, 16, ELE_DATE, "699.00", True),
            (102, 16, ELE_DATE, "9.99", True),
        ],
    )
    response = _search(
        client, q="iphone", category="elektronika", include_store_identity=True
    )
    assert response.status_code == 200, response.text
    products = response.json()["products"]
    assert [p["ean"] for p in products] == [EAN, SECOND_EAN]
    first = products[0]["chains"][0]
    assert first["min_price"] == 699.0
    assert first["store_id"] == 16
    assert first["offer_scope"] == "nearby"
    assert first["town_name"] == "Zagreb"
    assert products[0]["has_town_offer"] is False
    assert products[0]["national_fallback"] is True
