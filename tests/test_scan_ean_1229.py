"""RC7-T4 (#299): product detail rejects degenerate EANs before any lookup.

All-zero barcodes and known chain sample-slot EANs (issue #845 predicates,
including zero-padded variants) are sample slots, not products: GET
/v2/products/{ean}/ must 404 with the existing detail format WITHOUT touching
the database. Real keys — synthetic ``chain:code`` pseudo-EANs, restricted
keys, invalid-checksum digits — keep the existing 200 path unchanged.

Pattern follows tests/test_api_names_rc7.py (FastAPI + TestClient, _v2db
monkeypatched); fixtures per the ENRICHED guide at 24d7f55a.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.routers import v2


class _FakeDb:
    """Counts every database call; answers the product identity row."""

    def __init__(self, ean: str):
        self.ean = ean
        self.calls = 0

    async def fetchrow(self, sql, *args):
        self.calls += 1
        return {
            "id": 7,
            "ean": self.ean,
            "brand": "Acme",
            "name": "Milk",
            "quantity": 1,
            "unit": "l",
        }


@pytest.mark.parametrize("ean", ["0000000000000", "8999999999971"])
def test_product_detail_rejects_degenerate_ean_before_lookup(ean, monkeypatch):
    db = _FakeDb(ean)
    monkeypatch.setattr(v2, "_v2db", lambda: db)

    async def _stub_build(ids, *args, **kwargs):
        return [{"ean": ean, "chains": []}]

    async def _stub_info(db_arg, canonical):
        return None

    monkeypatch.setattr(v2, "_build_products_response", _stub_build)
    monkeypatch.setattr(v2, "fetch_product_info", _stub_info)

    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    resp = TestClient(app).get(f"/v2/products/{ean}/")

    assert resp.status_code == 404
    assert resp.json() == {"detail": f"Product with EAN {ean} not found"}
    # Zero database calls: the rejection happens before normalization/lookup.
    assert db.calls == 0


@pytest.mark.parametrize(
    "ean,expected_status",
    [
        ("00000000", 404),  # short all-zero run
        ("08999999999971", 404),  # zero-padded known sample
        ("spar:0000000000000", 200),  # synthetic key, unchanged lookup key
        ("2001234500009", 200),  # restricted key preserved
        ("4006381333932", 200),  # invalid checksum still served (RC7-T8)
        ("4006381333931", 200),  # valid control
    ],
)
def test_product_detail_edge_cases(ean, expected_status, monkeypatch):
    db = _FakeDb(ean)
    monkeypatch.setattr(v2, "_v2db", lambda: db)

    async def _stub_build(ids, *args, **kwargs):
        return [{"ean": ean, "chains": []}]

    async def _stub_info(db_arg, canonical):
        return None

    monkeypatch.setattr(v2, "_build_products_response", _stub_build)
    monkeypatch.setattr(v2, "fetch_product_info", _stub_info)

    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    resp = TestClient(app).get(f"/v2/products/{ean}/")

    assert resp.status_code == expected_status
    if expected_status == 200:
        assert resp.json()["ean"] == ean
        # The lookup key reaches the database unchanged (normalize_barcode
        # strips leading zeros; the fake answers whatever key it got).
        assert db.calls == 1
    else:
        assert db.calls == 0
