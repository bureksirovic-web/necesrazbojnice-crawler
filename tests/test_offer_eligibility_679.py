"""#679. Exercise the scan and both exact-EAN basket routes without a DB."""

import asyncio
import datetime as dt
import re
import sqlite3
from contextlib import closing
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
        ("FROM cjena.current_store_prices", []),
        # #753 (merged from main): the akcija own-history read now goes to
        # cjena.price_spans, not public.prices — script it as empty history
        # (insufficient-history), exactly as the public.prices marker did.
        ("cjena.price_spans", []),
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
    client = TestClient(app)
    # The dominant reason decide() must report for the ineligible cheap row.
    client.expected_eligibility = {
        "stale": "stale",
        "undated": "stale",
        "wholesale": "wholesale",
        "loyalty": "conditional",
        "conditional": "conditional",
        "reviewed": "wholesale",
    }[request.param]
    return client, rows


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
    # #696/#608 additive-only: an unopposed ineligible offer is missing from
    # the totals, but still LISTED as an additive labelled sibling.
    (sibling,) = store["lines"][0]["ineligible"]
    assert sibling["eligibility"] == client.expected_eligibility
    assert sibling["store_id"] == 7
    assert sibling["chain_product_id"] == 202
    assert sibling["min_price"] == 1


def test_unopposed_ineligible_offer_is_listed_beside_the_winner(offers):
    """#696: the labelled sibling is additive — it never displaces the
    eligible winner (chosen/price stay the eligible minimum)."""
    client, _ = offers
    store = _lines(client)
    lp = store["lines"][0]
    # qty 2 x the eligible minimum 3 -> 6; the ineligible raw 1 stays out.
    assert lp["chosen"] is not None and lp["price"] == 6
    (sibling,) = lp["ineligible"]
    assert sibling["eligibility"] == client.expected_eligibility
    assert sibling["store_id"] == 7
    assert sibling["chain_product_id"] == 202
    assert sibling["min_price"] == 1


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


def _club_quote():
    return _row(
        101,
        7,
        Decimal("2"),
        regular_price=Decimal("3"),
        special_price=Decimal("2"),
        unit_price=Decimal("4"),
        special_sale_type="Club",
    )


@pytest.mark.parametrize("source_rate", [Decimal("4"), Decimal("6")])
def test_club_discount_keeps_regular_quote(source_rate):
    club = _club_quote()
    club["unit_price"] = source_rate
    retail = v2.RetailEligibility(
        dt.date.today(), {101: {"id": 101, "name": "BRAŠNO 500 g"}, 202: {"id": 202}}
    )
    for other, expected in [("4", "3"), ("2.50", "2.50")]:
        rows = [club, _row(202, 7, Decimal(other))]
        winner = v2._cheapest_price_rows(rows, EAN_BY_CP, retail)[7, EAN]
        assert winner["eff_price"] == Decimal(expected)
        if expected == "3":
            assert winner["unit_price"] == 6
            assert winner["special_price"] is winner["special_sale_type"] is None
    assert club["eff_price"] == 2
    assert club["unit_price"] == source_rate


@pytest.mark.parametrize("rate", [None, "0.08", "0.10", "0.50"])
def test_regular_egg_price_needs_independent_unit_evidence(rate):
    from tests.test_fix_801_scale import _cp

    cp = _cp(101, "JAJA M 10/1", "10", "KOM")
    row = _club_quote()
    row.update(
        regular_price=Decimal("0.10"),
        special_price=Decimal("0.08"),
        eff_price=Decimal("0.08"),
        unit_price=Decimal(rate) if rate else None,
    )
    original = row.copy()
    chains = {1: "pivac"}
    retail = v2.RetailEligibility(row["price_date"], {101: cp}, chain_by_id=chains)
    quote = retail.quote(row)
    assert row == original
    assert quote is not None
    assert quote["eff_price"] == Decimal("0.10")
    chain = v2._aggregate_chains([cp], [quote], chains)["pivac"][0]
    assert chain["unit_price_min"] is None
    assert quote["unit_price"] is None
    assert retail.pack(cp, quote, "pivac") is None
    assert (
        v2._pack_parity_fields(
            cp, chain_code="pivac", price_row=quote, product_name=None
        )["unit_price_min"]
        is None
    )


