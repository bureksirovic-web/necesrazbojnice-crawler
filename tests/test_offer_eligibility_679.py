"""#679. Exercise the scan and both exact-EAN basket routes without a DB."""

import asyncio
import datetime as dt
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.product_facts import OfferPack
from service.routers import v2
from tests.test_basket_lines import _make_client
from tests.test_basket_price_index_36 import EAN, EAN_BY_CP, _row, _scripted_basket_db


@pytest.fixture(
    params=["stale", "wholesale", "loyalty", "conditional", "undated", "reviewed"]
)
def offers(request, monkeypatch):
    today = dt.date.today()
    ordinary = _row(
        101,
        7,
        Decimal("3"),
        price_date=today - dt.timedelta(days=7),
        special_sale_type="AKCIJA",
    )
    cheap = _row(202, 7, Decimal("1"), price_date=today)
    name = "BRAŠNO 500 g"
    packs = []
    if request.param == "stale":
        cheap["price_date"] = today - dt.timedelta(days=8)
    elif request.param == "undated":
        cheap["price_date"] = None
    elif request.param == "reviewed":
        packs.append(
            OfferPack(202, "mass", 0.5, 6, 3, True, "rule", False, None, "test")
        )
    elif request.param == "wholesale":
        name += " GASTRO 4/1"
    else:
        cheap["special_sale_type"] = (
            "Loyalty card" if request.param == "loyalty" else "2+1"
        )
    rows = [cheap, ordinary]
    db = _scripted_basket_db(rows)
    product = {
        "id": 501,
        "ean": EAN,
        "brand": None,
        "unit": "kg",
        "quantity": "0.5",
        "name": "BRAŠNO 500 g",
    }
    listings = [
        dict(
            product,
            id=cp_id,
            name=name if cp_id == 202 else product["name"],
            chain_id=1,
            product_id=501,
            code=str(cp_id),
            category=None,
        )
        for cp_id in EAN_BY_CP
    ]
    db.script[:0] = [
        ("FROM public.products", [product]),
        ("FROM public.chain_products", listings),
        ("FROM public.prices", []),
        ("cjena.chain_latest_price", []),
    ]
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_latest_prices", AsyncMock(return_value=rows))
    monkeypatch.setattr(v2, "_canonical_names_for_products", AsyncMock(return_value={}))
    monkeypatch.setattr(v2, "fetch_product_info", AsyncMock(return_value=None))
    monkeypatch.setattr(v2, "pack_for", AsyncMock(return_value=packs))
    monkeypatch.setenv("SCAN_ALIAS", "0")
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    app.dependency_overrides[v2.enforce_rate_limit] = lambda: None
    return TestClient(app), rows


def _lines(client):
    response = client.post(
        "/v2/basket/lines", json={"town": "zagreb", "lines": [{"ean": EAN, "qty": 2}]}
    )
    assert response.status_code == 200, response.text
    return response.json()["stores"][0]


def test_cheapest_excluded(offers):
    client, rows = offers
    detail = client.get(f"/v2/products/{EAN}/").json()
    (chain,) = detail["chains"]
    assert chain["min_price"] == chain["avg_price"] == 3
    assert chain["code"] == "101"
    basket = client.get("/v2/basket/", params={"town": "zagreb", "eans": EAN}).json()
    assert basket["cheapest"]["total"] == 3
    assert _lines(client)["total"] == 6


def test_town_search_and_basket_share_eligible_minimum(offers, monkeypatch):
    client, _ = offers
    monkeypatch.setattr(v2._lemma_lookup, "ensure_loaded", AsyncMock(return_value={}))
    monkeypatch.setattr(
        v2, "_town_store_rows", AsyncMock(return_value=[{"store_id": 7}])
    )
    monkeypatch.setattr(
        v2, "_search_matched_product_ids", AsyncMock(return_value=[(501, 0.9)])
    )
    search = client.get(
        "/v2/search/", params={"town": "zagreb", "q": "brasno", "limit": 1}
    ).json()
    basket = client.get("/v2/basket/", params={"town": "zagreb", "eans": EAN}).json()
    (chain,) = search["products"][0]["chains"]
    item = basket["stores"][0]["items"][0]
    assert chain["min_price"] == item["price"] == 3
    assert chain["unit_price_min"] == item["unit_price_min"] == 6


