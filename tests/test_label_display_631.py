"""cr#631 (ENRICH-WEB 4): label-text display filtering by field provenance.

product_detail is the only /v2 endpoint returning enrichment label fields;
each field (and each nutrient) is gated server-side by its ACTUAL source's
display right. Missing/ambiguous provenance is withheld (fail closed).

Proving command: uv run --no-sync pytest --noconftest -q tests/test_label_display_631.py
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import service.routers.v2 as v2mod
from service.config import settings

EAN = "9008700124195"
FAMILY = {"x-cjena-family": "1"}

RECORD = {
    "ean": EAN,
    "brand": "Konzum d.d.",
    "net_qty": "500 g",
    "ingredients": "mlijeko, šećer",
    "allergens": "mlijeko",
    "storage": "hladno",
    "origin": "HR",
    "producer": "Konzum",
    "nutrition": {
        "per": "100g",
        "energy": "200 kJ",
        "fat": "5 g",
    },
    "sources": {
        "brand": {"source": "off"},
        "net_qty": {"source": "off"},
        "ingredients": {"source": "konzum"},
        "allergens": {"source": "tommy"},
        "storage": {"source": "off"},
        "origin": None,  # missing provenance -> withheld
        "producer": {"source": "ghost"},  # unregistered -> fails closed
        "nutrition": {
            "energy": {"source": "off"},
            "fat": {"source": "konzum"},
        },
    },
}


@pytest.fixture
def client(monkeypatch):
    from service.ratelimit import SlidingWindowRateLimiter

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    async def fake_info(pool, ean):
        return {k: v for k, v in RECORD.items()}

    class FakeDB:
        async def fetchrow(self, query: str, *args: object) -> dict | None:
            return {
                "id": 1,
                "ean": EAN,
                "brand": "B",
                "name": "N",
                "quantity": "1",
                "unit": "kom",
            }

        async def fetch(self, query: str, *args: object) -> list[dict]:
            return []

    async def fake_build(
        ids,
        date,
        town,
        chains,
        include_unavailable,
        with_akcija=False,
        store_meta=None,
        resolve_aliases=False,
        seed_products=None,
    ):
        return [{"id": 1, "ean": EAN, "chains": []}]

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeDB())
    monkeypatch.setattr(v2mod, "fetch_product_info", fake_info)
    monkeypatch.setattr(v2mod, "_build_products_response", fake_build)
    monkeypatch.setattr(settings, "photo_root", "/tmp")
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    return TestClient(app)


def test_public_fields_visible_to_anonymous(client):
    r = client.get(f"/v2/products/{EAN}")
    assert r.status_code == 200, r.text
    pi = r.json()["product_info"]
    assert pi["brand"] == "Konzum d.d."
    assert pi["net_qty"] == "500 g"
    assert pi["storage"] == "hladno"


def test_family_fields_withheld_anonymously(client):
    r = client.get(f"/v2/products/{EAN}")
    pi = r.json()["product_info"]
    assert "ingredients" not in pi
    assert "allergens" not in pi


def test_family_fields_visible_with_session(client):
    r = client.get(f"/v2/products/{EAN}", headers=FAMILY)
    pi = r.json()["product_info"]
    assert pi["ingredients"] == "mlijeko, šećer"
    assert pi["allergens"] == "mlijeko"


def test_missing_ambiguous_provenance_withheld(client):
    r = client.get(f"/v2/products/{EAN}", headers=FAMILY)
    pi = r.json()["product_info"]
    assert "origin" not in pi  # provenance None
    assert "producer" not in pi  # unregistered source -> none right


def test_nutrition_filtered_per_nutrient(client):
    r = client.get(f"/v2/products/{EAN}")
    nut = r.json()["product_info"]["nutrition"]
    assert nut["energy"] == "200 kJ"  # OFF: public
    assert "fat" not in nut  # konzum: family, anonymous
    # ``per`` has no provenance entry in RECORD -> withheld (Luna r1 fix).
    assert "per" not in nut
    r = client.get(f"/v2/products/{EAN}", headers=FAMILY)
    nut = r.json()["product_info"]["nutrition"]
    assert nut["fat"] == "5 g"
    assert "per" not in nut


def test_per_rides_with_its_own_provenance(client):
    """``per`` is included only when its OWN provenance is present."""
    from service.product_info import filter_for_display
    from service.content_display import DisplayPolicy

    rec = {
        "ean": EAN,
        "nutrition": {"per": "100 g", "fat": "5 g"},
        "sources": {
            "nutrition": {
                "per": {"source": "off"},
                "fat": {"source": "off"},
            }
        },
    }
    out = filter_for_display(rec, DisplayPolicy(), False)
    assert out is not None
    assert out["nutrition"]["per"] == "100 g"


def test_all_nutrients_denied_omits_key(client):
    """Every nutrient denied -> the nutrition key is absent entirely."""
    from service.product_info import filter_for_display
    from service.content_display import DisplayPolicy

    rec = {
        "ean": EAN,
        "nutrition": {"per": "100g", "fat": "5 g"},
        "sources": {"nutrition": {"fat": {"source": "ghost"}}},
    }
    out = filter_for_display(rec, DisplayPolicy(), False)
    assert out is not None
    assert "nutrition" not in out


def test_none_record_stays_none(client):
    from service.product_info import filter_for_display
    from service.content_display import DisplayPolicy

    assert filter_for_display(None, DisplayPolicy(), True) is None