def test_card_reader_is_not_a_promotion():
    row = _row(101, 7, Decimal("21.99"))
    for name, payable in [
        ("Maxpower Čitač kartica", True),
        ("Popust uz karticu", False),
        ("Brašno 500 g s karticom", False),
        ("Brašno 500 g sa karticom", False),
    ]:
        retail = v2.RetailEligibility(dt.date.today(), {101: {"name": name}})
        assert bool(v2._cheapest_price_rows([row], EAN_BY_CP, retail)) is payable


@pytest.mark.parametrize("name", ["BRAŠNO 500 g 4/1", "BRAŠNO 500 g GASTRO 4/1"])
def test_reviewed_retail_pack_overrides_case(monkeypatch, name):
    client = _make_client(
        monkeypatch,
        {"id": 1, "slug": "zagreb", "name": "Zagreb"},
        [{"store_id": 1, "chain_code": "metro"}],
        [{"id": 10, "ean": EAN}],
        [{"id": 101, "product_id": 10, "name": name}],
        {101: {1: Decimal("3")}},
        {"brasno": [(10, 0.9)]},
    )
    pack = OfferPack(101, "mass", 0.5, 1, 0.5, False, "rule", False, None, "test")
    packs = AsyncMock(return_value=[])
    monkeypatch.setattr(v2, "pack_for", packs)
    assert _lines(client)["total"] is None
    packs.return_value = [pack]
    for line in ({"ean": EAN}, {"query": "brasno"}):
        body = client.post(
            "/v2/basket/lines", json={"town": "zagreb", "lines": [line]}
        ).json()
        cell = body["stores"][0]["lines"][0]
        assert cell["payable"] and not cell["chosen"]["wholesale_case"]
        assert cell["chosen"]["unit_price"] == "6,00 €/kg"


def test_unusable_reviewed_pack_keeps_gastro_wholesale(monkeypatch):
    """#680 finding 1: an active OfferPack with no usable size and no
    resolvable unit is NOT reviewed retail evidence — the wholesale name
    check must still reject the GASTRO listing, and the losing row stays a
    labelled wholesale sibling whose wholesale_case matches the rejection."""
    client = _make_client(
        monkeypatch,
        {"id": 1, "slug": "zagreb", "name": "Zagreb"},
        [{"store_id": 7, "chain_code": "lidl"}],
        [{"id": 10, "ean": EAN}],
        [
            {"id": 101, "product_id": 10, "name": "KEKS 500 g"},
            {"id": 202, "product_id": 10, "name": "KEKS GASTRO"},
        ],
        {101: {7: Decimal("3")}, 202: {7: Decimal("1")}},
        {"keks": [(10, 0.9)]},
    )
    monkeypatch.setattr(
        v2,
        "pack_for",
        AsyncMock(
            return_value=[
                None,
                OfferPack(202, None, None, 1, None, False, None, False, None, "test"),
            ]
        ),
    )
    store = _lines(client)
    lp = store["lines"][0]
    assert lp["chosen"]["chain_product_id"] == 101
    assert lp["price"] == 6
    (sibling,) = lp["ineligible"]
    assert sibling["eligibility"] == "wholesale"
    assert sibling["chain_product_id"] == 202
    assert sibling["min_price"] == 1
    assert sibling["wholesale_case"] is True
    # The query route reports the same rejection with the same flag.
    body = client.post(
        "/v2/basket/lines", json={"town": "zagreb", "lines": [{"query": "keks"}]}
    ).json()
    q_lp = body["stores"][0]["lines"][0]
    assert q_lp["chosen"]["chain_product_id"] == 101
    (q_sibling,) = q_lp["ineligible"]
    assert q_sibling["eligibility"] == "wholesale"
    assert q_sibling["chain_product_id"] == 202
    assert q_sibling["wholesale_case"] is True


