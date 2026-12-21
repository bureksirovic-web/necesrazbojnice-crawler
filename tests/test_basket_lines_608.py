"""POST /v2/basket/lines payable contract — cjena-crawler#608 (GOAL F3).

"Cheapest" means cheapest PAYABLE retail offer. Every line payload of the
basket-lines response (single-item mode included — the shape hr
``web/app/scan/resolve/route.ts`` consumes) carries two additive keys:

- ``payable`` (bool): the line is an ordinary payable retail offer —
  available (priced), NOT a wholesale-case pack, and no loyalty/conditional
  marker in the row's evidence;
- ``chain_data_date`` (ISO date string | null): the chain's newest accepted
  price date from ``cjena.chain_latest_price`` — ONE extra query per request
  keyed by the request's chain ids, null when the probe fails
  (/health/info probe-failure pattern, service/main.py).

Check both the API ranking and the scan consumer's payable selection.
An ineligible offer must never enter the ranking, even when it is the
only quote at its store.

Offline by construction: the same fake-DB pattern as
tests/test_basket_lines.py (``_v2db`` + ``_search_matched_product_ids`` +
``_latest_prices`` stubs), plus a ``cjena.chain_latest_price`` branch for
the #608 probe query.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import service.routers.v2 as v2mod
from service.config import settings
from service.ratelimit import SlidingWindowRateLimiter

TOWN = {"id": 1, "slug": "fakestown", "name": "Fakestown", "lat": 45.0, "lon": 18.0}
D_NEW = date.today()
D_OLD = D_NEW - timedelta(days=8)


# ---------------------------------------------------------------------------
# Fake DB + client (tests/test_basket_lines.py pattern, + chain_latest_price)
# ---------------------------------------------------------------------------


def _stores(*specs):
    return [
        {
            "store_id": sid,
            "chain_id": cid,
            "chain_code": code,
            "store_code": f"S{sid}",
            "address": f"Ulica {sid}",
            "city": "Fakestown",
            "lat": 45.0,
            "lon": 18.0,
        }
        for sid, cid, code in specs
    ]


def _make_client(
    monkeypatch,
    stores,
    products,
    chain_products,
    prices,
    matches,
    chain_dates,
    probe_fail=False,
):
    class FakeV2Db:
        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql:
                return TOWN if args[0] == TOWN["slug"] else None
            return None

        async def fetch(self, sql, *args, set_config=()):
            if "cjena.chain_latest_price" in sql:
                if probe_fail:
                    raise RuntimeError("summary probe down")
                wanted = set(args[0])
                return [
                    {"chain_id": cid, "latest_price": d}
                    for cid, d in chain_dates.items()
                    if cid in wanted
                ]
            if "cjena.store_town" in sql:
                return stores
            if "earth_box" in sql:
                radius, _lat, _lon = args
                return [s for s in stores if s.get("distance_m", 0) <= radius]
            if "public.products" in sql and "ean = ANY" in sql:
                ean = args[0][0]
                return [p for p in products if p["ean"] == ean]
            if "public.products" in sql:
                ids = set(args[0])
                return [p for p in products if p["id"] in ids]
            if "public.chain_products" in sql:
                pids = set(args[0])
                return [cp for cp in chain_products if cp["product_id"] in pids]
            return []

    async def fake_matched(q, limit, chain_ids, fuzzy, **kwargs):
        return matches.get((q, fuzzy), matches.get(q, []))[:limit]

    async def fake_latest(cp_ids, _date, store_ids, include_unavailable=False):
        rows = []
        for cp_id in cp_ids:
            for sid, price in prices.get(cp_id, {}).items():
                if store_ids is None or sid in store_ids:
                    fields = price if isinstance(price, dict) else {"eff_price": price}
                    rows.append({"chain_product_id": cp_id, "store_id": sid, **fields})
        return rows

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeV2Db())
    monkeypatch.setattr(v2mod, "_search_matched_product_ids", fake_matched)
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    return TestClient(app)


@pytest.fixture
def fresh_basket_limiter(monkeypatch):
    monkeypatch.setattr(
        v2mod, "_limiter", SlidingWindowRateLimiter(settings.v2_rate_limit_per_min)
    )


# ---------------------------------------------------------------------------
# Response shaping helpers (the scan-resolve consumption view)
# ---------------------------------------------------------------------------


def _line_rows(payload):
    """One row per store for line 0, with the real field names."""
    rows = []
    for store in payload["stores"]:
        lp = next(lp for lp in store["lines"] if lp["line"] == 0)
        rows.append(
            {
                "chain": store["chain"],
                "store_id": store["store_id"],
                "payable": lp.get("payable"),
                "price": lp.get("price"),
                "missing": lp.get("missing"),
                "price_date": (lp.get("chosen") or {}).get("price_date"),
                "chain_data_date": lp.get("chain_data_date"),
            }
        )
    return rows


def _cheapest_payable(rows):
    """The scan resolve selection contract: among rows that are payable and
    not stale against their chain's newest accepted price date, the lowest
    price wins. chain_data_date null (probe failure) -> staleness is
    consumer-decidable and never blocks a row."""
    eligible = [
        r
        for r in rows
        if r["payable"] is True
        and r["price"] is not None
        and (
            r["chain_data_date"] is None
            or r["price_date"] is None
            or r["price_date"] >= r["chain_data_date"]
        )
    ]
    return min(eligible, key=lambda r: (r["price"], r["chain"]), default=None)


def _mlijeko_cp(cp_id, product_id, name, quantity="2,4"):
    return {
        "id": cp_id,
        "product_id": product_id,
        "code": f"c{cp_id}",
        "name": name,
        "unit": "L",
        "quantity": quantity,
    }


# ---------------------------------------------------------------------------
# The five fixtures
# ---------------------------------------------------------------------------

CASES = [
    # (a) Metro-style wholesale case pack never wins.
    dict(
        id="wholesale_case_never_wins",
        stores=_stores((1, 1, "metro"), (2, 2, "konzum")),
        products=[
            {"id": 10, "ean": "111", "name": None},
            {"id": 11, "ean": "222", "name": None},
        ],
        chain_products=[
            _mlijeko_cp(100, 10, "MLIJEKO 6x1L GASTRO 2,4 L"),
            _mlijeko_cp(110, 11, "MLIJEKO 2,4 L"),
        ],
        prices={
            100: {1: {"eff_price": Decimal("4.50"), "price_date": D_NEW}},
            110: {2: {"eff_price": Decimal("6.90"), "price_date": D_NEW}},
        },
        matches={"mlijeko": [(11, 0.9), (10, 0.8)]},
        chain_dates={1: D_NEW, 2: D_NEW},
        expect_chain="konzum",
        expect_price=6.90,
        decoy_chain="metro",
        decoy_payable=False,
        # #696/#608 additive-only: the labelled wholesale offer stays visible
        # as a sibling of the eligible winner, it is never removed.
        decoy_eligibility="wholesale",
        decoy_min_price=4.50,
        decoy_price_date=D_NEW.isoformat(),
    ),
    # (b) Loyalty/conditional-marked row never wins.
    dict(
        id="loyalty_marker_never_wins",
        stores=_stores((1, 3, "lidl"), (2, 2, "konzum")),
        products=[
            {"id": 10, "ean": "111", "name": None},
            {"id": 11, "ean": "222", "name": None},
        ],
        chain_products=[
            _mlijeko_cp(100, 10, "MLIJEKO VJERNOST KARTICA 1 L", quantity="1"),
            _mlijeko_cp(110, 11, "MLIJEKO 2,4 L"),
        ],
        prices={
            100: {1: {"eff_price": Decimal("3.99"), "price_date": D_NEW}},
            110: {2: {"eff_price": Decimal("6.90"), "price_date": D_NEW}},
        },
        matches={"mlijeko": [(11, 0.9), (10, 0.8)]},
        chain_dates={3: D_NEW, 2: D_NEW},
        expect_chain="konzum",
        expect_price=6.90,
        decoy_chain="lidl",
        decoy_payable=False,
        decoy_eligibility="wholesale",
        decoy_min_price=3.99,
        decoy_price_date=D_NEW.isoformat(),
    ),
    # (c) Stale row (price_date older than chain_data_date) never wins.
    dict(
        id="stale_row_never_wins",
        stores=_stores((1, 3, "lidl"), (2, 2, "konzum")),
        products=[
            {"id": 10, "ean": "111", "name": None},
            {"id": 11, "ean": "222", "name": None},
        ],
        chain_products=[
            _mlijeko_cp(100, 10, "MLIJEKO 2,4 L"),
            _mlijeko_cp(110, 11, "MLIJEKO 2,4 L"),
        ],
        prices={
            100: {1: {"eff_price": Decimal("2.99"), "price_date": D_OLD}},
            110: {2: {"eff_price": Decimal("6.90"), "price_date": D_NEW}},
        },
        matches={"mlijeko": [(11, 0.9), (10, 0.8)]},
        chain_dates={3: D_NEW, 2: D_NEW},
        expect_chain="konzum",
        expect_price=6.90,
        decoy_chain="lidl",
        decoy_payable=False,
        decoy_eligibility="stale",
        decoy_min_price=2.99,
        decoy_price_date=D_OLD.isoformat(),
    ),
    # (d) Unavailable row never wins.
    dict(
        id="unavailable_row_never_wins",
        stores=_stores((1, 3, "lidl"), (2, 2, "konzum")),
        products=[
            {"id": 10, "ean": "111", "name": None},
            {"id": 11, "ean": "222", "name": None},
        ],
        chain_products=[
            _mlijeko_cp(100, 10, "MLIJEKO 2,4 L"),
            _mlijeko_cp(110, 11, "MLIJEKO 2,4 L"),
        ],
        prices={
            100: {1: {"eff_price": None, "price_date": D_NEW}},
            110: {2: {"eff_price": Decimal("6.90"), "price_date": D_NEW}},
        },
        matches={"mlijeko": [(11, 0.9), (10, 0.8)]},
        chain_dates={3: D_NEW, 2: D_NEW},
        expect_chain="konzum",
        expect_price=6.90,
        decoy_chain="lidl",
        decoy_payable=False,
        decoy_eligibility="stale",
        decoy_min_price=None,
        decoy_price_date=D_NEW.isoformat(),
    ),
    # (e) Plain payable row wins in all four scenarios' company.
    dict(
        id="plain_payable_wins",
        stores=_stores((1, 3, "lidl"), (2, 2, "konzum")),
        products=[
            {"id": 10, "ean": "111", "name": None},
            {"id": 11, "ean": "222", "name": None},
        ],
        chain_products=[
            _mlijeko_cp(100, 10, "MLIJEKO 2,4 L"),
            _mlijeko_cp(110, 11, "MLIJEKO 2,4 L"),
        ],
        prices={
            100: {1: {"eff_price": Decimal("5.49"), "price_date": D_NEW}},
            110: {2: {"eff_price": Decimal("6.90"), "price_date": D_NEW}},
        },
        matches={"mlijeko": [(11, 0.9), (10, 0.8)]},
        chain_dates={3: D_NEW, 2: D_NEW},
        expect_chain="lidl",
        expect_price=5.49,
    ),
]


@pytest.mark.usefixtures("fresh_basket_limiter")
@pytest.mark.parametrize("case", CASES, ids=[str(c["id"]) for c in CASES])
def test_payable_wins_each_case(monkeypatch, case):
    client = _make_client(
        monkeypatch,
        case["stores"],
        case["products"],
        case["chain_products"],
        case["prices"],
        case["matches"],
        case["chain_dates"],
    )
    resp = client.post(
        "/v2/basket/lines",
        json={"town": TOWN["slug"], "lines": [{"query": "mlijeko"}]},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    rows = _line_rows(payload)
    assert len(rows) == len(case["stores"])

    # The two additive keys are on EVERY line payload, with real values.
    date_by_chain = {
        s["chain_code"]: case["chain_dates"][s["chain_id"]].isoformat()
        for s in case["stores"]
    }
    for r in rows:
        assert isinstance(r["payable"], bool), r
        assert r["chain_data_date"] == date_by_chain[r["chain"]], r

    winner = _cheapest_payable(rows)
    assert winner is not None, rows
    assert winner["chain"] == case["expect_chain"], rows
    assert winner["price"] == pytest.approx(case["expect_price"]), rows
    assert winner["payable"] is True

    if "decoy_chain" in case:
        decoy = next(r for r in rows if r["chain"] == case["decoy_chain"])
        # The decoy never wins the payable selection.
        assert decoy["chain"] != winner["chain"], rows
        assert decoy["payable"] is case["decoy_payable"], rows
        # #679: an ineligible offer also loses when unopposed in its store.
        assert payload["ranking"] == [
            {"store_id": winner["store_id"], "total": winner["price"]}
        ]
        assert decoy["missing"] is True
        assert decoy["price"] is None
        # #696/#608 additive-only: the losing observation is still LISTED as
        # an additive labelled sibling (raw price + date + reason), never
        # removed and never entering chosen/price/totals/ranking.
        decoy_store = next(
            s for s in payload["stores"] if s["chain"] == case["decoy_chain"]
        )
        decoy_line = next(lp for lp in decoy_store["lines"] if lp["line"] == 0)
        (sibling,) = decoy_line["ineligible"]
        assert sibling["eligibility"] == case["decoy_eligibility"]
        assert sibling["min_price"] == case["decoy_min_price"]
        assert sibling["price_date"] == case["decoy_price_date"]
        assert sibling["store_id"] == decoy_store["store_id"]
        assert sibling["chain_product_id"] == case["chain_products"][0]["id"]


@pytest.mark.usefixtures("fresh_basket_limiter")
def test_chain_data_date_null_on_probe_failure(monkeypatch):
    """Probe failure -> chain_data_date null on every line, payable kept,
    no crash (the /health/info probe-failure pattern)."""
    case = next(c for c in CASES if c["id"] == "plain_payable_wins")
    client = _make_client(
        monkeypatch,
        case["stores"],
        case["products"],
        case["chain_products"],
        case["prices"],
        case["matches"],
        case["chain_dates"],
        probe_fail=True,
    )
    resp = client.post(
        "/v2/basket/lines",
        json={"town": TOWN["slug"], "lines": [{"query": "mlijeko"}]},
    )
    assert resp.status_code == 200, resp.text
    rows = _line_rows(resp.json())
    for r in rows:
        assert r["chain_data_date"] is None, r
    # payable is independent of the probe.
    assert next(r for r in rows if r["chain"] == "lidl")["payable"] is True
    assert next(r for r in rows if r["chain"] == "konzum")["payable"] is True
    winner = _cheapest_payable(rows)
    assert winner["chain"] == "lidl"
    assert winner["price"] == pytest.approx(5.49)


def test_aggregate_chain_rows_expose_payable():
    """The /v2/search-side per-chain rows (the shape _aggregate_chains
    builds — wholesale_case already at service/routers/v2.py L1631) carry
    the same additive ``payable`` key."""
    cps = [
        {
            "id": 100,
            "chain_id": 1,
            "product_id": 10,
            "code": "c100",
            "name": "MLIJEKO 6x1L GASTRO 2,4 L",
            "brand": None,
            "category": None,
            "unit": "L",
            "quantity": "2,4",
        },
        {
            "id": 110,
            "chain_id": 2,
            "product_id": 11,
            "code": "c110",
            "name": "MLIJEKO VJERNOST KARTICA 1 L",
            "brand": None,
            "category": None,
            "unit": "L",
            "quantity": "1",
        },
        {
            "id": 120,
            "chain_id": 3,
            "product_id": 12,
            "code": "c120",
            "name": "MLIJEKO 2,4 L",
            "brand": None,
            "category": None,
            "unit": "L",
            "quantity": "2,4",
        },
    ]
    latest_rows = [
        {
            "chain_product_id": 100,
            "store_id": 1,
            "eff_price": Decimal("4.50"),
            "price_date": D_NEW,
            "unit_price": None,
            "regular_price": None,
            "special_price": None,
        },
        {
            "chain_product_id": 110,
            "store_id": 2,
            "eff_price": Decimal("3.99"),
            "price_date": D_NEW,
            "unit_price": None,
            "regular_price": None,
            "special_price": None,
        },
        {
            "chain_product_id": 120,
            "store_id": 3,
            "eff_price": Decimal("6.90"),
            "price_date": D_NEW,
            "unit_price": None,
            "regular_price": None,
            "special_price": None,
        },
    ]
    out = v2mod._aggregate_chains(
        cps, latest_rows, {1: "metro", 2: "lidl", 3: "konzum"}
    )
    metro = out["metro"][0]
    assert metro["wholesale_case"] is True
    assert metro["payable"] is False
    assert metro["min_price"] == pytest.approx(4.50)
    lidl = out["lidl"][0]
    assert lidl["payable"] is False
    assert lidl["min_price"] == pytest.approx(3.99)
    konzum = out["konzum"][0]
    assert konzum["payable"] is True
    assert konzum["min_price"] == pytest.approx(6.90)
