"""#544: national fallback for non-grocery chains in town-scoped /v2/search/.

Edge cases beyond the device-before-case fixture in
tests/test_search_store_identity_425.py::test_electronics_national_device_before_case:

- an eligible local/nearby offer suppresses the national fallback;
- an explicit accessory query keeps the accessory intent;
- category validation (unknown -> 422) and category x chains intersection;
- duplicate EANs merge the local and national offers (no duplicates, no
  grocery leakage);
- the hr missions-data.ts probe terms never crash the route.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.routers import v2
from tests.test_search_store_identity_425 import (
    CHAIN_IDS,
    EAN,
    ELE_DATE,
    SECOND_EAN,
    THIRD_EAN,
    SearchDB,
    STORES,
)

# A second bigbang store, this one IN Đakovo — the local eligible offer that
# must suppress the national fallback (guide edge case 1).
STORES[17] = {"store_code": "BBDAK", "chain_code": "bigbang", "town_name": "Đakovo"}


@pytest.fixture
def search(monkeypatch):
    db = SearchDB()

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


def _electronics(db, rows, extra_products=()):
    db.electronics = True
    db.electronics_products = [
        (1, EAN, "Apple iPhone 15", 101, CHAIN_IDS["bigbang"]),
        (2, SECOND_EAN, "Maskica za iPhone 15", 102, CHAIN_IDS["bigbang"]),
        (3, THIRD_EAN, "Samsung Galaxy S24", 103, CHAIN_IDS["bigbang"]),
        *extra_products,
    ]
    db.rows = list(rows)


def test_local_eligible_offer_suppresses_national_fallback(search):
    client, db = search
    db.locations[17] = {"store_id": 17, "nearby": False, **STORES[17]}
    _electronics(
        db,
        [
            (101, 17, ELE_DATE, "649.00", True),
            (102, 16, ELE_DATE, "9.99", True),
            (103, 16, ELE_DATE, "599.00", True),
        ],
    )
    response = _search(
        client, q="iphone 15", category="elektronika", include_store_identity=True
    )
    assert response.status_code == 200, response.text
    products = response.json()["products"]
    # The bigbang iPhone is priced locally in Đakovo (store 17): the national
    # Zagreb iPhone offer must NOT surface over the local one. The case is
    # national-only and still appears (demoted below the device).
    assert [p["ean"] for p in products] == [EAN, SECOND_EAN]
    device = products[0]
    first = device["chains"][0]
    assert first["min_price"] == 649.0
    assert first["store_id"] == 17
    assert first["offer_scope"] == "town"
    assert device["has_town_offer"] is True
    # #544 S2 convention (mirrors has_town_offer): present on town-scoped
    # rows; false for locally supplied rows, true for national-pass rows.
    assert device["national_fallback"] is False
    case = products[1]
    assert case["national_fallback"] is True


def test_national_fallback_field_convention(search):
    client, db = search
    _electronics(
        db,
        [
            (101, 16, ELE_DATE, "699.00", True),
            (102, 16, ELE_DATE, "9.99", True),
        ],
    )
    # Town scope, national-only supply: the flag is present and true.
    scoped = _search(client, q="iphone", category="elektronika")
    assert scoped.status_code == 200, scoped.text
    products = scoped.json()["products"]
    assert products
    assert all(p["national_fallback"] is True for p in products)
    # No town: the national pass never runs and the field is absent
    # (same gating as has_town_offer).
    unscoped = _search(client, q="iphone", category="elektronika", town=None)
    assert unscoped.status_code == 200, unscoped.text
    assert all("national_fallback" not in p for p in unscoped.json()["products"])


def test_explicit_accessory_query_keeps_accessories(search):
    client, db = search
    _electronics(
        db,
        [
            (101, 16, ELE_DATE, "699.00", True),
            (102, 16, ELE_DATE, "9.99", True),
        ],
    )
    response = _search(client, q="maskica za iphone", category="elektronika")
    assert response.status_code == 200, response.text
    products = response.json()["products"]
    # "maskica" is the searched head: the case is the product, not an
    # accessory to demote.
    assert [p["ean"] for p in products] == [SECOND_EAN]
    assert products[0]["chains"][0]["min_price"] == 9.99


def test_unknown_category_is_422(search):
    client, db = search
    _electronics(db, [(101, 16, ELE_DATE, "699.00", True)])
    response = _search(client, q="iphone", category="nepostojeca_kategorija")
    assert response.status_code == 422


def test_category_intersects_explicit_chains(search):
    client, db = search
    _electronics(
        db,
        [
            (101, 16, ELE_DATE, "699.00", True),
            (102, 16, ELE_DATE, "9.99", True),
        ],
    )
    # chains=other + category=elektronika share no chain: no candidates at
    # all, locally or nationally — an honest empty 200.
    response = _search(client, q="iphone", category="elektronika", chains="other")
    assert response.status_code == 200, response.text
    assert response.json()["products"] == []
    # chains=bigbang,speed169 + category=elektronika keeps only bigbang.
    both = _search(
        client, q="iphone", category="elektronika", chains="bigbang,speed169"
    )
    assert both.status_code == 200, both.text
    eans = [p["ean"] for p in both.json()["products"]]
    assert eans == [EAN, SECOND_EAN]
    for product in both.json()["products"]:
        assert {chain["chain"] for chain in product["chains"]} == {"bigbang"}


def test_duplicate_ean_merges_local_and_national_offers(search):
    client, db = search
    _electronics(
        db,
        [
            (104, 11, ELE_DATE, "649.00", True),
            (101, 16, ELE_DATE, "699.00", True),
            (102, 16, ELE_DATE, "9.99", True),
        ],
        extra_products=[(4, EAN, "Apple iPhone 15", 104, CHAIN_IDS["speed169"])],
    )
    # No category: every chain is a candidate; the speed169 Đakovo listing is
    # the local offer, bigbang fills nationally under the SAME EAN.
    response = _search(client, q="iphone 15")
    assert response.status_code == 200, response.text
    products = response.json()["products"]
    eans = [p["ean"] for p in products]
    assert eans.count(EAN) == 1  # no duplicate EANs
    device = next(p for p in products if p["ean"] == EAN)
    assert products.index(device) == 0  # device before the case
    chain_codes = {chain["chain"]: chain for chain in device["chains"]}
    assert set(chain_codes) == {"speed169", "bigbang"}
    assert chain_codes["speed169"]["min_price"] == 649.0
    assert chain_codes["bigbang"]["min_price"] == 699.0
    assert device["has_town_offer"] is True


def test_hr_probe_terms_do_not_crash(search):
    client, db = search
    _electronics(
        db,
        [
            (101, 16, ELE_DATE, "699.00", True),
            (102, 16, ELE_DATE, "9.99", True),
            (103, 16, ELE_DATE, "599.00", True),
        ],
    )
    for term in (
        "televizor",
        "tanjur",
        "lopta",
        "pelene",
        "akvarij",
        "termometar",
        "akumulator",
        "bilježnica",
    ):
        for params in ({"category": "elektronika"}, {}):
            response = _search(client, q=term, **params)
            assert response.status_code == 200, (term, params, response.text)
            assert isinstance(response.json()["products"], list)