def test_unproven_conditional_quote_is_not_a_payable_winner(monkeypatch):
    """#680 finding 2: a conditional row repriced to regular WITHOUT
    independent unit evidence cannot win the exact-EAN headline; the
    ordinary row wins and the conditional row stays a labelled sibling."""
    client = _make_client(
        monkeypatch,
        {"id": 1, "slug": "zagreb", "name": "Zagreb"},
        [{"store_id": 7, "chain_code": "lidl"}],
        [{"id": 10, "ean": EAN}],
        [
            {"id": 101, "product_id": 10, "name": "BRAŠNO 500 g"},
            {"id": 202, "product_id": 10, "name": "BRAŠNO 500 g"},
        ],
        {
            101: {7: Decimal("3")},
            202: {
                7: {
                    "eff_price": Decimal("1"),
                    "regular_price": Decimal("2"),
                    "special_price": Decimal("1"),
                    "unit_price": None,
                    "special_sale_type": "Loyalty card",
                }
            },
        },
        {"brasno": [(10, 0.9)]},
    )
    monkeypatch.setattr(v2, "pack_for", AsyncMock(return_value=[]))
    store = _lines(client)
    lp = store["lines"][0]
    assert lp["chosen"]["chain_product_id"] == 101
    assert lp["price"] == 6
    (sibling,) = lp["ineligible"]
    assert sibling["eligibility"] == "conditional"
    assert sibling["chain_product_id"] == 202
    assert sibling["min_price"] == 1
    assert sibling["wholesale_case"] is False


def test_search_sibling_wholesale_flag_matches_label():
    """#680 finding 3: the search-side sibling serializer must not ship
    eligibility="wholesale" together with wholesale_case=false."""
    cps = [{"id": 202, "chain_id": 1, "code": "202", "name": "KEKS GASTRO"}]
    row = {
        "chain_product_id": 202,
        "store_id": 7,
        "eff_price": 1,
        "price_date": None,
        "wholesale_case": None,
    }
    (out,) = v2._ineligible_chain_rows(cps, [(row, "wholesale")], {1: "lidl"}, None)
    assert out["eligibility"] == "wholesale"
    assert out["wholesale_case"] is True
    (stale,) = v2._ineligible_chain_rows(cps, [(row, "stale")], {1: "lidl"}, None)
    assert stale["eligibility"] == "stale"
    assert stale["wholesale_case"] is False


def test_club_query_uses_regular_price_and_flags(monkeypatch):
    client = _make_client(
        monkeypatch,
        {"id": 1, "slug": "zagreb", "name": "Zagreb"},
        [{"store_id": 7, "chain_code": "lidl"}],
        [{"id": 10, "ean": EAN}],
        [{"id": 101, "product_id": 10, "name": "BRAŠNO 500 g"}],
        {101: {7: _club_quote()}},
        {"brasno": [(10, 0.9)]},
    )
    monkeypatch.setattr(v2, "pack_for", AsyncMock(return_value=[]))
    body = client.post(
        "/v2/basket/lines", json={"town": "zagreb", "lines": [{"query": "brasno"}]}
    ).json()
    chosen = body["stores"][0]["lines"][0]["chosen"]
    assert chosen["price"] == 3 and chosen["unit_price"] == "6,00 €/kg"
    assert not chosen["conditional"] and not chosen["is_special"]


def test_search_checks_age_of_snapshot_before_limit():
    sql, args = v2._search_match_sql(
        "keks", 1, None, False, scoped=True, basket_patterns=None, ranked=True
    )
    cutoff = f"offer.price_date >= ${len(args) + 2}::date - 7"
    assert (
        sql.index(cutoff) < sql.index("GROUP BY cp.product_id") < sql.index("LIMIT $3")
    )


