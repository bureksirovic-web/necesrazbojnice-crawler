"""cr#579 [GROCERY R5·A] — basket lines on facts: eligibility + unit rule.

RED-first tests for the BASKET_FACTS=1 path in ``service/basket_lines.py``
(behind the flag the default response stays byte-identical; the flag-off
tests pin that). Offline by construction: the v2 pool, the match/price
helpers, the facts/pack readers and the lemma lookup are all faked — the
same pattern as tests/test_basket_lines.py.

Covered (epic rulings 2 + 3, binding guide on cr#579):
- eligibility: the facts intent leaf must match the query leaf AND the
  query lemma must appear in the listing's product_name_lemmas
  ("tikvice" cannot buy cucumbers on the same leaf);
- conditional / wholesale-case offers cannot win a retail comparison;
- unit rule: bare N = N × leaf default unit (kg produce, pieces eggs,
  1 l milk packs); an explicit incompatible size excludes the line;
- BASKET_FACTS unset -> today's text ranking, byte-for-byte.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import service.basket_lines as bl
import service.routers.v2 as v2mod
from service.config import settings
from service.leaf_units import leaf_default_unit  # noqa: F401  (contract pin)
from service.product_facts import OfferPack, ProductFacts
from service.ratelimit import SlidingWindowRateLimiter


def _facts(pid: int, leaf: str) -> ProductFacts:
    return ProductFacts(
        product_id=pid,
        leaf_id=leaf,
        commodity=None,
        variant=None,
        brand=None,
        clean_name=None,
        confidence=1.0,
        source="rule",
        review_status="published",
        input_hash="h",
    )


def _pack(cid: int, wholesale: bool = False) -> OfferPack:
    return OfferPack(
        chain_product_id=cid,
        family=None,
        inner_qty=1,
        pack_count=1,
        size=1,
        wholesale_case=wholesale,
        evidence="rule",
        price_dependent=False,
        price_basis_date=None,
        input_hash="h",
    )


def _make_client(
    monkeypatch,
    *,
    town_row,
    stores,
    products,
    chain_products,
    prices,
    matches,
    lemmas_by_cp,
    facts_by_pid,
    packs_by_cid,
    query_lemmas,
):
    """Wire a FakeV2Db + helper stubs onto the v2 router and return a client.

    ``prices`` maps chain_product_id -> list of price-row dicts
    (``store_id`` + ``eff_price`` + optional row fields); ``matches`` maps
    query -> [(product_id, score)]; ``lemmas_by_cp`` maps chain_product_id
    -> lemma list (the public.product_name_lemmas rows); ``facts_by_pid``
    and ``packs_by_cid`` back the bulk facts_for / pack_for readers.
    """

    class FakeV2Db:
        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql:
                return town_row if args[0] == town_row["slug"] else None
            return None

        async def fetch(self, sql, *args, set_config=()):
            if "cjena.store_town" in sql:
                return stores
            if "public.product_name_lemmas" in sql:
                ids = set(args[0])
                return [
                    {"chain_product_id": cid, "lemma": lem}
                    for cid, lems in lemmas_by_cp.items()
                    if cid in ids
                    for lem in lems
                ]
            if "public.products" in sql:
                ids = set(args[0])
                return [p for p in products if p["id"] in ids]
            if "public.chain_products" in sql:
                pids = set(args[0])
                return [cp for cp in chain_products if cp["product_id"] in pids]
            return []

    async def fake_matched(q, limit, chain_ids, fuzzy, **kwargs):
        return matches.get((q, fuzzy), matches.get(q, []))[:limit]

    async def fake_latest(cp_ids, date, store_ids, include_unavailable=False):
        rows = []
        for cp_id in cp_ids:
            for row in prices.get(cp_id, []):
                if store_ids is None or row["store_id"] in store_ids:
                    rows.append({"chain_product_id": cp_id, **row})
        return rows

    async def fake_facts(ids):
        return [facts_by_pid.get(int(i)) for i in ids]

    async def fake_packs(ids):
        return [packs_by_cid.get(int(i)) for i in ids]

    async def fake_lemma_lookup(db):
        return dict(query_lemmas)

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeV2Db())
    monkeypatch.setattr(v2mod, "_search_matched_product_ids", fake_matched)
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)
    monkeypatch.setattr(bl, "facts_for", fake_facts)
    monkeypatch.setattr(bl, "pack_for", fake_packs)
    monkeypatch.setattr("service.lemma_lookup.ensure_loaded", fake_lemma_lookup)
    monkeypatch.setattr(
        v2mod, "_limiter", SlidingWindowRateLimiter(settings.v2_rate_limit_per_min)
    )


def _town():
    return {"id": 1, "slug": "fakestown", "name": "Fakestown", "lat": 45.0, "lon": 18.0}


def _stores():
    return [
        {"store_id": 1, "chain_code": "lidl", "store_code": "S1", "city": "Fakestown"},
        {"store_id": 2, "chain_code": "spar", "store_code": "S2", "city": "Fakestown"},
    ]


# ---------------------------------------------------------------------------
# Eligibility (epic ruling 3): tikvice cannot buy cucumbers on the same leaf
# ---------------------------------------------------------------------------


def _tikvice_fixture(monkeypatch):
    """Products A and B share the leaf povrce.krastavci; A carries the
    krastavac lemmas, B the tikvica lemmas. A is the cheaper offer at
    store 1, B the only offer at store 2."""
    products = [
        {"id": 10, "ean": "111", "name": None},  # A — krastavac lemmas
        {"id": 20, "ean": "222", "name": None},  # B — tikvica lemmas
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": "TIKVICA KRASTAVAC",
            "category": "POVRCE",
            "unit": "kg",
            "quantity": "1",
        },
        {
            "id": 200,
            "product_id": 20,
            "code": "c20",
            "name": "KRASTAVAC TIKVICA",
            "category": "POVRCE",
            "unit": "kg",
            "quantity": "1",
        },
    ]
    prices = {
        100: [{"store_id": 1, "eff_price": Decimal("1.50")}],
        200: [{"store_id": 2, "eff_price": Decimal("2.00")}],
    }
    matches = {"tikvice": [(10, 0.9), (20, 0.8)], "krastavci": [(20, 0.9), (10, 0.8)]}
    _make_client(
        monkeypatch,
        town_row=_town(),
        stores=_stores(),
        products=products,
        chain_products=chain_products,
        prices=prices,
        matches=matches,
        lemmas_by_cp={100: ["krastavac"], 200: ["tikvica"]},
        facts_by_pid={
            10: _facts(10, "povrce.krastavci"),
            20: _facts(20, "povrce.krastavci"),
        },
        packs_by_cid={100: _pack(100), 200: _pack(200)},
        query_lemmas={"tikvice": ["tikvica"], "krastavci": ["krastavac"]},
    )
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    return TestClient(app)


def test_tikvice_ineligible_line_excludes_winner(monkeypatch):
    monkeypatch.setenv("BASKET_FACTS", "1")
    client = _tikvice_fixture(monkeypatch)
    r = client.post(
        "/v2/basket/lines",
        json={
            "town": "fakestown",
            "lines": [
                {"query": "tikvice", "amount": 2},
                {"query": "krastavci", "amount": 1},
            ],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    by_id = {s["store_id"]: s for s in body["stores"]}
    s1, s2 = by_id[1], by_id[2]

    # Line 0 "tikvice": only B is eligible (tikvica lemma). A is the
    # CHEAPER offer at store 1 but carries the krastavac lemmas -> the
    # line is missing there, never priced from a suggestion.
    assert s1["lines"][0]["missing"] is True
    assert s1["lines"][0]["chosen"] is None
    assert s1["lines"][0]["price"] is None
    line0 = s2["lines"][0]
    assert line0["missing"] is False
    assert line0["chosen"]["ean"] == "222"
    assert line0["chosen"]["name"] == "KRASTAVAC TIKVICA"
    assert line0["price"] == 4.0  # 2 x 2,00/kg

    # Line 1 "krastavci": only A is eligible (krastavac lemma).
    line1 = s1["lines"][1]
    assert line1["missing"] is False
    assert line1["chosen"]["ean"] == "111"
    assert line1["price"] == 1.5
    assert s2["lines"][1]["missing"] is True


def test_flag_off_keeps_today_text_ranking(monkeypatch):
    monkeypatch.delenv("BASKET_FACTS", raising=False)
    client = _tikvice_fixture(monkeypatch)
    r = client.post(
        "/v2/basket/lines",
        json={
            "town": "fakestown",
            "lines": [
                {"query": "tikvice", "amount": 2},
                {"query": "krastavci", "amount": 1},
            ],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    by_id = {s["store_id"]: s for s in body["stores"]}
    # No lemma gating: store 1 wins "tikvice" with the cheaper A, store 2
    # wins "krastavci" with B — the pre-#579 text ranking, byte for byte.
    assert by_id[1]["lines"][0]["chosen"]["ean"] == "111"
    assert by_id[1]["lines"][0]["price"] == 3.0  # 2 x 1,50/kg
    assert by_id[2]["lines"][1]["chosen"]["ean"] == "222"
    assert by_id[2]["lines"][1]["price"] == 2.0


# ---------------------------------------------------------------------------
# Ruling 2: conditional / wholesale-case offers cannot win
# ---------------------------------------------------------------------------


def test_conditional_and_wholesale_cannot_win(monkeypatch):
    monkeypatch.setenv("BASKET_FACTS", "1")
    products = [
        {"id": 10, "ean": "111", "name": None},
        {"id": 20, "ean": "222", "name": None},
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": "KRASTAVAC",
            "category": "POVRCE",
            "unit": "kg",
            "quantity": "1",
        },
        {
            "id": 200,
            "product_id": 20,
            "code": "c20",
            "name": "KRASTAVAC VEZA 10 KG",
            "category": "POVRCE",
            "unit": "kg",
            "quantity": "10",
        },
    ]
    prices = {
        # Store 1: a plain 2,00 offer AND a cheaper loyalty-card 1,00 offer
        # of the same listing — the ordinary one must win.
        100: [
            {"store_id": 1, "eff_price": Decimal("2.00")},
            {
                "store_id": 1,
                "eff_price": Decimal("1.00"),
                "special_sale_type": "KARTICA VJERNOSTI",
            },
        ],
        # Store 2: only a wholesale case — it wins its store carrying the flag.
        200: [{"store_id": 2, "eff_price": Decimal("1.00")}],
    }
    matches = {"krastavci": [(10, 0.9), (20, 0.8)]}

    def _fake_offer_pack(name, cp, row, chain_code):
        from service.pack_size import QuantityFamily

        return QuantityFamily.MASS, Decimal("1"), "VEZA" in name

    monkeypatch.setattr(bl, "_offer_pack", _fake_offer_pack)
    _make_client(
        monkeypatch,
        town_row=_town(),
        stores=_stores(),
        products=products,
        chain_products=chain_products,
        prices=prices,
        matches=matches,
        lemmas_by_cp={100: ["krastavac"], 200: ["krastavac"]},
        facts_by_pid={
            10: _facts(10, "povrce.krastavci"),
            20: _facts(20, "povrce.krastavci"),
        },
        packs_by_cid={100: _pack(100), 200: _pack(200, wholesale=True)},
        query_lemmas={"krastavci": ["krastavac"]},
    )
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    client = TestClient(app)
    r = client.post(
        "/v2/basket/lines",
        json={"town": "fakestown", "lines": [{"query": "krastavci"}]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    by_id = {s["store_id"]: s for s in body["stores"]}

    # Store 1: the conditional 1,00 offer loses to the plain 2,00 one.
    chosen = by_id[1]["lines"][0]["chosen"]
    assert chosen["price"] == 2.0
    assert chosen["conditional"] is False
    # Store 2: only the wholesale case exists -> it wins carrying its flag.
    chosen2 = by_id[2]["lines"][0]["chosen"]
    assert chosen2["price"] == 1.0
    assert chosen2["wholesale_case"] is True


# ---------------------------------------------------------------------------
# Ruling 2: unit rule — bare N = N × leaf default unit
# ---------------------------------------------------------------------------


def _unit_client(
    monkeypatch,
    query,
    amount,
    leaf,
    leaf_unit,
    ean,
    cp_name,
    cp_unit,
    cp_quantity,
    price,
    lemmas,
):
    products = [{"id": 10, "ean": ean, "name": None}]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": cp_name,
            "category": None,
            "unit": cp_unit,
            "quantity": cp_quantity,
        }
    ]
    prices = {100: [{"store_id": 1, "eff_price": Decimal(price)}]}
    matches = {query: [(10, 0.9)]}
    _make_client(
        monkeypatch,
        town_row=_town(),
        stores=_stores(),
        products=products,
        chain_products=chain_products,
        prices=prices,
        matches=matches,
        lemmas_by_cp={100: lemmas},
        facts_by_pid={10: _facts(10, leaf)},
        packs_by_cid={100: _pack(100)},
        query_lemmas={query: lemmas},
    )
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    client = TestClient(app)
    line = {"query": query, "amount": amount}
    r = client.post("/v2/basket/lines", json={"town": "fakestown", "lines": [line]})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize(
    (
        "query",
        "amount",
        "leaf",
        "leaf_unit",
        "ean",
        "cp_name",
        "cp_unit",
        "cp_quantity",
        "price",
        "lemmas",
        "expected_pack_count",
        "expected_price",
    ),
    [
        # bare N milk -> 1 l packs (leaf default unit l)
        (
            "mlijeko",
            2,
            "mlijeko.trajno",
            "l",
            "333",
            "MLIJEKO CIEDE 1 L",
            "L",
            "1",
            "1.20",
            ["mlijeko"],
            2,
            2.4,
        ),
        # bare N produce -> kg (leaf default unit kg)
        (
            "krastavci",
            3,
            "povrce.krastavci",
            "kg",
            "111",
            "KRASTAVAC",
            "kg",
            "1",
            "1.50",
            ["krastavac"],
            3,
            4.5,
        ),
        # bare N eggs -> pieces (leaf default unit kom)
        (
            "jaja",
            6,
            "jaja",
            "kom",
            "444",
            "JAJA L",
            "kom",
            "1",
            "0.30",
            ["jaja"],
            6,
            1.8,
        ),
    ],
)
def test_unit_rule_bare_amount_uses_leaf_default_unit(
    monkeypatch,
    query,
    amount,
    leaf,
    leaf_unit,
    ean,
    cp_name,
    cp_unit,
    cp_quantity,
    price,
    lemmas,
    expected_pack_count,
    expected_price,
):
    monkeypatch.setenv("BASKET_FACTS", "1")
    body = _unit_client(
        monkeypatch,
        query,
        amount,
        leaf,
        leaf_unit,
        ean,
        cp_name,
        cp_unit,
        cp_quantity,
        price,
        lemmas,
    )
    line = body["stores"][0]["lines"][0]
    assert line["missing"] is False
    assert line["pack_count"] == expected_pack_count
    assert line["price"] == expected_price


def test_unit_rule_explicit_incompatible_size_excludes_line(monkeypatch):
    monkeypatch.setenv("BASKET_FACTS", "1")
    client = _tikvice_fixture(monkeypatch)
    r = client.post(
        "/v2/basket/lines",
        json={
            "town": "fakestown",
            "lines": [{"query": "krastavci", "amount": 2, "unit": "l"}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # kg-sold cucumbers cannot answer a litre request: every store missing.
    for store in body["stores"]:
        assert store["lines"][0]["missing"] is True
        assert store["lines"][0]["price"] is None
    assert body["ranking"] == []


def test_pack_for_none_candidate_shown_but_cannot_win(monkeypatch):
    """Ruling 2: a packaged staple answers with the store's modal pack via
    pack_for. A listing whose weight is unknown (no pack_for row) is shown
    (suggestions) but cannot win the sized comparison — even when it is the
    cheapest offer of its store."""
    monkeypatch.setenv("BASKET_FACTS", "1")
    products = [
        {"id": 10, "ean": "111", "name": None},  # store 1, NO pack_for row
        {"id": 15, "ean": "333", "name": None},  # store 1, pack_for row
        {"id": 20, "ean": "222", "name": None},  # store 2, pack_for row
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": "STOLNO ULJE",
            "category": "ULJE",
            "unit": "l",
            "quantity": "1",
        },
        {
            "id": 150,
            "product_id": 15,
            "code": "c15",
            "name": "STOLNO ULJE",
            "category": "ULJE",
            "unit": "l",
            "quantity": "1",
        },
        {
            "id": 200,
            "product_id": 20,
            "code": "c20",
            "name": "STOLNO ULJE",
            "category": "ULJE",
            "unit": "l",
            "quantity": "1",
        },
    ]
    prices = {
        100: [{"store_id": 1, "eff_price": Decimal("1.00")}],  # cheapest
        150: [{"store_id": 1, "eff_price": Decimal("1.80")}],
        200: [{"store_id": 2, "eff_price": Decimal("2.00")}],
    }
    _make_client(
        monkeypatch,
        town_row=_town(),
        stores=_stores(),
        products=products,
        chain_products=chain_products,
        prices=prices,
        matches={"stolno ulje": [(10, 0.9), (15, 0.85), (20, 0.8)]},
        lemmas_by_cp={100: ["ulje"], 150: ["ulje"], 200: ["ulje"]},
        facts_by_pid={
            10: _facts(10, "zac.umaci"),
            15: _facts(15, "zac.umaci"),
            20: _facts(20, "zac.umaci"),
        },
        packs_by_cid={150: _pack(150), 200: _pack(200)},  # 100 has NO pack
        query_lemmas={"stolno ulje": ["ulje"]},
    )
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    client = TestClient(app)
    r = client.post(
        "/v2/basket/lines",
        json={"town": "fakestown", "lines": [{"query": "stolno ulje", "amount": 1}]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    by_id = {s["store_id"]: s for s in body["stores"]}
    # Store 1: the known-pack offer wins over the cheaper unknown-weight one.
    chosen1 = by_id[1]["lines"][0]["chosen"]
    assert chosen1["ean"] == "333"
    assert chosen1["price"] == 1.8
    # Store 2 wins its line with its known-pack offer.
    assert by_id[2]["lines"][0]["chosen"]["ean"] == "222"
    # The unknown-weight listing is shown (suggestion) but cannot win.
    ambiguous = {a["line"]: a for a in body["ambiguous"]}
    suggestion_eans = {s["ean"] for s in ambiguous[0]["suggestions"]}
    assert "111" in suggestion_eans
    assert all(s["ean"] != "111" for s in [chosen1])
