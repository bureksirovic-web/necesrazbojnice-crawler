"""Regression test for crawler#650 (Luna r1 P1): a scan whose raw UPC-E key
AND its UPC-A expansion both exist as separate products must put ONLY the
resolved product's offers in the basket — never both candidates.

Defect: GET /v2/basket/ loaded every product matching any candidate
(``all_candidates``), so when both the EAN-8 key and its expansion existed,
``ean_by_product`` carried both product ids and the one-item basket quoted
listings from BOTH products.

Fix (service/routers/v2.py basket): after resolution, ``prod_rows`` is
filtered to the SELECTED eans only, and ``ean_by_product`` is rebuilt from
the filtered rows.

Offline: FakePool pattern of tests/test_basket_dedup_113.py. The UPC-A
expansion is gated on the explicit ``format=upc_e`` detector hint (web
resolver parity, Luna r5 P2): with no format the scan stays raw-first and a
genuine EAN-8 never resolves to an unrelated expanded product. Falsification
standard: the dedup test fails (item twice, total 6.20) without the
order-preserving dedup line.

Run (from fork/): uv run pytest tests/test_basket_upce_collision_650.py -v
"""

from __future__ import annotations


import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.test_basket_dedup_113 import FakePool, _price, _store

BASKET_URL = "/v2/basket/"
TOWN = {"id": 1, "slug": "zagreb", "name": "Zagreb"}

# The collision: BOTH the raw candidate and its UPC-A expansion exist as
# separate products. Scan "03810806" yields candidates ["03810806",
# "38000001086"] (raw first — normalize_barcode keeps the 8-digit raw key
# as-is, #183; expansion verified against common.barcodes.upce_to_upca).
# The raw key matches product 101, so the scan RESOLVES on 101; without the
# fix, ean_by_product carries BOTH products and the expansion's listings
# (3.10) enter the basket's price pool alongside the raw's (2.50).
RAW_EAN = "03810806"
EXPANDED_EAN = "38000001086"


@pytest.fixture
def api(monkeypatch):
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(pool: FakePool) -> TestClient:
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


def test_basket_quotes_only_the_resolved_product(api):
    pool = FakePool(
        stores=[_store(1, "konzum", "1234", "Ilica 1")],
        products={RAW_EAN: 101, EXPANDED_EAN: 102},
        chain_products=[
            {
                "id": 100,
                "product_id": 101,
                "chain_id": 21,
                "name": "Dukat 1 L (raw key)",
            },
            {
                "id": 200,
                "product_id": 102,
                "chain_id": 21,
                "name": "Dukat 1 L (expansion)",
            },
        ],
        prices=[
            _price(100, 1, 2.50),
            _price(200, 1, 3.10),
        ],
    )
    client = api(pool)
    # format=upc_e: the web resolver tries the UPC-A expansion FIRST, so the
    # scan resolves on the expanded product 102 (3.10); the raw product 101's
    # cheaper listing (2.50) must NOT leak into the basket.
    response = client.get(
        BASKET_URL, params={"town": "zagreb", "eans": "03810806", "format": "upc_e"}
    )
    assert response.status_code == 200, response.text
    body = response.json()

    store = body["stores"][0]
    eans = [it["ean"] for it in store["items"]]
    assert eans == ["38000001086"]
    assert store["items"][0]["price"] == 3.10
    assert store["total"] == 3.10


def test_equivalent_scans_resolve_once(api):
    """Luna #652 r4 P2: "03810806" (raw UPC-E) and "0038000001086" (same
    product, zero-padded UPC-A) resolve to the SAME barcode 38000001086 —
    the basket must price/count the product ONCE, not twice."""
    # Only the expanded product exists: scan "03810806" falls through to
    # its UPC-A candidate "38000001086", and scan "0038000001086"
    # normalises to the SAME key — both resolve to product 102.
    pool = FakePool(
        stores=[_store(1, "konzum", "1234", "Ilica 1")],
        products={EXPANDED_EAN: 102},
        chain_products=[
            {"id": 200, "product_id": 102, "chain_id": 21, "name": "Dukat 1 L"},
        ],
        prices=[
            _price(200, 1, 3.10),
        ],
    )
    client = api(pool)
    response = client.get(
        BASKET_URL,
        params={"town": "zagreb", "eans": "03810806,0038000001086", "format": "upc_e"},
    )
    assert response.status_code == 200, response.text
    store = response.json()["stores"][0]
    eans = [it["ean"] for it in store["items"]]
    # One item, counted once (dedup keeps order).
    assert eans == ["38000001086"]
    assert store["total"] == 3.10


def test_seven_digit_input_not_expanded(api):
    """Luna #652 r6 P2: a 7-digit raw input is NOT expanded even under
    format=upc_e — the web resolver rejects inputs that are not 8 digits
    before candidate generation, so the crawler must not resolve them to an
    expanded product either."""
    pool = FakePool(
        stores=[_store(1, "konzum", "1234", "Ilica 1")],
        products={EXPANDED_EAN: 102},
        chain_products=[
            {"id": 200, "product_id": 102, "chain_id": 21, "name": "Dukat 1 L"},
        ],
        prices=[_price(200, 1, 3.10)],
    )
    client = api(pool)
    # 7-digit scan "3810806": no expansion, raw key "3810806" matches no
    # product -> the item is reported missing, NOT resolved to 38000001086.
    response = client.get(
        BASKET_URL, params={"town": "zagreb", "eans": "3810806", "format": "upc_e"}
    )
    assert response.status_code == 200, response.text
    store = response.json()["stores"][0]
    eans = [it["ean"] for it in store["items"]]
    assert eans == ["3810806"]
    assert store["items"][0]["price"] is None
    assert store["complete"] is False