@pytest.mark.parametrize(
    ("name", "sale", "special", "reviewed", "expected"),
    [
        ("Keks GASTRO 4/1", None, None, None, 2),
        ("Keks", None, None, True, 2),
        # #680: an active row without usable size/unit is NOT reviewed
        # evidence — the wholesale name check must apply to it.
        ("Keks GASTRO", None, None, False, 2),
        # A usable reviewed retail pack still suppresses the name check.
        ("Keks GASTRO", None, None, "retail", 1),
        ("Keks uz karticu", None, None, False, 2),
        ("Keks", "2+1", None, None, 2),
        ("Keks", "Loyalty card", 1, None, 1),
        ("Keks", "AKCIJA", None, None, 1),
    ],
)
def test_town_search_limit_skips_ineligible_offers(
    monkeypatch, name, sale, special, reviewed, expected
):
    """Run the actual pre-limit filter on two fresh, equally ranked matches."""
    reader = AsyncMock()
    reader.fetch.return_value = []
    monkeypatch.setattr(v2, "_v2db", lambda: reader)
    asyncio.run(
        v2._search_matched_product_ids(
            "keks", 1, None, False, store_ids=[7], price_date=dt.date.today()
        )
    )
    sql = reader.fetch.await_args.args[0]
    before_limit, _ = sql.split("LIMIT $3")
    predicate = before_limit.split("offer.eff_price > 0")[1].split("OFFSET 0")[0]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("ATTACH ':memory:' AS cjena")
        db.execute(
            "CREATE TABLE cjena.offer_pack_active("
            "chain_product_id, wholesale_case, size, inner_qty, family)"
        )
        if reviewed is not None:
            # True = reviewed wholesale case; False = unusable active row
            # (no size, no family); "retail" = usable reviewed retail pack.
            pack_row = {
                True: (1, 1, None, None, None),
                False: (1, 0, None, None, None),
                "retail": (1, 0, 0.5, None, "mass"),
            }[reviewed]
            db.execute(
                "INSERT INTO cjena.offer_pack_active VALUES (?, ?, ?, ?, ?)",
                pack_row,
            )
        # PostgreSQL uses \y for a word boundary.
        db.create_function("immutable_unaccent", 1, v2.fold_name)
        db.create_function(
            "regexp_like",
            2,
            lambda text, pattern: bool(re.search(pattern.replace(r"\y", r"\b"), text)),
        )
        winner = db.execute(
            f"""
            WITH cp(id, name, unit) AS (VALUES (1, ?, 'kg'), (2, 'Keks 500 g', 'kg')),
                 offer(id, special_sale_type, special_price, regular_price)
                 AS (VALUES (1, ?, ?, 3), (2, NULL, NULL, 3))
            SELECT cp.id FROM cp JOIN offer USING (id)
            WHERE TRUE {predicate}
            ORDER BY cp.id LIMIT 1
            """,
            (name, sale, special),
        ).fetchone()
    assert winner == (expected,)


def test_missing_pack_view_keeps_name_and_sale_filters(monkeypatch):
    reader = AsyncMock()
    reader.fetch.side_effect = [v2.UndefinedTableError(), []]
    monkeypatch.setattr(v2, "_v2db", lambda: reader)
    asyncio.run(
        v2._search_matched_product_ids(
            "keks", 1, None, True, store_ids=[7], price_date=dt.date.today()
        )
    )
    primary, fallback = reader.fetch.await_args_list
    assert primary.args[1:] == fallback.args[1:]
    assert "offer_pack_active" not in fallback.args[0]
    assert v2.RetailEligibility.search_sql("offer") in fallback.args[0]


def test_staple_search_checks_retail_before_both_limits():
    sql = v2._staple_candidate_sql(0, "kava", [])
    lexical, fuzzy = " ".join(sql.split()).split("UNION ALL SELECT * FROM (")
    for mode in (lexical, fuzzy):
        before_limit, _ = mode.split("LIMIT $")
        assert "unnest(scope.store_ids)" in before_limit
        # #716: the reviewed-pack wholesale classification must ride in the
        # pre-limit SQL scope too, not only in the Python filter — a reviewed
        # wholesale case otherwise consumes a candidate slot before LIMIT.
        assert (
            " ".join(
                v2.RetailEligibility.search_sql("p", v2._REVIEWED_WHOLESALE_SQL).split()
            )
            in before_limit
        )
        assert "offer_pack_active" in before_limit


@pytest.fixture
def town_search(monkeypatch):
    from tests.test_search_store_identity_425 import DATE, SearchDB

    db = SearchDB()
    scope = v2._TownOfferScope({}, db.locations, None, {})
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_product_store_scope", AsyncMock(return_value=scope))
    monkeypatch.setattr(v2._lemma_lookup, "ensure_loaded", AsyncMock(return_value={}))
    monkeypatch.setattr(v2, "_canonical_names_for_products", AsyncMock(return_value={}))
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    app.dependency_overrides[v2.enforce_rate_limit] = lambda: None
    client = TestClient(app)
    client.params = {"q": "keks", "town": "djakovo", "date": DATE}
    return client


def test_rejected_exact_match_allows_fuzzy(town_search, monkeypatch):
    from tests.test_search_store_identity_425 import SECOND_EAN

    case = OfferPack(101, "mass", 1, 4, 4, True, "rule", False, None, "test")
    monkeypatch.setattr(v2, "pack_for", AsyncMock(return_value=[case]))

    async def match(query, size, chains, fuzzy, **kwargs):
        if kwargs["exclude_product_ids"]:
            return []
        return [(2 if fuzzy else 1, 0.9)]

    monkeypatch.setattr(v2, "_search_matched_product_ids", match)
    body = town_search.get("/v2/search/").json()
    assert [p["ean"] for p in body["products"]] == [SECOND_EAN]
    assert body["match"] == "fuzzy"


