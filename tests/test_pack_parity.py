"""tests/test_pack_parity.py — cr#597 [GROCERY R6·B] pack parity on the reads.

The search, product-page and basket views must read the REVIEWED offer pack
(``cjena.offer_pack_active`` via ``service.product_facts.pack_for``) instead
of re-parsing listing names at request time — the crawler side of the hr#1770
/#1810 ruling that the web reads the API verbatim. The #285 parity invariant
(v2 ``_pack_parity_fields`` docstring) must hold: the SAME pack answer on
every view, now fed by the reviewed fact.

Acceptance (binding guide on cr#597):
- coffee EAN 7613287379306 is 0.30 kg in search, product page AND the
  basket item list, from ONE seeded published OfferPack row (size 0.3 kg);
  the listing's own name ("KAVA GRIND 250 G") parses to 0.25 — the reviewed
  row must win on all three views, with unit_price_min consistent
  (3.00 / 0.3 = 10.00 per kg, the row's own unit price proves the scale);
- a listing with NO pack row falls back to today's listing-name parse
  byte-identically ("Kava 250 g" -> 0.25 without a pack row);
- the pack read is request-scoped: ONE pack_for call per request (the
  cr#579 basket-lines pattern), never a query per row.

Fixture pattern: tests/test_basket_pack_parity.py / test_basket_facts_579.py
(FakeDB swapped over v2._v2db, pack_for faked in the v2 namespace).
No database, no network, no clock.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from service.product_facts import OfferPack
from tests.test_basket_pack_parity import (
    BasketDB,
    _latest_row,
    _load_v2,
)
from tests.test_eggunit_253 import CHAIN_ROWS, PRODUCT

CLAIM_DATE = dt.date(2026, 12, 8)

COFFEE_EAN = "7613287379306"
COFFEE_PID = 7613287
COFFEE_CP = 761328701
# The listing parses to 0.25 kg by name; the reviewed pack row says 0.30.
COFFEE_NAME = "KAVA GRIND 250 G"
COFFEE_PRICE = Decimal("3.00")
COFFEE_UNIT_PRICE = Decimal("10.00")  # 3.00 / 0.3 — proves the reviewed scale

FALLBACK_EAN = "3871234000017"
FALLBACK_PID = 3871234
FALLBACK_CP = 387123401
FALLBACK_NAME = "Kava 250 g"
FALLBACK_PRICE = Decimal("2.50")


def _reviewed_coffee_pack() -> OfferPack:
    return OfferPack(
        chain_product_id=COFFEE_CP,
        family="mass",
        inner_qty=Decimal("0.3"),
        pack_count=1,
        size=Decimal("0.3"),
        wholesale_case=False,
        evidence="rule",
        price_dependent=False,
        price_basis_date=None,
        input_hash="h",
    )


def _coffee_db() -> BasketDB:
    product = dict(PRODUCT, id=COFFEE_PID, ean=COFFEE_EAN, name="Kava Mletna Aroma")
    cp_rows = [
        {
            "id": COFFEE_CP,
            "chain_id": 28,
            "product_id": COFFEE_PID,
            "code": "KAVA-AROMA",
            "name": COFFEE_NAME,
            "brand": None,
            "category": None,
            "unit": "KG",
            "quantity": "0,25",
        }
    ]
    return BasketDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                COFFEE_CP,
                unit_price=COFFEE_UNIT_PRICE,
                regular=COFFEE_PRICE,
                eff=COFFEE_PRICE,
            )
        ],
        chain_rows=CHAIN_ROWS,
    )


def _fallback_db() -> BasketDB:
    product = dict(PRODUCT, id=FALLBACK_PID, ean=FALLBACK_EAN, name="Kava Meljena 250g")
    cp_rows = [
        {
            "id": FALLBACK_CP,
            "chain_id": 28,
            "product_id": FALLBACK_PID,
            "code": "KAVA-250",
            "name": FALLBACK_NAME,
            "brand": None,
            "category": None,
            "unit": "KG",
            "quantity": None,
        }
    ]
    return BasketDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                FALLBACK_CP,
                unit_price=None,
                regular=FALLBACK_PRICE,
                eff=FALLBACK_PRICE,
            )
        ],
        chain_rows=CHAIN_ROWS,
    )


def _wire(monkeypatch, db: BasketDB, packs: dict[int, OfferPack], pid: int):
    """Swap the FakeDB + fake the request-scoped pack_for read on v2."""
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    calls: list[list[int]] = []

    async def fake_pack_for(ids):
        ids = [int(i) for i in ids]
        calls.append(ids)
        return [packs.get(int(i)) for i in ids]

    async def fake_matched(query, limit, chain_ids, fuzzy, **kwargs):
        return [(pid, 1.0)]

    async def fake_lemma(db):
        return {}

    # raising=False: pre-fix v2 has no pack_for read at all (that absence
    # IS the red state for the coffee case).
    monkeypatch.setattr(v2, "pack_for", fake_pack_for, raising=False)
    monkeypatch.setattr(v2, "_search_matched_product_ids", fake_matched)
    monkeypatch.setattr("service.lemma_lookup.ensure_loaded", fake_lemma)
    return v2, calls


def _client(v2):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    return TestClient(app)


def _search_row(
    monkeypatch,
    db: BasketDB,
    packs: dict[int, OfferPack],
    q: str,
    pid: int = COFFEE_PID,
):
    v2, calls = _wire(monkeypatch, db, packs, pid)
    client = _client(v2)
    r = client.get("/v2/search/", params={"q": q, "date": CLAIM_DATE.isoformat()})
    assert r.status_code == 200, r.text
    products = r.json()["products"]
    assert products, "search returned no products"
    return products[0]["chains"][0], len(calls)


def _product_row(
    monkeypatch,
    db: BasketDB,
    packs: dict[int, OfferPack],
    ean: str,
    pid: int = COFFEE_PID,
):
    v2, calls = _wire(monkeypatch, db, packs, pid)
    client = _client(v2)
    r = client.get(f"/v2/products/{ean}/", params={"date": CLAIM_DATE.isoformat()})
    assert r.status_code == 200, r.text
    return r.json()["chains"][0], len(calls)


def _basket_item(
    monkeypatch,
    db: BasketDB,
    packs: dict[int, OfferPack],
    ean: str,
    pid: int = COFFEE_PID,
):
    import asyncio

    v2, calls = _wire(monkeypatch, db, packs, pid)
    out = asyncio.run(v2.basket(town="osijek", eans=ean, chains=None))
    return out["stores"][0]["items"][0], len(calls)


# ---------------------------------------------------------------------------
# THE acceptance: coffee EAN 7613287379306 is 0.30 kg in search, product
# page and list — one reviewed pack row feeds all three views identically.
# ---------------------------------------------------------------------------


def test_coffee_030kg_three_views(monkeypatch):
    db = _coffee_db()
    packs = {COFFEE_CP: _reviewed_coffee_pack()}

    search_row, search_calls = _search_row(monkeypatch, db, packs, "kava-grind")
    product_row, product_calls = _product_row(monkeypatch, db, packs, COFFEE_EAN)
    basket_item, basket_calls = _basket_item(monkeypatch, db, packs, COFFEE_EAN)

    # The reviewed pack wins on ALL THREE views: 0.30 kg, not the
    # listing-parse 0.25 ("KAVA GRIND 250 G").
    for view, row in (
        ("search", search_row),
        ("product", product_row),
        ("basket", basket_item),
    ):
        assert row["base_quantity"] == pytest.approx(0.3), view
        assert row["unit"] == "kg", view
        # unit_price_min consistent: 3.00 / 0.3 = 10.00 per kg — the row's
        # own unit price proves the reviewed scale.
        assert row["unit_price_min"] == pytest.approx(10.0), view

    # #285 parity: the SAME pack answer on every view (equality, not just
    # the absolute pin).
    assert basket_item["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert basket_item["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    assert product_row["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert product_row["unit_price_min"] == pytest.approx(search_row["unit_price_min"])

    # Request-scoped read: exactly ONE pack_for call per request.
    assert search_calls == 1
    assert product_calls == 1
    assert basket_calls == 1


# ---------------------------------------------------------------------------
# Fallback: a listing with NO pack row keeps today's listing-name parse
# byte-identically ("Kava 250 g" -> 0.25), on all three views.
# ---------------------------------------------------------------------------


def test_no_pack_row_falls_back_to_listing_parse(monkeypatch):
    db = _fallback_db()
    packs: dict[int, OfferPack] = {}  # no published row for this listing

    search_row, _ = _search_row(monkeypatch, db, packs, "kava-250", FALLBACK_PID)
    product_row, _ = _product_row(monkeypatch, db, packs, FALLBACK_EAN, FALLBACK_PID)
    basket_item, _ = _basket_item(monkeypatch, db, packs, FALLBACK_EAN, FALLBACK_PID)

    for view, row in (
        ("search", search_row),
        ("product", product_row),
        ("basket", basket_item),
    ):
        assert row["base_quantity"] == pytest.approx(0.25), view
        assert row["unit"] == "kg", view

    assert basket_item["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert product_row["base_quantity"] == pytest.approx(search_row["base_quantity"])


# ---------------------------------------------------------------------------
# Luna FIX (finding 2): price and pack travel together — the chain's
# cheapest price belongs to ONE listing; the unit price must divide by THAT
# listing's reviewed pack, never a sibling listing's pack.
# ---------------------------------------------------------------------------

BIG_CP = 761328702  # pricier listing, reviewed pack 0.5 kg
BIG_PRICE = Decimal("5.00")


def _two_listing_db() -> BasketDB:
    """One chain, two listings of the SAME product, different packs/prices.

    COFFEE_CP ("KAVA GRIND 250 G", 3.00, reviewed 0.3 kg) is the chain's
    cheapest; BIG_CP ("KAVA AROMA 500 G", 5.00, reviewed 0.5 kg) is pricier.
    """
    product = dict(PRODUCT, id=COFFEE_PID, ean=COFFEE_EAN, name="Kava Mletna Aroma")
    cp_rows = [
        {
            "id": COFFEE_CP,
            "chain_id": 28,
            "product_id": COFFEE_PID,
            "code": "KAVA-AROMA",
            "name": COFFEE_NAME,
            "brand": None,
            "category": None,
            "unit": "KG",
            "quantity": "0,25",
        },
        {
            "id": BIG_CP,
            "chain_id": 28,
            "product_id": COFFEE_PID,
            "code": "KAVA-AROMA-500",
            "name": "KAVA AROMA 500 G",
            "brand": None,
            "category": None,
            "unit": "KG",
            "quantity": "0,5",
        },
    ]
    return BasketDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                COFFEE_CP,
                unit_price=COFFEE_UNIT_PRICE,
                regular=COFFEE_PRICE,
                eff=COFFEE_PRICE,
            ),
            _latest_row(
                BIG_CP,
                unit_price=Decimal("10.00"),
                regular=BIG_PRICE,
                eff=BIG_PRICE,
            ),
        ],
        chain_rows=CHAIN_ROWS,
    )


def test_unit_price_uses_cheapest_listings_own_pack(monkeypatch):
    db = _two_listing_db()
    packs = {
        COFFEE_CP: _reviewed_coffee_pack(),  # 0.3 kg, the CHEAPEST listing
        BIG_CP: OfferPack(
            chain_product_id=BIG_CP,
            family="mass",
            inner_qty=Decimal("0.5"),
            pack_count=1,
            size=Decimal("0.5"),
            wholesale_case=False,
            evidence="rule",
            price_dependent=False,
            price_basis_date=None,
            input_hash="h2",
        ),
    }

    search_row, _ = _search_row(monkeypatch, db, packs, "kava-grind")
    product_row, _ = _product_row(monkeypatch, db, packs, COFFEE_EAN)
    basket_item, _ = _basket_item(monkeypatch, db, packs, COFFEE_EAN)

    # The cheapest row (3.00) belongs to COFFEE_CP with the 0.3 kg pack:
    # base_quantity 0.3, unit_price_min 3.00/0.3 = 10.00. Had the code used
    # the pricier BIG_CP listing's 0.5 kg pack, it would publish 0.5/6.00.
    for view, row in (
        ("search", search_row),
        ("product", product_row),
        ("basket", basket_item),
    ):
        assert row["base_quantity"] == pytest.approx(0.3), view
        assert row["unit_price_min"] == pytest.approx(10.0), view
