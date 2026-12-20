"""#679. Table-driven contract of the single eligibility rule.

`RetailEligibility.quote` is the one server-side predicate. Every case is
exercised twice: as the cheapest candidate beside a payable alternative
(the alternative must win) and as the only candidate (nothing may be
shown, so no ineligible offer can be quoted as "the cheapest").
"""

import datetime as dt
from decimal import Decimal

import pytest

from service.basket_lines import RetailEligibility
from service.routers.v2 import _cheapest_price_rows
from tests.test_basket_price_index_36 import _row

TODAY = dt.date(2026, 12, 20)
EAN = "3850000000017"
EAN_BY_CP = {101: EAN, 202: EAN}

#: case -> (listing name of the cheap row, row overrides, expected label)
CASES = {
    "normal": ("Brasno 500 g", {}, None),
    "stale": ("Brasno 500 g", {"price_date": TODAY - dt.timedelta(days=8)}, "stale"),
    "undated": ("Brasno 500 g", {"price_date": None}, "stale"),
    "future": ("Brasno 500 g", {"price_date": TODAY + dt.timedelta(days=1)}, "stale"),
    "week_old_ok": (
        "Brasno 500 g",
        {"price_date": TODAY - dt.timedelta(days=7)},
        None,
    ),
    "wholesale_name": ("Brasno 500 g GASTRO 4/1", {}, "wholesale"),
    "wholesale_flag": ("Brasno 500 g", {"wholesale_case": True}, "wholesale"),
    "loyalty_sale_type": (
        "Brasno 500 g",
        {"special_sale_type": "Loyalty card"},
        "conditional",
    ),
    "loyalty_name": ("Brasno 500 g uz karticu", {}, "wholesale"),
    "lidl_plus": ("Brasno 500 g cijena uz Plus karticu", {}, "wholesale"),
    "lidl_plus_karticom": ("Brasno 500 g s Lidl Plus karticom", {}, "wholesale"),
    "konzum_plus": ("Konzum Plus kartica Brasno 500 g", {}, "wholesale"),
    "dm_kartica": ("Cijena s DM karticom Brasno 500 g", {}, "wholesale"),
    "vlasnici_kartice": ("Cijena za vlasnike kartice Brasno", {}, "wholesale"),
    "card_reader": ("Citac kartica USB", {}, None),
    "memory_card": ("Memorijska kartica 64 GB", {}, None),
    "sd_card": ("SD kartica 32 GB", {}, None),
    "member_price": (
        "Brasno 500 g",
        {"special_sale_type": "Cijena za članove"},
        "conditional",
    ),
    "member_offer": (
        "Brasno 500 g",
        {"special_sale_type": "Ponuda za članove"},
        "conditional",
    ),
    "member_clanska": (
        "Brasno 500 g",
        {"special_sale_type": "članska cijena"},
        "conditional",
    ),
    "moje_dm": ("Brasno 500 g", {"special_sale_type": "Moje dm"}, "conditional"),
    "digital_coupon": (
        "Brasno 500 g",
        {"special_sale_type": "Digitalni kupon"},
        "conditional",
    ),
    "klub": ("Brasno 500 g", {"special_sale_type": "Klub popust"}, "conditional"),
    "multibuy": ("Brasno 500 g", {"special_sale_type": "2+1"}, "conditional"),
}


def _setup(case: str):
    name, over, label = CASES[case]
    cheap = _row(202, 7, Decimal("1"), **{"price_date": TODAY, **over})
    ordinary = _row(101, 7, Decimal("3"), price_date=TODAY)
    listings = {
        101: {"id": 101, "chain_id": 1, "name": "Brasno 500 g"},
        202: {"id": 202, "chain_id": 1, "name": name},
    }
    return cheap, ordinary, RetailEligibility(TODAY, listings), label


@pytest.mark.parametrize("case", CASES)
def test_as_cheapest_candidate(case):
    cheap, ordinary, eligible, label = _setup(case)
    winner = _cheapest_price_rows([cheap, ordinary], EAN_BY_CP, eligible)[(7, EAN)]
    if label is None:
        assert winner["chain_product_id"] == 202
        assert winner["eff_price"] == Decimal("1")
    else:
        assert winner["chain_product_id"] == 101
        assert winner["eff_price"] == Decimal("3")