@pytest.mark.parametrize("keep_first", [False, True])
def test_rejected_pages_share_one_candidate_budget(
    town_search, monkeypatch, keep_first
):
    requested = assembled = 0

    async def match(query, size, chains, fuzzy, **kwargs):
        nonlocal requested
        start = requested
        requested += size
        assert requested <= 200
        return [(pid, 0.9) for pid in range(start, requested)]

    async def reject(ids, *args, rejected, **kwargs):
        nonlocal assembled
        assembled += len(ids)
        rejected.update(ids)
        if keep_first and 0 in ids:
            rejected.remove(0)
            return [{"_product_id": 0, "ean": EAN, "chains": [{"min_price": 1}]}]
        return []

    monkeypatch.setattr(v2, "_search_matched_product_ids", match)
    monkeypatch.setattr(v2, "_build_products_response", reject)
    body = town_search.get(
        "/v2/search/", params={"limit": 2 if keep_first else 1}
    ).json()
    assert requested == assembled == 200
    assert [p["ean"] for p in body["products"]] == ([EAN] if keep_first else [])
    assert body["degraded"] is True


@pytest.mark.parametrize("fresh_store", [11, 14])
@pytest.mark.parametrize("reason", ["stale", "reviewed"])
def test_search_refills_rejected_page_before_nearby(monkeypatch, fresh_store, reason):
    from tests.test_search_store_identity_425 import DATE, SECOND_EAN, SearchDB

    class Catalog(SearchDB):
        def dataset(self):
            return [(1, EAN, "Keks", 101, 1), (2, SECOND_EAN, "Keks 1 kg", 102, 1)]

        async def fetch(self, sql, *args, **kwargs):
            if (
                "FROM public.chain_products listing" in sql
                and "JOIN public.stores store" in sql
            ):
                return (
                    [_row(102, 14, Decimal("3"), price_date=DATE)]
                    if 102 in args[0]
                    else []
                )
            rows = await super().fetch(sql, *args, **kwargs)
            if "AS score" in sql:
                excluded = args[-1] if "cp.product_id <> ALL" in sql else []
                return [r for r in rows if r["product_id"] not in excluded][: args[2]]
            return rows

    db = Catalog()
    day = DATE - dt.timedelta(days=8) if reason == "stale" else DATE
    db.rows = [(101, 11, day, "1", True), (102, fresh_store, DATE, "3", True)]
    scope = v2._TownOfferScope(
        {},
        db.locations,
        None,
        {14: {"store_id": 14, "nearby": True, "distance_m": 500}},
    )
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_product_store_scope", AsyncMock(return_value=scope))
    monkeypatch.setattr(v2._lemma_lookup, "ensure_loaded", AsyncMock(return_value={}))
    monkeypatch.setattr(v2, "_canonical_names_for_products", AsyncMock(return_value={}))
    case = OfferPack(101, "mass", 1, 4, 4, True, "rule", False, None, "test")
    monkeypatch.setattr(
        v2, "pack_for", AsyncMock(return_value=[case] if reason == "reviewed" else [])
    )
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    app.dependency_overrides[v2.enforce_rate_limit] = lambda: None
    body = (
        TestClient(app)
        .get(
            "/v2/search/",
            params={"q": "keks", "town": "djakovo", "date": DATE, "limit": 1},
        )
        .json()
    )
    (product,) = body["products"]
    assert product["ean"] == SECOND_EAN
    assert product["chains"][0]["min_price"] == 3
    assert product["has_town_offer"] == (fresh_store == 11)


