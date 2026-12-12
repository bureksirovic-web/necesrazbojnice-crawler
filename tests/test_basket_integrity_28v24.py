"""Offline 28-vs-24 basket integrity regression (issue #321, A1-INTEGRITY#5).

The cheaper-but-INCOMPLETE store must never be ranked on any of the three
basket endpoints. Fake-db only (no cjena_api_test, no prod): the v2 pool is
faked exactly like tests/test_basket_lines.py's FakeV2Db and
tests/test_api_basket.py::test_basket_boundary_offline_fake_db.

Fixture (tests/fixtures/basket_28v24.json, shared input rows + expected
rule strings): town "fake-town" with two stores — spar A (store_id 1)
prices ALL 28 items at 2.00 EUR; lidl B (store_id 2) prices only items
1..24 at 1.00 EUR, so B is cheaper per item but missing 4 items
(items 25..28, EANs 9000000000025..9000000000028).

Contract under test (parent DECISIONs on #321, 2026-12-12):
- GET /v2/basket/: ranking holds COMPLETE stores only, sorted by
  (total, chain, store_code) — with lidl B and spar A that tie order is
  B then A; A totals 56.00, B is complete=false / total=null /
  missing_count=4 / missing_eans=EANs 25..28.
- POST /v2/basket/lines: ranking is complete stores only, total asc with
  NUMERIC store_id tie-break; B carries missing=true / chosen=null /
  price=null on lines 24..27 with their EANs intact.
- POST /v2/basket/plan/: only stores stocking EVERY item compete for
  "single" (F7); A is the single store at 56.00.
- Each response carries its endpoint rule string; the fixture copies are
  pinned to the live endpoint literals via AST comparison.
- Tie case: when B prices all 28 at 2.00 too, GET orders by
  (total, chain, store_code) -> [B, A]; lines and plan tie-break by
  numeric store_id -> 1 before 2.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "basket_28v24.json"

PRICE_DATE = dt.date(2026, 12, 5)
ITEM_COUNT = 28


def _load_fixture() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text())


def _eans() -> list[str]:
    return [str(9000000000000 + i) for i in range(1, ITEM_COUNT + 1)]


def _make_client(monkeypatch, fx: dict[str, Any]) -> TestClient:
    """Wire a FakeV2Db + _latest_prices stub onto the v2 router.

    Same pattern as tests/test_basket_lines.py::_make_client: the fake
    dispatches on SQL text; _latest_prices is stubbed from the fixture's
    per-store price specs (eff price as Decimal, regular_price mirrored,
    special/unit null, fixed observation date).
    """
    import service.routers.v2 as v2mod

    town = fx["town"]
    chains = fx["chains"]
    stores = fx["stores"]
    chain_id_by_store = {s["store_id"]: s["chain_id"] for s in stores}

    products = [
        {"id": i, "ean": str(9000000000000 + i), "name": "Test Item"}
        for i in range(1, ITEM_COUNT + 1)
    ]
    chain_products = [
        {
            "id": 100 * c["id"] + i,
            "chain_id": c["id"],
            "product_id": i,
            "code": f"cp-{c['id']}-{i}",
            "name": "Test Item",
            "brand": None,
            "category": None,
            "unit": None,
            "quantity": None,
        }
        for c in chains
        for i in range(1, ITEM_COUNT + 1)
    ]

    # cp_id -> {store_id: price-row fields}
    prices_by_cp: dict[int, dict[int, dict[str, Any]]] = {}
    for sid, spec in fx["prices"].items():
        eff = Decimal(spec["eff"])
        for i in spec["eans"]:
            cp_id = 100 * chain_id_by_store[int(sid)] + int(i)
            prices_by_cp.setdefault(cp_id, {})[int(sid)] = {
                "eff_price": eff,
                "regular_price": eff,
                "special_price": None,
                "unit_price": None,
                "price_date": PRICE_DATE,
            }

    class FakeV2Db:
        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql:
                return dict(town) if args and args[0] == town["slug"] else None
            return None

        async def fetch(self, sql, *args):
            if "cjena.store_town" in sql:
                # Town mapping rows (GET /basket/, /basket/lines, /plan
                # all share this query; the nearby radius query uses the
                # quoted cjena."store_town" and falls to earth_box below).
                return [dict(r) for r in stores]
            if "earth_box" in sql:
                return []  # no nearby stores outside the town scope
            if "public.products" in sql and "ean = ANY" in sql:
                eans = set(args[0])
                return [dict(p) for p in products if p["ean"] in eans]
            if "public.chain_products" in sql:
                pids = set(args[0])
                return [
                    dict(cp) for cp in chain_products if cp["product_id"] in pids
                ]
            if "FROM public.chains" in sql:
                return [dict(c) for c in chains]
            return []

    async def fake_latest(cp_ids, date, store_ids, include_unavailable=False):
        rows = []
        for cp_id in cp_ids:
            for sid, fields in prices_by_cp.get(cp_id, {}).items():
                if store_ids is None or sid in store_ids:
                    rows.append(
                        {"chain_product_id": cp_id, "store_id": sid, **fields}
                    )
        return rows

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeV2Db())
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")  # same mount as service.main
    return TestClient(app)


def test_incomplete_store_cannot_rank_across_endpoints(monkeypatch):
    """The 28-item store outranks the cheaper 24-item store everywhere."""
    fx = _load_fixture()
    client = _make_client(monkeypatch, fx)
    eans = _eans()

    # --- GET /v2/basket/ -------------------------------------------------
    r = client.get("/v2/basket/", params={"town": "fake-town", "eans": ",".join(eans)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["items_requested"] == 28
    assert body["unknown_eans"] == []
    # A (spar, 28 x 2.00 = 56.00) is the only complete store -> only rank.
    assert [(s["store_code"], s["total"]) for s in body["ranking"]] == [("A", 56.0)]
    assert body["cheapest"] == body["ranking"][0]
    by_code = {s["store_code"]: s for s in body["stores"]}
    b = by_code["B"]
    assert b["complete"] is False
    assert b["total"] is None
    assert b["missing_count"] == 4
    assert b["missing_eans"] == eans[24:]
    assert body["rule"] == fx["rules"]["get"]

    # --- POST /v2/basket/lines --------------------------------------------
    lines = [{"ean": e, "qty": 1} for e in eans]
    r = client.post("/v2/basket/lines", json={"town": "fake-town", "lines": lines})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["unknown_eans"] == []
    # Complete stores only, total asc, numeric store_id tie-break: A alone.
    assert body["ranking"] == [{"store_id": 1, "total": 56.0}]
    by_id = {s["store_id"]: s for s in body["stores"]}
    b = by_id[2]
    assert b["complete"] is False
    assert b["total"] is None
    assert b["missing_count"] == 4
    assert b["missing"] == [24, 25, 26, 27]
    missing_lines = [lp for lp in b["lines"] if lp["missing"]]
    assert [lp["line"] for lp in missing_lines] == [24, 25, 26, 27]
    for lp in missing_lines:
        # The missing entries keep their EANs; chosen/price stay null.
        assert lp["ean"] == eans[lp["line"]]
        assert lp["chosen"] is None
        assert lp["price"] is None
    assert body["rule"] == fx["rules"]["lines"]

    # --- POST /v2/basket/plan/ ---------------------------------------------
    items = [{"ean": e, "qty": 1} for e in eans]
    r = client.post("/v2/basket/plan/", json={"town": "fake-town", "items": items})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["unknown_eans"] == []
    # F7: only complete stores compete for "single" — that is A (store 1).
    assert body["single"]["store_id"] == "1"
    assert body["single"]["total"] == 56.0
    assert body["rule"] == fx["rules"]["plan"]


def test_complete_store_tie(monkeypatch):
    """Both stores complete at 56.00: GET orders (total, chain, store_code),
    lines and plan order by numeric store_id."""
    fx = _load_fixture()
    # B prices ALL 28 at 2.00 too -> both complete, both 56.00.
    fx["prices"]["2"] = {"eff": "2.00", "eans": list(range(1, ITEM_COUNT + 1))}
    client = _make_client(monkeypatch, fx)
    eans = _eans()

    r = client.get("/v2/basket/", params={"town": "fake-town", "eans": ",".join(eans)})
    assert r.status_code == 200, r.text
    body = r.json()
    # Existing GET tie rule (parent DECISION on #321): (total, chain,
    # store_code) — lidl "B" before spar "A".
    assert [(s["store_code"], s["total"]) for s in body["ranking"]] == [
        ("B", 56.0),
        ("A", 56.0),
    ]
    assert body["cheapest"]["store_code"] == "B"

    r = client.post(
        "/v2/basket/lines", json={"town": "fake-town", "lines": [{"ean": e, "qty": 1} for e in eans]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # Lines tie-break: numeric store_id -> 1 before 2, both 56.00.
    assert body["ranking"] == [
        {"store_id": 1, "total": 56.0},
        {"store_id": 2, "total": 56.0},
    ]

    r = client.post(
        "/v2/basket/plan/", json={"town": "fake-town", "items": [{"ean": e, "qty": 1} for e in eans]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # Plan tie-break: store_id -> "1"; identical vectors dedupe -> no pair.
    assert body["single"]["store_id"] == "1"
    assert body["single"]["total"] == 56.0
    assert body["recommendation"] == "single"


def test_rule_strings_match_endpoint_literals():
    """The fixture's rule copies ARE the endpoint literals.

    Adjacent string literals fold into one ast.Constant, so collecting
    every string constant from the two service modules and comparing the
    fixture copies pins the test data to the live rule strings
    (service/routers/v2.py basket()/basket_plan(), service/basket_lines.py
    basket_lines_response()).
    """
    fx = _load_fixture()
    found: set[str] = set()
    for rel in ("service/routers/v2.py", "service/basket_lines.py"):
        tree = ast.parse((ROOT / rel).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                found.add(node.value)
    for name in ("get", "lines", "plan"):
        assert fx["rules"][name] in found, (
            f"fixture rule {name!r} does not match any endpoint literal"
        )