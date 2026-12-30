"""Metro/Roto retail multipacks on EAN (barcode) basket lines.

Findings (traced before changing anything)
------------------------------------------
Call path for a barcode line:

* ``POST /v2/basket/lines`` (``service/routers/v2.py:basket_lines``) ->
  ``service/basket_lines.basket_lines_response`` -> ``_validate_lines``
  turns ``{"ean": ...}`` into an ``EanLine`` (``query`` lines become
  ``QueryLine`` and take a different path).
* ``basket_lines_response`` runs one ``_ean_line_prices`` task per
  distinct EAN (deduplicated by ``(ean, qty)``, ``asyncio.TaskGroup``).
* ``_ean_line_prices`` fetches ``public.products`` by EAN, then ALL
  ``public.chain_products`` for that ``product_id`` (every chain, not
  only the in-scope stores), then ``_latest_prices`` for those listings
  restricted to the in-scope ``store_ids`` only, builds a
  ``RetailEligibility`` (listings, ``_reviewed_packs``, ``chain_by_store``)
  and selects winners with ``_cheapest_price_rows`` -> ``eligible.quote``.
  Rejected rows are re-checked with ``eligible.quote``/``eligible.label``
  for the additive ``ineligible`` sibling.
* ``RetailEligibility.decide`` rejects, in order: stale (>7 days / no
  date / non-positive), ``row["wholesale_case"]``, reviewed
  ``wholesale_case``, missing listing, ``is_payable_retail`` (gastro/
  horeca, loyalty/conditional name markers), then the canonical pack:
  ``canonicalise_pack`` marks a name with a count (``4/1``,
  ``2X55G``) at a chain in ``_WHOLESALE_CHAINS`` (metro/roto) as
  ``wholesale_case`` and ``decide`` returns ``"wholesale"``. The
  chosen payload's ``wholesale_case`` comes from ``eligible.pack``.
* Word lines take ``_line_listing_data`` -> ``_evaluate_line_candidates``
  -> ``decide`` with a ``RetailEligibility`` built without any
  cross-chain evidence; search uses ``search_sql`` / its own
  ``RetailEligibility`` the same way. Neither path has an EAN.

Data about other chains already available on the EAN path: the
all-chain ``chain_products`` rows (chain_id, name, quantity, unit) and
the reviewed packs for every listing. Prices, however, are fetched
only for in-scope stores -- there is no other-chain price, no other-
chain median and no chain-count anywhere in the path. The rescue
therefore needs exactly one extra, request-level, bound-parameter
query for the distinct requested EANs (see
``_other_chain_evidence_for_eans``); nothing per line, and no change
to word lines or search.

Rescue rule under test: only for EAN lines, only when ``decide`` would
reject on the canonical name-count at a wholesale chain, keep the
offer when the same barcode is sold by >=3 other (non-wholesale)
chains and the FINAL payable price -- the regular price for a
conditional/loyalty sale, not the promotional ``eff_price`` -- is
within [median/2, 2*median] of those chains' median price. Everything
else (gastro/horeca, loyalty, stale, reviewed wholesale, row flag,
feed-quantity cases) stays out. The median query runs only after
the normal reads, only for barcodes with such a rejected offer, with
an 800 ms statement timeout of its own; its cancellation/timeout
drops the rescue (``{}``) instead of failing the basket.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal, InvalidOperation
from unittest.mock import AsyncMock

import asyncpg
import pytest
from fastapi import HTTPException

import service.basket_lines as bl
import service.routers.v2 as v2mod
from service.basket_lines import EanLine, RetailEligibility
from service.pack_size import _WHOLESALE_CHAINS
from service.product_facts import OfferPack
from tests._db_provision import _pg, deprovision, provision_scratch

TODAY = dt.date(2026, 12, 20)
JAMNICA_EAN = "3858890874525"
ARF_EAN = "3850105174895"


def _row(cp_id, store_id, eff, **over):
    row = {
        "chain_product_id": cp_id,
        "store_id": store_id,
        "price_date": TODAY,
        "eff_price": eff,
        "regular_price": eff,
        "special_price": None,
        "unit_price": None,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": None,
        "best_price_30": None,
    }
    row.update(over)
    return row


def _metro_eligibility(name, ean, evidence, *, store_chain="metro", packs=None):
    """Eligibility as _ean_line_prices builds it for one Metro listing."""
    cp = {"id": 101, "chain_id": 1, "name": name, "quantity": None, "unit": None}
    return RetailEligibility(
        TODAY,
        {101: cp},
        packs or {},
        chain_by_store={7: store_chain},
        ean_by_cp={101: ean},
        other_chain_evidence=evidence,
    )


# ---------------------------------------------------------------------------
# Aggregation of the one request-level query (in PostgreSQL)
# ---------------------------------------------------------------------------


def test_evidence_query_is_one_bound_parameter_fetch(monkeypatch):
    """The request-level query: one fetch, EANs as $1, date as $2,
    wholesale chains as $3, no interpolation of the EANs into the SQL
    text. PostgreSQL aggregates: median per (barcode, chain), then
    count + median of those per barcode, HAVING >= 3 chains -- so the
    fetch returns at most one row per barcode, already aggregated, as
    Decimal."""
    captured = {}

    class FakeDb:
        async def fetch(self, sql, *args, **kwargs):
            captured["sql"] = sql
            captured["args"] = args
            return [
                {"ean": JAMNICA_EAN, "chain_count": 3, "median": Decimal("3.50")},
            ]

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeDb())
    out = asyncio.run(bl._other_chain_evidence_for_eans([JAMNICA_EAN], TODAY))
    assert out == {JAMNICA_EAN: (3, Decimal("3.50"))}
    assert isinstance(out[JAMNICA_EAN][1], Decimal)
    assert captured["args"][0] == [JAMNICA_EAN]
    assert captured["args"][1] == TODAY
    assert captured["args"][2] == sorted(_WHOLESALE_CHAINS)
    assert JAMNICA_EAN not in captured["sql"]
    assert "$1" in captured["sql"] and "$2" in captured["sql"]
    assert "$3" in captured["sql"]
    assert "percentile_cont(0.5) WITHIN GROUP" in captured["sql"]
    assert captured["sql"].count("percentile_cont(0.5) WITHIN GROUP") == 2
    assert "HAVING count(*) >= 3" in captured["sql"]


def test_evidence_query_empty_input_makes_no_query(monkeypatch):
    monkeypatch.setattr(
        v2mod, "_v2db", lambda: (_ for _ in ()).throw(AssertionError("query"))
    )
    assert asyncio.run(bl._other_chain_evidence_for_eans([], TODAY)) == {}


def test_evidence_query_generic_failure_returns_empty_and_warns_once(
    monkeypatch, caplog
):
    class FakeDb:
        async def fetch(self, *args, **kwargs):
            raise RuntimeError("boom")

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeDb())
    with caplog.at_level("WARNING", logger=bl.__name__):
        assert (
            asyncio.run(bl._other_chain_evidence_for_eans([JAMNICA_EAN], TODAY)) == {}
        )
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1


@pytest.mark.parametrize(
    "exc", [TimeoutError("probe timeout"), asyncpg.QueryCanceledError()]
)
def test_evidence_query_timeout_returns_empty_and_warns_once(monkeypatch, caplog, exc):
    class FakeDb:
        async def fetch(self, *args, **kwargs):
            raise exc

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeDb())
    with caplog.at_level("WARNING", logger=bl.__name__):
        assert (
            asyncio.run(bl._other_chain_evidence_for_eans([JAMNICA_EAN], TODAY)) == {}
        )
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1


def test_evidence_query_cancellation_passes_through(monkeypatch):
    class FakeDb:
        async def fetch(self, *args, **kwargs):
            raise asyncio.CancelledError()

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeDb())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bl._other_chain_evidence_for_eans([JAMNICA_EAN], TODAY))


def test_evidence_query_uses_own_800ms_statement_timeout(monkeypatch):
    captured = {}

    class FakeDb:
        async def fetch(self, sql, *args, **kwargs):
            captured["set_config"] = kwargs.get("set_config")
            return []

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeDb())
    assert asyncio.run(bl._other_chain_evidence_for_eans([JAMNICA_EAN], TODAY)) == {}
    assert bl._OTHER_CHAIN_EVIDENCE_STATEMENT_TIMEOUT_MS == "800"
    assert captured["set_config"] == [("statement_timeout", "800")]


# ---------------------------------------------------------------------------
# decide(): the two reported multipacks, and the boundaries around them
# ---------------------------------------------------------------------------


def test_jamnica_multipack_rescued_with_other_chain_evidence():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (22, Decimal("3.50"))},
    )
    quote, reason = eligible.decide(_row(101, 7, Decimal("3.64")))
    assert reason is None
    assert quote["eff_price"] == Decimal("3.64")


def test_arf_multipack_rescued_with_other_chain_evidence():
    eligible = _metro_eligibility(
        "2X55G ARF WC 5 DROPS LEMON",
        ARF_EAN,
        {ARF_EAN: (19, Decimal("4.00"))},
    )
    quote, reason = eligible.decide(_row(101, 7, Decimal("4.06")))
    assert reason is None
    assert quote["eff_price"] == Decimal("4.06")


def test_roto_count_name_rescued_too():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (5, Decimal("3.50"))},
        store_chain="roto",
    )
    assert eligible.quote(_row(101, 7, Decimal("3.64"))) is not None


@pytest.mark.parametrize(
    "price,median,expected",
    [
        ("3.64", "3.50", True),  # reported case
        ("1.75", "3.50", True),  # exactly half
        ("7.00", "3.50", True),  # exactly twice
        ("1.74", "3.50", False),  # below half
        ("36.40", "3.50", False),  # case sold under a single-piece barcode
        ("8.00", "3.50", False),  # above twice
    ],
)
def test_rescue_price_band_is_half_to_twice(price, median, expected):
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (5, Decimal(median))},
    )
    assert (eligible.quote(_row(101, 7, Decimal(price))) is not None) is expected


def test_rescue_needs_three_other_chains():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (2, Decimal("3.50"))},
    )
    assert eligible.label(_row(101, 7, Decimal("3.64"))) == "wholesale"


def test_rescue_without_evidence_stays_out():
    # The word-line / search eligibility shape: no cross-chain evidence.
    eligible = _metro_eligibility("1,5L JAMNICA VODA GAZ.PET 4/1", JAMNICA_EAN, {})
    assert eligible.label(_row(101, 7, Decimal("3.64"))) == "wholesale"


def test_gastro_name_stays_out_despite_evidence():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1 GASTRO",
        JAMNICA_EAN,
        {JAMNICA_EAN: (22, Decimal("3.50"))},
    )
    assert eligible.label(_row(101, 7, Decimal("3.64"))) == "wholesale"


def test_horeca_name_stays_out_despite_evidence():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1 HORECA",
        JAMNICA_EAN,
        {JAMNICA_EAN: (22, Decimal("3.50"))},
    )
    assert eligible.label(_row(101, 7, Decimal("3.64"))) == "wholesale"


def test_loyalty_name_stays_out_despite_evidence():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1 uz karticu",
        JAMNICA_EAN,
        {JAMNICA_EAN: (22, Decimal("3.50"))},
    )
    assert eligible.label(_row(101, 7, Decimal("3.64"))) == "wholesale"


def test_stale_multipack_stays_out_despite_evidence():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (22, Decimal("3.50"))},
    )
    row = _row(101, 7, Decimal("3.64"), price_date=TODAY - dt.timedelta(days=8))
    assert eligible.label(row) == "stale"


def test_reviewed_wholesale_stays_out_despite_evidence():
    pack = OfferPack(101, "volume", "1.5", 4, "6", True, "rule", False, None, "test")
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (22, Decimal("3.50"))},
        packs={101: pack},
    )
    assert eligible.label(_row(101, 7, Decimal("3.64"))) == "wholesale"


def test_row_wholesale_flag_stays_out_despite_evidence():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (22, Decimal("3.50"))},
    )
    assert eligible.label(_row(101, 7, Decimal("3.64"), wholesale_case=True)) == (
        "wholesale"
    )


def test_non_wholesale_chain_count_name_unchanged():
    # A retail chain never got the wholesale treatment in the first place.
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {},
        store_chain="konzum",
    )
    assert eligible.quote(_row(101, 7, Decimal("3.64"))) is not None


def test_rescued_pack_reports_not_wholesale_case():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (22, Decimal("3.50"))},
    )
    cp = eligible.listings[101]
    _family, size, wholesale_case = eligible.pack(
        cp, _row(101, 7, Decimal("3.64")), "metro"
    )
    assert size == Decimal(6)
    assert wholesale_case is False


def _conditional_row(regular, unit_price):
    # Card price 5.00, median 5.00; the payable price is ``regular``.
    return _row(
        101,
        7,
        Decimal("5.00"),
        regular_price=Decimal(regular),
        special_price=Decimal("5.00"),
        special_sale_type="kartica",
        unit_price=Decimal(unit_price),
    )


def test_rescue_conditional_final_price_out_of_band_stays_out():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (5, Decimal("5.00"))},
    )
    quote, reason = eligible.decide(_conditional_row("20.00", "3.33"))
    assert quote is None
    assert reason == "wholesale"
    assert eligible.label(_conditional_row("20.00", "3.33")) == "wholesale"


def test_rescue_conditional_final_price_in_band_stays_in_at_regular():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (5, Decimal("5.00"))},
    )
    quote, reason = eligible.decide(_conditional_row("5.50", "0.92"))
    assert reason is None
    assert quote is not None
    assert quote["eff_price"] == Decimal("5.50")
    assert quote.get("_unit_price_unproven") is False


def test_rescue_pack_uses_final_price_not_promotional_price():
    eligible = _metro_eligibility(
        "1,5L JAMNICA VODA GAZ.PET 4/1",
        JAMNICA_EAN,
        {JAMNICA_EAN: (5, Decimal("5.00"))},
    )
    cp = eligible.listings[101]
    _family, size, wholesale = eligible.pack(
        cp, _conditional_row("20.00", "3.33"), "metro"
    )
    assert size == Decimal(6)
    assert wholesale is True
    _family, size, wholesale = eligible.pack(
        cp, _conditional_row("5.50", "0.92"), "metro"
    )
    assert size == Decimal(6)
    assert wholesale is False


# ---------------------------------------------------------------------------
# _ean_line_prices integration (fake DB, no server)
# ---------------------------------------------------------------------------


class _FakeDb:
    def __init__(self, product, chain_products):
        self.product = product
        self.chain_products = chain_products

    async def fetch(self, sql, *args, **kwargs):
        if "FROM public.products" in sql and "ean = ANY" in sql:
            return [self.product] if self.product["ean"] in args[0] else []
        if "FROM public.chain_products" in sql:
            pids = set(args[0])
            return [cp for cp in self.chain_products if cp["product_id"] in pids]
        return []


def _ean_fakes(monkeypatch, product, chain_products, prices):
    async def fake_latest(cp_ids, date, store_ids, include_unavailable=False):
        rows = []
        for cp_id in cp_ids:
            for sid, price in prices.get(cp_id, {}).items():
                if store_ids is None or sid in store_ids:
                    rows.append(_row(cp_id, sid, price))
        return rows

    monkeypatch.setattr(v2mod, "_v2db", lambda: _FakeDb(product, chain_products))
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)
    monkeypatch.setattr(v2mod, "_reviewed_packs", AsyncMock(return_value={}))


_METRO_CP = {
    "id": 101,
    "chain_id": 1,
    "product_id": 10,
    "code": "m1",
    "name": "1,5L JAMNICA VODA GAZ.PET 4/1",
    "brand": None,
    "category": None,
    "unit": None,
    "quantity": None,
}


def test_ean_line_prices_rescues_metro_multipack(monkeypatch):
    _ean_fakes(
        monkeypatch,
        {
            "id": 10,
            "ean": JAMNICA_EAN,
            "brand": None,
            "name": None,
            "quantity": None,
            "unit": None,
        },
        [_METRO_CP],
        {101: {7: Decimal("3.64")}},
    )
    out, found, _elig = asyncio.run(
        bl._ean_line_prices(
            EanLine(index=0, ean=JAMNICA_EAN, qty=1),
            [7],
            TODAY,
            {7: "metro"},
            other_chain_evidence={JAMNICA_EAN: (22, Decimal("3.50"))},
        )
    )
    assert found is True
    assert out[7]["chosen"]["price"] == 3.64
    assert out[7]["chosen"]["wholesale_case"] is False
    assert out[7]["price"] == 3.64
    assert "ineligible" not in out[7]


def test_ean_line_prices_without_evidence_stays_missing(monkeypatch):
    _ean_fakes(
        monkeypatch,
        {
            "id": 10,
            "ean": JAMNICA_EAN,
            "brand": None,
            "name": None,
            "quantity": None,
            "unit": None,
        },
        [_METRO_CP],
        {101: {7: Decimal("3.64")}},
    )
    out, found, _elig = asyncio.run(
        bl._ean_line_prices(
            EanLine(index=0, ean=JAMNICA_EAN, qty=1), [7], TODAY, {7: "metro"}
        )
    )
    assert found is True
    assert out[7]["chosen"] is None
    assert out[7]["price"] is None
    assert out[7]["ineligible"][0]["eligibility"] == "wholesale"


_CASE_CP = {
    **_METRO_CP,
    "id": 102,
    "code": "m2",
    "name": "1,5L JAMNICA VODA GAZ.PET 12/1",
}


def test_ean_line_prices_case_listing_does_not_beat_multipack(monkeypatch):
    _ean_fakes(
        monkeypatch,
        {
            "id": 10,
            "ean": JAMNICA_EAN,
            "brand": None,
            "name": None,
            "quantity": None,
            "unit": None,
        },
        [_METRO_CP, _CASE_CP],
        {101: {7: Decimal("3.64")}, 102: {7: Decimal("36.40")}},  # case last
    )
    out, found, _elig = asyncio.run(
        bl._ean_line_prices(
            EanLine(index=0, ean=JAMNICA_EAN, qty=1),
            [7],
            TODAY,
            {7: "metro"},
            other_chain_evidence={JAMNICA_EAN: (22, Decimal("3.50"))},
        )
    )
    assert found is True
    assert out[7]["chosen"]["chain_product_id"] == 101
    assert out[7]["chosen"]["price"] == 3.64
    assert out[7]["chosen"]["pack"] == "6 l"
    assert out[7]["chosen"]["unit_price"] == "0,61 \u20ac/l"
    assert out[7]["chosen"]["wholesale_case"] is False
    assert out[7]["price"] == 3.64
    sibling = out[7]["ineligible"][0]
    assert sibling["chain_product_id"] == 102
    assert sibling["eligibility"] == "wholesale"
    assert sibling["wholesale_case"] is True
    assert sibling["min_price"] == 36.40


def _ean_fakes_rows(monkeypatch, product, chain_products, rows_by_cp):
    async def fake_latest(cp_ids, date, store_ids, include_unavailable=False):
        return [
            dict(row)
            for cp_id in cp_ids
            for row in rows_by_cp.get(cp_id, [])
            if store_ids is None or row["store_id"] in store_ids
        ]

    monkeypatch.setattr(v2mod, "_v2db", lambda: _FakeDb(product, chain_products))
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)
    monkeypatch.setattr(v2mod, "_reviewed_packs", AsyncMock(return_value={}))


def _jamnica_product():
    return {
        "id": 10,
        "ean": JAMNICA_EAN,
        "brand": None,
        "name": None,
        "quantity": None,
        "unit": None,
    }


def test_ean_line_prices_conditional_case_final_price_stays_out(monkeypatch):
    _ean_fakes_rows(
        monkeypatch,
        _jamnica_product(),
        [_CASE_CP],
        {102: [_conditional_row("20.00", "3.33") | {"chain_product_id": 102}]},
    )
    out, found, _elig = asyncio.run(
        bl._ean_line_prices(
            EanLine(index=0, ean=JAMNICA_EAN, qty=1),
            [7],
            TODAY,
            {7: "metro"},
            other_chain_evidence={JAMNICA_EAN: (5, Decimal("5.00"))},
        )
    )
    assert found is True
    assert out[7]["chosen"] is None
    assert out[7]["price"] is None
    assert out[7]["ineligible"][0]["eligibility"] == "wholesale"


def test_ean_line_prices_conditional_in_band_charged_at_regular(monkeypatch):
    _ean_fakes_rows(
        monkeypatch,
        _jamnica_product(),
        [_METRO_CP],
        {101: [_conditional_row("5.50", "0.92")]},
    )
    out, found, _elig = asyncio.run(
        bl._ean_line_prices(
            EanLine(index=0, ean=JAMNICA_EAN, qty=1),
            [7],
            TODAY,
            {7: "metro"},
            other_chain_evidence={JAMNICA_EAN: (5, Decimal("5.00"))},
        )
    )
    assert found is True
    assert out[7]["chosen"]["price"] == 5.50
    assert out[7]["chosen"]["unit_price"] == "0,92 \u20ac/l"
    assert out[7]["chosen"]["pack"] == "6 l"
    assert out[7]["chosen"]["wholesale_case"] is False
    assert out[7]["price"] == 5.50


def test_ean_line_prices_conditional_unproven_stays_out(monkeypatch):
    row = _conditional_row("5.50", "0.92") | {"unit_price": None}
    _ean_fakes_rows(monkeypatch, _jamnica_product(), [_METRO_CP], {101: [row]})
    out, found, _elig = asyncio.run(
        bl._ean_line_prices(
            EanLine(index=0, ean=JAMNICA_EAN, qty=1),
            [7],
            TODAY,
            {7: "metro"},
            other_chain_evidence={JAMNICA_EAN: (5, Decimal("5.00"))},
        )
    )
    assert found is True
    assert out[7]["chosen"] is None
    assert out[7]["ineligible"][0]["eligibility"] == "conditional"
    assert out[7]["ineligible"][0]["wholesale_case"] is False


# ---------------------------------------------------------------------------
# Whole request: one extra query, not one per line
# ---------------------------------------------------------------------------


def test_basket_lines_response_one_median_query_for_two_ean_lines(monkeypatch):
    product = {
        "id": 10,
        "ean": JAMNICA_EAN,
        "brand": None,
        "name": None,
        "quantity": None,
        "unit": None,
    }
    other_rows = [{"ean": JAMNICA_EAN, "chain_count": 3, "median": Decimal("3.50")}]
    median_calls = []

    class FakeDb:
        async def fetch(self, sql, *args, **kwargs):
            if "cjena.current_store_prices" in sql and "public.products" in sql:
                median_calls.append(args)
                return other_rows
            if "chain_latest_price" in sql:
                return []
            if "FROM public.products" in sql and "ean = ANY" in sql:
                return [product] if product["ean"] in args[0] else []
            if "FROM public.chain_products" in sql:
                return [_METRO_CP]
            return []

        async def fetchrow(self, sql, *args, **kwargs):
            return None

    async def fake_latest(cp_ids, date, store_ids, include_unavailable=False):
        # basket_lines_response uses the real today as its as-of date.
        return [_row(101, 7, Decimal("3.64"), price_date=dt.date.today())]

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeDb())
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)
    monkeypatch.setattr(v2mod, "_reviewed_packs", AsyncMock(return_value={}))
    monkeypatch.setattr(
        v2mod,
        "_resolve_town",
        AsyncMock(return_value={"id": 1, "slug": "zagreb", "name": "Zagreb"}),
    )
    monkeypatch.setattr(
        bl,
        "_resolve_stores",
        AsyncMock(
            return_value=[
                {
                    "store_id": 7,
                    "chain_id": 1,
                    "chain_code": "metro",
                    "store_code": "m1",
                    "address": "Ilica 1",
                    "lat": 45.8,
                    "lon": 15.9,
                    "city": "Zagreb",
                }
            ]
        ),
    )

    payload = asyncio.run(
        bl.basket_lines_response(
            "zagreb",
            [{"ean": JAMNICA_EAN, "qty": 1}, {"ean": JAMNICA_EAN, "qty": 2}],
        )
    )
    # Two distinct EAN lines collapse to ONE median query (bound params).
    assert len(median_calls) == 1
    assert median_calls[0][0] == [JAMNICA_EAN]
    (store,) = payload["stores"]
    assert [line["missing"] for line in store["lines"]] == [False, False]
    assert store["lines"][0]["chosen"]["price"] == 3.64
    assert store["lines"][1]["price"] == 7.28


def test_basket_lines_response_no_evidence_query_without_wholesale_store(
    monkeypatch,
):
    product = {
        "id": 10,
        "ean": JAMNICA_EAN,
        "brand": None,
        "name": None,
        "quantity": None,
        "unit": None,
    }
    median_calls = []

    class FakeDb:
        async def fetch(self, sql, *args, **kwargs):
            if "cjena.current_store_prices" in sql and "public.products" in sql:
                median_calls.append(args)
                return [
                    {"ean": JAMNICA_EAN, "chain_count": 3, "median": Decimal("3.50")}
                ]
            if "chain_latest_price" in sql:
                return []
            if "FROM public.products" in sql and "ean = ANY" in sql:
                return [product] if product["ean"] in args[0] else []
            if "FROM public.chain_products" in sql:
                return [_METRO_CP]
            return []

        async def fetchrow(self, sql, *args, **kwargs):
            return None

    async def fake_latest(cp_ids, date, store_ids, include_unavailable=False):
        return [_row(101, 7, Decimal("3.64"), price_date=dt.date.today())]

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeDb())
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)
    monkeypatch.setattr(v2mod, "_reviewed_packs", AsyncMock(return_value={}))
    monkeypatch.setattr(
        v2mod,
        "_resolve_town",
        AsyncMock(return_value={"id": 1, "slug": "zagreb", "name": "Zagreb"}),
    )
    monkeypatch.setattr(
        bl,
        "_resolve_stores",
        AsyncMock(
            return_value=[
                {
                    "store_id": 7,
                    "chain_id": 1,
                    "chain_code": "konzum",
                    "store_code": "k1",
                    "address": "Ilica 1",
                    "lat": 45.8,
                    "lon": 15.9,
                    "city": "Zagreb",
                }
            ]
        ),
    )
    payload = asyncio.run(
        bl.basket_lines_response("zagreb", [{"ean": JAMNICA_EAN, "qty": 1}])
    )
    # No wholesale-chain store is asked for, so the rescue cannot fire
    # and the extra query must not run at all.
    assert median_calls == []
    (store,) = payload["stores"]
    assert store["lines"][0]["missing"] is False


def test_basket_lines_response_no_evidence_query_for_word_lines(monkeypatch):
    evidence = AsyncMock(return_value={})
    monkeypatch.setattr(bl, "_other_chain_evidence_for_eans", evidence)
    monkeypatch.setattr(bl, "_chain_data_dates", AsyncMock(return_value={}))
    monkeypatch.setattr(bl, "_line_listing_data", AsyncMock(return_value=None))
    monkeypatch.setattr(v2mod, "_reviewed_packs", AsyncMock(return_value={}))
    monkeypatch.setattr(
        v2mod,
        "_resolve_town",
        AsyncMock(return_value={"id": 1, "slug": "zagreb", "name": "Zagreb"}),
    )
    monkeypatch.setattr(
        bl,
        "_resolve_stores",
        AsyncMock(
            return_value=[
                {
                    "store_id": 7,
                    "chain_id": 1,
                    "chain_code": "metro",
                    "store_code": "m1",
                    "address": "Ilica 1",
                    "lat": 45.8,
                    "lon": 15.9,
                    "city": "Zagreb",
                }
            ]
        ),
    )
    asyncio.run(bl.basket_lines_response("zagreb", [{"query": "mlijeko"}]))
    # Word lines have no barcode, so even a wholesale store in scope
    # must not trigger the cross-chain query.
    evidence.assert_not_awaited()


def _metro_basket_setup(monkeypatch, *, median_handler, cp=None, row=None):
    """Whole-request fakes for one Metro EAN line.

    ``median_handler`` is awaited when the cross-chain query runs;
    ``median_calls`` records every such call. ``row`` is the single
    in-scope price row returned by the price read.
    """
    product = {
        "id": 10,
        "ean": JAMNICA_EAN,
        "brand": None,
        "name": None,
        "quantity": None,
        "unit": None,
    }
    cp = _METRO_CP if cp is None else cp
    median_calls = []

    class FakeDb:
        async def fetch(self, sql, *args, **kwargs):
            if "cjena.current_store_prices" in sql and "public.products" in sql:
                median_calls.append(args)
                return await median_handler()
            if "chain_latest_price" in sql:
                return []
            if "FROM public.products" in sql and "ean = ANY" in sql:
                return [product] if product["ean"] in args[0] else []
            if "FROM public.chain_products" in sql:
                return [cp]
            return []

        async def fetchrow(self, sql, *args, **kwargs):
            return None

    async def fake_latest(cp_ids, date, store_ids, include_unavailable=False):
        if row is not None:
            return [row]
        return [_row(101, 7, Decimal("3.64"), price_date=dt.date.today())]

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeDb())
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)
    monkeypatch.setattr(v2mod, "_reviewed_packs", AsyncMock(return_value={}))
    monkeypatch.setattr(
        v2mod,
        "_resolve_town",
        AsyncMock(return_value={"id": 1, "slug": "town-a", "name": "Town A"}),
    )
    monkeypatch.setattr(
        bl,
        "_resolve_stores",
        AsyncMock(
            return_value=[
                {
                    "store_id": 7,
                    "chain_id": 1,
                    "chain_code": "metro",
                    "store_code": "m1",
                    "address": "Address 1",
                    "lat": 45.8,
                    "lon": 15.9,
                    "city": "Town A",
                }
            ]
        ),
    )
    return median_calls


async def _median_row():
    return [{"ean": JAMNICA_EAN, "chain_count": 3, "median": Decimal("3.50")}]


@pytest.mark.parametrize(
    "exc", [TimeoutError("probe timeout"), asyncpg.QueryCanceledError()]
)
def test_basket_lines_response_probe_timeout_answers_without_rescue(monkeypatch, exc):
    async def median_handler():
        raise exc

    _metro_basket_setup(monkeypatch, median_handler=median_handler)
    payload = asyncio.run(
        bl.basket_lines_response("town-a", [{"ean": JAMNICA_EAN, "qty": 1}])
    )
    (store,) = payload["stores"]
    assert store["lines"][0]["missing"] is True
    assert store["lines"][0]["chosen"] is None


def test_basket_lines_response_overall_budget_still_returns_503(monkeypatch):
    async def median_handler():
        await asyncio.sleep(2.0)
        return []

    _metro_basket_setup(monkeypatch, median_handler=median_handler)
    monkeypatch.setattr(bl, "_BASKET_LINES_BUDGET_S", 0.2)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            bl.basket_lines_response("town-a", [{"ean": JAMNICA_EAN, "qty": 1}])
        )
    assert caught.value.status_code == 503


def test_basket_lines_response_no_evidence_query_for_plain_name(monkeypatch):
    cp = {**_METRO_CP, "name": "JAMNICA VODA GAZ.PET 1,5L"}
    median_calls = _metro_basket_setup(monkeypatch, median_handler=_median_row, cp=cp)
    payload = asyncio.run(
        bl.basket_lines_response("town-a", [{"ean": JAMNICA_EAN, "qty": 1}])
    )
    # A wholesale store alone is not a candidate: no count in the name,
    # so the cross-chain query must not run.
    assert median_calls == []
    (store,) = payload["stores"]
    assert store["lines"][0]["missing"] is False


def test_ean_line_prices_case_first_does_not_beat_multipack(monkeypatch):
    _ean_fakes_rows(
        monkeypatch,
        _jamnica_product(),
        [_CASE_CP, _METRO_CP],
        {
            102: [_row(102, 7, Decimal("36.40"))],
            101: [_row(101, 7, Decimal("3.64"))],
        },
    )
    out, found, _elig = asyncio.run(
        bl._ean_line_prices(
            EanLine(index=0, ean=JAMNICA_EAN, qty=1),
            [7],
            TODAY,
            {7: "metro"},
            other_chain_evidence={JAMNICA_EAN: (22, Decimal("3.50"))},
        )
    )
    assert found is True
    assert out[7]["chosen"]["chain_product_id"] == 101
    assert out[7]["chosen"]["price"] == 3.64
    assert out[7]["ineligible"][0]["chain_product_id"] == 102
    assert out[7]["ineligible"][0]["eligibility"] == "wholesale"


def test_ean_line_prices_conditional_unproven_rate_stays_out(monkeypatch):
    row = _conditional_row("5.50", "9.99")
    _ean_fakes_rows(monkeypatch, _jamnica_product(), [_METRO_CP], {101: [row]})
    out, found, _elig = asyncio.run(
        bl._ean_line_prices(
            EanLine(index=0, ean=JAMNICA_EAN, qty=1),
            [7],
            TODAY,
            {7: "metro"},
            other_chain_evidence={JAMNICA_EAN: (5, Decimal("5.00"))},
        )
    )
    assert found is True
    assert out[7]["chosen"] is None
    assert out[7]["ineligible"][0]["eligibility"] == "conditional"


def test_basket_lines_response_conditional_final_out_of_band_is_missing(
    monkeypatch,
):
    async def median_handler():
        return [{"ean": JAMNICA_EAN, "chain_count": 5, "median": Decimal("5.00")}]

    row = _conditional_row("20.00", "3.33") | {"price_date": dt.date.today()}
    _metro_basket_setup(monkeypatch, median_handler=median_handler, row=row)
    payload = asyncio.run(
        bl.basket_lines_response("town-a", [{"ean": JAMNICA_EAN, "qty": 1}])
    )
    (store,) = payload["stores"]
    assert store["lines"][0]["missing"] is True
    assert store["lines"][0]["chosen"] is None
    assert store["complete"] is False


# ---------------------------------------------------------------------------
# Real PostgreSQL: SQL aggregation == old Python aggregation
# ---------------------------------------------------------------------------
# Reference copy of the removed Python aggregation, kept here only to
# prove the SQL version computes the same thing. The raw rows are read
# with the old query (no aggregation) from the same small tables.


def _old_median_decimal(values):
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def _old_evidence_from_rows(rows):
    by_chain = {}
    for row in rows:
        ean = row.get("ean")
        chain = str(row.get("chain_code") or "").strip().lower()
        raw = row.get("eff_price")
        if not ean or not chain or chain in _WHOLESALE_CHAINS or raw is None:
            continue
        try:
            price = Decimal(str(raw))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if not price.is_finite() or price <= 0:
            continue
        by_chain.setdefault((str(ean), chain), []).append(price)
    per_chain = {}
    for (ean, _chain), prices in by_chain.items():
        per_chain.setdefault(ean, []).append(_old_median_decimal(prices))
    return {
        ean: (len(medians), _old_median_decimal(medians))
        for ean, medians in per_chain.items()
        if len(medians) >= 3
    }


# (ean, chain, price, days before TODAY, available)
_EVIDENCE_OBSERVATIONS = [
    # odd: 3 chains, per-chain counts 3/1/5
    ("3850000000001", "konzum", "2.00", 0, True),
    ("3850000000001", "konzum", "3.00", 0, True),
    ("3850000000001", "konzum", "4.00", 0, True),
    ("3850000000001", "lidl", "3.20", 0, True),
    ("3850000000001", "spar", "1.00", 0, True),
    ("3850000000001", "spar", "2.00", 0, True),
    ("3850000000001", "spar", "3.00", 0, True),
    ("3850000000001", "spar", "4.00", 0, True),
    ("3850000000001", "spar", "5.00", 0, True),
    # even: 4 chains, two chains with 2 prices (mean of middle two)
    ("3850000000002", "konzum", "3.00", 0, True),
    ("3850000000002", "konzum", "3.80", 0, True),
    ("3850000000002", "lidl", "3.40", 0, True),
    ("3850000000002", "kaufland", "3.50", 0, True),
    ("3850000000002", "kaufland", "3.70", 0, True),
    ("3850000000002", "spar", "3.90", 0, True),
    ("3850000000002", "metro", "3.64", 0, True),
    ("3850000000002", "roto", "9.99", 0, True),
    # one chain only
    ("3850000000003", "konzum", "3.00", 0, True),
    ("3850000000003", "konzum", "3.50", 0, True),
    ("3850000000003", "konzum", "4.00", 0, True),
    # two chains only
    ("3850000000004", "konzum", "3.50", 0, True),
    ("3850000000004", "lidl", "3.60", 0, True),
    # unavailable: spar only unavailable; kaufland mixed unavailable + fresh
    ("3850000000005", "konzum", "3.50", 0, True),
    ("3850000000005", "lidl", "3.60", 0, True),
    ("3850000000005", "spar", "3.40", 0, False),
    ("3850000000005", "kaufland", "99.00", 0, False),
    ("3850000000005", "kaufland", "3.90", 0, True),
    # unavailable-only third chain drops below 3
    ("3850000000006", "konzum", "3.50", 0, True),
    ("3850000000006", "lidl", "3.60", 0, True),
    ("3850000000006", "spar", "3.40", 0, False),
    # older than 7 days: spar only 8 days old drops below 3
    ("3850000000007", "konzum", "3.50", 0, True),
    ("3850000000007", "lidl", "3.60", 0, True),
    ("3850000000007", "spar", "3.40", 8, True),
    # old row inside a fresh chain is ignored, fresh median stands
    ("3850000000008", "konzum", "3.00", 0, True),
    ("3850000000008", "konzum", "100.00", 8, True),
    ("3850000000008", "lidl", "3.40", 0, True),
    ("3850000000008", "spar", "3.60", 0, True),
    ("3850000000008", "kaufland", "3.90", 0, True),
    # exactly 7 days old counts; 8 days does not
    ("3850000000009", "konzum", "3.50", 7, True),
    ("3850000000009", "lidl", "3.60", 0, True),
    ("3850000000009", "spar", "3.40", 7, True),
    ("3850000000009", "kaufland", "9.99", 8, True),
    # wholesale-only
    ("3850000000010", "metro", "3.64", 0, True),
    ("3850000000010", "roto", "3.70", 0, True),
]

_EVIDENCE_EXPECTED = {
    "3850000000001": (3, Decimal("3.00")),
    "3850000000002": (4, Decimal("3.50")),
    "3850000000005": (3, Decimal("3.60")),
    "3850000000008": (4, Decimal("3.50")),
    "3850000000009": (3, Decimal("3.50")),
}

_EVIDENCE_CHAINS = {
    "konzum": 1,
    "lidl": 2,
    "kaufland": 3,
    "spar": 4,
    "metro": 5,
    "roto": 6,
}

_OLD_RAW_SQL = """
    SELECT p.ean, c.code AS chain_code, csp.eff_price
    FROM public.products p
    JOIN public.chain_products cp ON cp.product_id = p.id
    JOIN public.chains c ON c.id = cp.chain_id
    JOIN cjena.current_store_prices csp ON csp.chain_product_id = cp.id
    WHERE p.ean = ANY($1::text[])
      AND c.code <> ALL($3::text[])
      AND csp.price_date BETWEEN $2::date - INTERVAL '7 days' AND $2::date
      AND csp.eff_price > 0
      AND csp.available IS DISTINCT FROM FALSE
    """


class _RealDbFetch:
    """asyncpg connection with the ReadOnlyDatabase.fetch set_config shape."""

    def __init__(self, conn):
        self.conn = conn
        self.calls = []

    async def fetch(self, sql, *args, set_config=()):
        self.calls.append((sql, args))
        if not set_config:
            return await self.conn.fetch(sql, *args)
        async with self.conn.transaction():
            for key, value in set_config:
                await self.conn.fetchval("SELECT set_config($1, $2, true)", key, value)
            return await self.conn.fetch(sql, *args)


def test_sql_evidence_matches_old_python_on_real_postgres(monkeypatch):
    prov = provision_scratch(with_schema=False)
    try:
        eans = list(dict.fromkeys(obs[0] for obs in _EVIDENCE_OBSERVATIONS))
        product_ids = {ean: i + 1 for i, ean in enumerate(eans)}
        cp_ids = {}
        cp_rows = []
        for ean, chain, _price, _days, _avail in _EVIDENCE_OBSERVATIONS:
            if (ean, chain) not in cp_ids:
                cp_ids[(ean, chain)] = len(cp_rows) + 1
                cp_rows.append(
                    (cp_ids[(ean, chain)], _EVIDENCE_CHAINS[chain], product_ids[ean])
                )
        price_rows = []
        for store_id, (ean, chain, price, days, avail) in enumerate(
            _EVIDENCE_OBSERVATIONS, start=1
        ):
            price_date = TODAY - dt.timedelta(days=days)
            price_rows.append(
                (
                    store_id,
                    cp_ids[(ean, chain)],
                    product_ids[ean],
                    _EVIDENCE_CHAINS[chain],
                    price_date.isoformat(),
                    price,
                    str(avail).upper(),
                )
            )
        _pg(
            "CREATE SCHEMA cjena;"
            "CREATE TABLE public.chains (id integer PRIMARY KEY, code text NOT NULL);"
            "CREATE TABLE public.products (id integer PRIMARY KEY, ean text NOT NULL);"
            "CREATE TABLE public.chain_products ("
            " id integer PRIMARY KEY, chain_id integer NOT NULL, product_id integer NOT NULL);"
            "CREATE TABLE cjena.current_store_prices ("
            " store_id integer NOT NULL, chain_product_id integer NOT NULL,"
            " product_id integer, chain_id integer NOT NULL, price_date date NOT NULL,"
            " eff_price numeric(10,2) NOT NULL, available boolean,"
            " PRIMARY KEY (store_id, chain_product_id));"
            + "".join(
                f"INSERT INTO public.chains VALUES ({cid}, '{code}');"
                for code, cid in sorted(_EVIDENCE_CHAINS.items(), key=lambda kv: kv[1])
            )
            + "".join(
                f"INSERT INTO public.products VALUES ({pid}, '{ean}');"
                for ean, pid in product_ids.items()
            )
            + "".join(
                f"INSERT INTO public.chain_products VALUES ({cid}, {chain_id}, {pid});"
                for cid, chain_id, pid in cp_rows
            )
            + "".join(
                "INSERT INTO cjena.current_store_prices VALUES "
                f"({sid}, {cp_id}, {pid}, {chain_id}, '{day}', {price}, {avail});"
                for sid, cp_id, pid, chain_id, day, price, avail in price_rows
            )
            + f"GRANT USAGE ON SCHEMA cjena TO {prov.role};"
            f"GRANT SELECT ON public.chains, public.products, public.chain_products, "
            f"cjena.current_store_prices TO {prov.role};",
            database=prov.database,
        )

        async def run():
            conn = await asyncpg.connect(prov.dsn)
            try:
                raw = await conn.fetch(
                    _OLD_RAW_SQL, eans, TODAY, sorted(_WHOLESALE_CHAINS)
                )
                expected = _old_evidence_from_rows([dict(r) for r in raw])
                assert expected == _EVIDENCE_EXPECTED
                adapter = _RealDbFetch(conn)
                monkeypatch.setattr(v2mod, "_v2db", lambda: adapter)
                actual = await bl._other_chain_evidence_for_eans(eans, TODAY)
                return actual, adapter
            finally:
                await conn.close()

        actual, adapter = asyncio.run(run())
        assert len(adapter.calls) == 1
        sql, args = adapter.calls[0]
        assert "percentile_cont(0.5) WITHIN GROUP" in sql
        assert "HAVING count(*) >= 3" in sql
        assert args[0] == eans and args[1] == TODAY
        assert actual == _EVIDENCE_EXPECTED
        for count, median in actual.values():
            assert isinstance(count, int)
            assert isinstance(median, Decimal)
    finally:
        deprovision(prov)


def test_probe_answer_of_an_unexpected_shape_only_switches_the_rescue_off(monkeypatch):
    import asyncio

    from service import basket_lines
    from service.routers import v2

    class Odd:
        async def fetch(self, *args, **kwargs):
            return [{"ean": "3858890874525"}]

    monkeypatch.setattr(v2, "_v2db", lambda: Odd())
    today = basket_lines.dt.date(2026, 12, 30)
    probe = basket_lines._other_chain_evidence_for_eans(["3858890874525"], today)
    assert asyncio.run(probe) == {}