def _detail_client(monkeypatch, rows, name_202, packs=None):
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
            name=name_202 if cp_id == 202 else product["name"],
            chain_id=1,
            product_id=501,
            code=str(cp_id),
            category=None,
        )
        for cp_id in EAN_BY_CP
    ]
    db = _scripted_basket_db(rows)
    db.script[:0] = [
        ("FROM public.products", [product]),
        ("FROM public.chain_products", listings),
        ("FROM cjena.current_store_prices", []),
        # #753 (merged from main): the akcija own-history read now goes to
        # cjena.price_spans, not public.prices — script it as empty history
        # (insufficient-history), exactly as the public.prices marker did.
        ("cjena.price_spans", []),
        ("cjena.chain_latest_price", []),
    ]
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_latest_prices", AsyncMock(return_value=rows))
    monkeypatch.setattr(v2, "_canonical_names_for_products", AsyncMock(return_value={}))
    monkeypatch.setattr(v2, "fetch_product_info", AsyncMock(return_value=None))
    monkeypatch.setattr(v2, "pack_for", AsyncMock(return_value=packs or []))
    monkeypatch.setenv("SCAN_ALIAS", "0")
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    app.dependency_overrides[v2.enforce_rate_limit] = lambda: None
    return TestClient(app)


def test_stale_offer_is_listed_with_label_and_raw_values(monkeypatch):
    # #679 AC2: the ineligible offer no longer vanishes — it is listed with
    # its dominant reason and its RAW price/date, while the eligible offer
    # keeps the headline.
    today = dt.date.today()
    stale_date = today - dt.timedelta(days=8)
    rows = [
        _row(202, 7, Decimal("1"), price_date=stale_date),
        _row(
            101,
            7,
            Decimal("3"),
            price_date=today - dt.timedelta(days=7),
            special_sale_type="AKCIJA",
        ),
    ]
    client = _detail_client(monkeypatch, rows, "BRAŠNO 500 g")
    detail = client.get(f"/v2/products/{EAN}/").json()
    (chain,) = detail["chains"]
    assert chain["min_price"] == 3 and chain["code"] == "101"
    (entry,) = detail["ineligible"]
    assert entry["eligibility"] == "stale"
    assert entry["min_price"] == 1
    assert entry["price_date"] == stale_date.isoformat()
    assert entry["store_id"] == 7


def test_wholesale_case_offer_is_listed_with_label(monkeypatch):
    today = dt.date.today()
    rows = [
        _row(202, 7, Decimal("1"), price_date=today),
        _row(
            101,
            7,
            Decimal("3"),
            price_date=today - dt.timedelta(days=7),
            special_sale_type="AKCIJA",
        ),
    ]
    client = _detail_client(monkeypatch, rows, "BRAŠNO 500 g GASTRO 4/1")
    detail = client.get(f"/v2/products/{EAN}/").json()
    (chain,) = detail["chains"]
    assert chain["min_price"] == 3
    (entry,) = detail["ineligible"]
    assert entry["eligibility"] == "wholesale"
    assert entry["min_price"] == 1
    assert entry["price_date"] == today.isoformat()


def test_conditional_offer_is_listed_with_label(monkeypatch):
    today = dt.date.today()
    rows = [
        _row(202, 7, Decimal("1"), price_date=today, special_sale_type="2+1"),
        _row(
            101,
            7,
            Decimal("3"),
            price_date=today - dt.timedelta(days=7),
            special_sale_type="AKCIJA",
        ),
    ]
    client = _detail_client(monkeypatch, rows, "BRAŠNO 500 g")
    detail = client.get(f"/v2/products/{EAN}/").json()
    assert detail["chains"][0]["min_price"] == 3
    (entry,) = detail["ineligible"]
    assert entry["eligibility"] == "conditional"


def test_all_eligible_group_has_no_ineligible_key(monkeypatch):
    today = dt.date.today()
    rows = [
        _row(101, 7, Decimal("3"), price_date=today - dt.timedelta(days=7)),
    ]
    client = _detail_client(monkeypatch, rows, "BRAŠNO 500 g")
    detail = client.get(f"/v2/products/{EAN}/").json()
    assert detail["chains"][0]["min_price"] == 3
    assert "ineligible" not in detail


def test_town_search_lists_ineligible_offers(offers, monkeypatch):
    # Search shares _build_products_response, so the additive labels ride
    # along on town-scoped search results too.
    client, rows = offers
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
    (product,) = search["products"]
    assert product["chains"][0]["min_price"] == 3
    (entry,) = product["ineligible"]
    cheap = rows[0]
    assert entry["store_id"] == cheap["store_id"]
    assert entry["min_price"] == float(cheap["eff_price"])
    assert entry["eligibility"] in {"stale", "wholesale", "conditional"}