@pytest.mark.parametrize("case", CASES)
def test_as_only_candidate(case):
    cheap, _ordinary, eligible, label = _setup(case)
    ranked = _cheapest_price_rows([cheap], EAN_BY_CP, eligible)
    assert (eligible.quote(cheap) is not None) == (label is None)
    assert bool(ranked) == (label is None)
    if label is not None:
        assert eligible.label(cheap) == label


def test_loyalty_quote_keeps_reviewed_one_unit_pack():
    """A reviewed 1 kg pack proves its own per-kg price after the club discount."""
    from service.product_facts import OfferPack

    row = _row(
        202,
        7,
        Decimal("2"),
        price_date=TODAY,
        regular_price=Decimal("3"),
        special_price=Decimal("2"),
        special_sale_type="Loyalty card",
        unit_price=Decimal("3"),
    )
    pack = OfferPack(202, "mass", 1, 1, 1, False, "rule", False, None, "test")
    eligible = RetailEligibility(
        TODAY,
        {202: {"id": 202, "chain_id": 1, "name": "Brasno 1 kg", "unit": "kg"}},
        {202: pack},
    )
    quote = eligible.quote(row)
    assert quote is not None
    assert quote["eff_price"] == Decimal("3")
    assert quote["unit_price"] == Decimal("3")
    assert not quote["_unit_price_unproven"]
    chain = {7: "konzum"}
    assert eligible.pack(eligible.listings[202], quote, chain.get(7)) is not None


def test_product_fallback_skips_rejected_nearest_offer(monkeypatch):
    """#679. A rejected nearer case cannot hide the eligible farther offer."""
    import asyncio
    from unittest.mock import AsyncMock

    from service.routers import v2

    def row(cp_id, store, eff, distance, name):
        return {
            **_row(cp_id, store, Decimal(eff), price_date=TODAY),
            "product_id": 1,
            "name": name,
            "quantity": None,
            "unit": None,
            "chain": "konzum",
            "city": "Zagreb",
            "address": f"A {store}",
            "distance_m": distance,
            "chain_id": 1,
        }

    rows = [
        row(101, 1, "1", 100.0, "Brasno 500 g GASTRO 4/1"),
        row(102, 2, "3", 900.0, "Brasno 500 g"),
    ]
    db = AsyncMock()
    db.fetch.return_value = rows
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_chain_products_ids", AsyncMock(return_value=[101, 102]))
    monkeypatch.setattr(
        v2, "_resolve_town", AsyncMock(return_value={"lat": 1, "lon": 1})
    )
    monkeypatch.setattr(v2, "_reviewed_packs", AsyncMock(return_value={}))
    monkeypatch.setattr(v2, "_chain_id_to_code", AsyncMock(return_value={1: "konzum"}))
    out = asyncio.run(v2._product_price_fallback(1, "zagreb", TODAY, None, 5.0, False))
    assert out["nearby_offer"]["address"] == "A 2"
    assert out["national_price_range"]["min"] == 3.0


def test_label_is_read_from_the_decider():
    """label() has no rejection order of its own: it reports decide()'s reason."""
    for case in CASES:
        cheap, _o, eligible, label = _setup(case)
        quote, reason = eligible.decide(cheap)
        assert (quote is None) == (label is not None)
        if label is not None:
            assert reason == label == eligible.label(cheap)


def test_search_sql_matches_quote_on_seeded_db(v2_dsn):
    """Parity: the SQL pre-filter and quote() agree on every name/sale-type case."""
    import asyncio

    import asyncpg

    sale_types = [None] + [c[1].get("special_sale_type") for c in CASES.values()]
    names = [c[0] for c in CASES.values()]
    sql = RetailEligibility.search_sql("offer")

    async def run():
        conn = await asyncpg.connect(v2_dsn)
        try:
            out = {}
            for name in names:
                for sale in sale_types:
                    got = await conn.fetchval(
                        "SELECT 1 FROM (SELECT $1::text AS name) cp, "
                        "(SELECT $2::text AS special_sale_type, "
                        "NULL::numeric AS special_price, "
                        "NULL::numeric AS regular_price) offer "
                        "WHERE TRUE " + sql,
                        name,
                        sale,
                    )
                    out[(name, sale)] = got == 1
            return out
        finally:
            await conn.close()

    sql_result = asyncio.run(run())
    for (name, sale), sql_ok in sql_result.items():
        row = _row(202, 7, Decimal("1"), price_date=TODAY, special_sale_type=sale)
        listings = {202: {"id": 202, "chain_id": 1, "name": name}}
        py_ok = RetailEligibility(TODAY, listings).quote(row) is not None
        assert sql_ok == py_ok, (name, sale)