def test_query_bulk_rejects_reviewed_cases_without_facts(monkeypatch):
    monkeypatch.delenv("BASKET_FACTS", raising=False)
    client = _make_client(
        monkeypatch,
        {"id": 1, "slug": "zagreb", "name": "Zagreb"},
        [{"store_id": 1, "chain_code": "lidl"}],
        [{"id": 10, "ean": EAN}, {"id": 20, "ean": "222"}],
        [
            {"id": 101, "product_id": 10, "name": "BRAŠNO 500 g"},
            {"id": 202, "product_id": 10, "name": "BRAŠNO 500 g"},
            {"id": 303, "product_id": 20, "name": "RIŽA 1 kg"},
        ],
        {101: {1: Decimal("3")}, 202: {1: Decimal("1")}, 303: {1: Decimal("2")}},
        {"brasno": [(10, 0.9)], "riza": [(20, 0.9)]},
    )
    case = OfferPack(202, "mass", 0.5, 6, 3, True, "rule", False, None, "test")
    packs = AsyncMock(return_value=[None, case, None])
    monkeypatch.setattr(v2, "pack_for", packs)
    body = client.post(
        "/v2/basket/lines",
        json={"town": "zagreb", "lines": [{"query": "brasno"}, {"query": "riza"}]},
    ).json()
    assert body["ranking"] == [{"store_id": 1, "total": 5}]
    packs.assert_awaited_once_with([101, 202, 303])


def test_unopposed_is_missing(offers):
    client, rows = offers
    rows.pop()
    assert client.get(f"/v2/products/{EAN}/").json()["chains"] == []
    basket = client.get("/v2/basket/", params={"town": "zagreb", "eans": EAN}).json()
    assert basket["cheapest"] is None
    assert basket["ranking"] == []
    store = _lines(client)
    assert store["total"] is None and not store["complete"]
    assert store["lines"][0]["chosen"] is None


def test_ean_price_date_is_store_specific(monkeypatch):
    today = dt.date.today()
    dates = {1: today - dt.timedelta(days=7), 2: today}
    client = _make_client(
        monkeypatch,
        {"id": 1, "slug": "zagreb", "name": "Zagreb"},
        [{"store_id": sid, "chain_code": "lidl"} for sid in dates],
        [{"id": 10, "ean": EAN}],
        [{"id": 100, "product_id": 10, "name": "BRAŠNO 500 g"}],
        {
            100: {
                sid: {"eff_price": Decimal("1.40"), "price_date": day}
                for sid, day in dates.items()
            }
        },
        {},
    )
    body = client.post(
        "/v2/basket/lines", json={"town": "zagreb", "lines": [{"ean": EAN}]}
    ).json()
    assert {
        s["store_id"]: s["lines"][0]["chosen"]["price_date"] for s in body["stores"]
    } == {sid: day.isoformat() for sid, day in dates.items()}


def test_historical_fallback_uses_eligible_prices_for_nearest_and_range(monkeypatch):
    day = dt.date(2024, 1, 15)
    rows: list[dict[str, object]] = [
        dict(
            _row(101, 1, Decimal("1"), price_date=day, special_sale_type="coupon"),
            distance_m=1,
        ),
        dict(
            _row(101, 2, Decimal("2"), price_date=day - dt.timedelta(days=7)),
            distance_m=2,
        ),
        dict(_row(101, 3, Decimal("4"), price_date=day), distance_m=None),
        dict(
            _row(101, 4, Decimal("5"), price_date=day - dt.timedelta(days=8)),
            distance_m=4,
        ),
    ]
    for row in rows:
        row.update(
            product_id=501,
            name="BRAŠNO 500 g",
            city="Town",
            address="Shop",
            chain="lidl",
        )
    db = _scripted_basket_db([])
    db.script.insert(0, ("earth_box", rows))
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "pack_for", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        v2, "_resolve_town", AsyncMock(return_value={"lat": 45, "lon": 16})
    )
    result = asyncio.run(
        v2._product_price_fallback(501, "zagreb", day, None, 20, False)
    )
    assert result["nearby_offer"]["price"] == 2
    assert result["national_price_range"] == {"min": 2, "max": 4}


def test_index_rejects_flagged_rows():
    rows = [_row(101, 7, Decimal("2")), _row(202, 7, Decimal("1"), wholesale_case=True)]
    assert v2._cheapest_price_rows(rows, EAN_BY_CP)[7, EAN] == rows[0]


def test_identical_quotes_are_checked_per_store(monkeypatch):
    client = _make_client(
        monkeypatch,
        {"id": 1, "slug": "zagreb", "name": "Zagreb"},
        [{"store_id": sid, "chain_code": "lidl"} for sid in (1, 2, 3)],
        [{"id": 10, "ean": EAN}],
        [{"id": 100, "product_id": 10, "name": "BRAŠNO 500 g"}],
        {
            100: {
                1: {"eff_price": Decimal("1.40"), "special_sale_type": "Club"},
                2: {
                    "eff_price": Decimal("1.40"),
                    "price_date": dt.date.today() - dt.timedelta(days=8),
                },
                3: Decimal("1.40"),
            }
        },
        {"brasno": [(10, 0.9)]},
    )
    body = client.post(
        "/v2/basket/lines", json={"town": "zagreb", "lines": [{"query": "brasno"}]}
    ).json()
    assert body["ranking"] == [{"store_id": 3, "total": 1.4}]
