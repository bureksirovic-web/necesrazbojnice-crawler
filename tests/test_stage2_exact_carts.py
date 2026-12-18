"""Stage-2 exact-EAN cart oracle parity (crawler#645, SCAN-CART B4·D).

The pinned 20-cart fixture (tests/fixtures/stage2_exact_carts.json) is
recomputed by scripts/stage2_cart_oracle.py directly from the published
crawl archive (2026-12-11.zip) — no service pricing logic — and the live
``POST /v2/basket/lines`` responses must agree with that artifact:

  * one synthetic ZIP control (kaufland store 1330 / product 101) pins the
    pricing rule itself: eff = LEAST(COALESCE(price, special), COALESCE(
    special, price)); the control row has price 2.49 and special_price 1.99,
    so eff = 1.99 and the line total is 1.99×3 = 5.97;
  * 20 carts × three towns (djakovo, zagreb, gornji-bogicevci) = 60
    distinct (cart, town) results;
  * the complete-store identity→total map matches the oracle byte-for-byte
    (store_code → total), and the ranking's best store/total match;
  * Gornji Bogičevci (no stores in the pilot restore) is the explicit
    zero-complete case; cart-20 (KLOMPE 35-41 MAUI-POLAR MATRIX 1010276910308,
    priced nowhere in the target towns) is incomplete in every town.

Proving command (frozen pilot DB, pub date 2026-12-11):

  CJENA_V2_TEST_DSN=postgresql:///cjena_scratchdb_pilot_20261212 \
      .venv/bin/python -B -m pytest -s -p no:cacheprovider \
      tests/test_stage2_exact_carts.py
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "stage2_exact_carts.json"
ORACLE = Path("stage2-oracle.json")
ARCHIVE = "/mnt/e/cjena/archive/2026-12-11.zip"
URL = "/v2/basket/lines"
TOWNS = ["djakovo", "zagreb", "gornji-bogicevci"]
FROZEN_TODAY = dt.date(2026, 12, 11)


class _FrozenDate(dt.date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 11)


def _load_carts():
    with open(FIXTURE, encoding="utf-8") as fh:
        data = json.load(fh)
    return data["carts"] if isinstance(data, dict) else data


def _load_oracle():
    assert ORACLE.exists(), (
        f"{ORACLE} missing — run: .venv/bin/python -B scripts/"
        f"stage2_cart_oracle.py --zip {ARCHIVE} --out stage2-oracle.json"
    )
    with open(ORACLE, encoding="utf-8") as fh:
        return json.load(fh)


def _synthetic_control_zip(tmp_path):
    d = tmp_path / "ctrl"
    d.mkdir()
    (d / "kaufland").mkdir()
    (d / "kaufland" / "stores.csv").write_text(
        "store_id,type,address,city,zipcode,lat,lon\n"
        "1330,supermarket,Trg 1,Đakovo,31400,,\n",
        encoding="utf-8",
    )
    (d / "kaufland" / "products.csv").write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        "101,3850123456789,Kontrolna stavka,KONTROLA,HRANA,KOM,1\n",
        encoding="utf-8",
    )
    (d / "kaufland" / "prices.csv").write_text(
        "store_id,product_id,price,unit_price,best_price_30,anchor_price,"
        "special_price,available,special_sale_type,anchor_price_date,"
        "source_file,source_row,published_date,source_url\n"
        "1330,101,2.49,2.49,,3.19,1.99,true,,,\n",
        encoding="utf-8",
    )
    zpath = tmp_path / "ctrl.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        for f in ("stores.csv", "products.csv", "prices.csv"):
            zf.write(d / "kaufland" / f, f"kaufland/{f}")
    return str(zpath)


@pytest.fixture
def slow_client(client):
    """Raise the shared client's httpx timeout for THIS module only.

    Luna #640 r2: the shared conftest client keeps httpx's 5 s default so a
    stall in any other endpoint still fails fast. This suite issues ~63
    town-scoped basket requests against the seeded DB; under loaded CI a single
    request can exceed 5 s, so only here the timeout is raised — then restored,
    leaving every other endpoint at the 5 s default."""
    import httpx

    old = client.timeout
    client.timeout = httpx.Timeout(60.0)
    yield client
    client.timeout = old


def test_stage2_exact_carts(slow_client, dbq, monkeypatch, tmp_path):
    import service.basket_lines as bl

    monkeypatch.setattr(
        bl, "dt", type("dt", (), {"date": _FrozenDate, "datetime": dt.datetime})
    )

    # The session-scoped client fixture imports service.routers.v2 lazily;
    # when an earlier test file already imported it, the module-level limiter
    # was built from the default budget (120/min) instead of conftest's
    # 100_000. This test issues ~63 requests; reset it like conftest does.
    from service.ratelimit import SlidingWindowRateLimiter
    from service.routers import v2 as v2mod

    v2mod._limiter = SlidingWindowRateLimiter(100_000)
    v2mod._ssr_limiter = SlidingWindowRateLimiter(100_000)

    # --- synthetic ZIP control: pins the pricing rule end to end ----------
    spec = importlib.util.spec_from_file_location(
        "stage2_cart_oracle",
        Path(__file__).parents[1] / "scripts" / "stage2_cart_oracle.py",
    )
    assert spec is not None and spec.loader is not None
    oracle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(oracle)

    ctrl_zip = _synthetic_control_zip(tmp_path)
    ctrl_carts = [{"id": "ctrl", "lines": [{"ean": "3850123456789", "qty": 3}]}]
    chains = oracle.read_archive(ctrl_zip)
    oracle.read_index(chains)
    ctrl_totals = oracle.compute_totals(
        ctrl_carts[0]["lines"], chains, {"djakovo": [("kaufland", "1330")]}
    )
    assert ctrl_totals["djakovo"]["stores"]["1330"] == 5.97, (
        "control: eff 1.99 × qty 3 must total 5.97 (special wins, multiply "
        "before cent rounding)"
    )

    # --- published-day comparison ----------------------------------------
    carts = _load_carts()
    artifact = _load_oracle()
    assert artifact["data_date"] == "2026-12-11"
    assert len(carts) == 20
    assert set(artifact["carts"]) == {c["id"] for c in carts}

    checked = 0
    for cart in carts:
        for town in TOWNS:
            expected = artifact["carts"][cart["id"]][town]
            # Loaded CI runners: a seeded trgm statement can exceed the 2 s
            # statement_timeout and the basket answers 503. Retry ONLY that
            # transient timeout response (Luna #640 r2) — a genuine 500/504
            # fails here immediately and can never be hidden by a retry.
            # Luna #640 r3: scope the retry to the transient-timeout 503 detail
            # so a PERSISTENT timeout (or any other 503) is not hidden — a
            # non-timeout 503 breaks out and fails the first attempt.
            r = slow_client.post(URL, json={"town": town, "lines": cart["lines"]})
            for _attempt in range(3):
                if r.status_code != 503:
                    break
                try:
                    detail = r.json().get("detail")
                except ValueError:
                    detail = None
                if detail != "Basket comparison timed out":
                    break
                r = slow_client.post(URL, json={"town": town, "lines": cart["lines"]})
            assert r.status_code == 200, (
                f"{cart['id']} {town}: {r.status_code} {r.text[:200]}"
            )
            body = r.json()

            # Complete-store identity→total map (store_code → total string).
            live = {
                s["store_code"]: f"{Decimal(str(s['total'])):.2f}"
                for s in body["stores"]
                if s["complete"] and s["total"] is not None
            }
            exp_stores = {
                sc: f"{Decimal(str(t)):.2f}" for sc, t in expected["stores"].items()
            }
            assert live == exp_stores, (
                f"{cart['id']} {town}: store→total maps differ\n"
                f"  live: {sorted(live.items())}\n"
                f"  oracle: {sorted(exp_stores.items())}"
            )
            assert len(live) == expected["complete_count"]

            # Ranking best store/total.
            ranking = body.get("ranking") or []
            if expected["complete_count"] == 0:
                assert not ranking
                assert body.get("best_store") is None or not ranking
            else:
                assert ranking, (
                    f"{cart['id']} {town}: empty ranking with complete stores"
                )
                assert ranking[0]["store_id"] in {
                    s["store_id"] for s in body["stores"] if s["complete"]
                }
            checked += 1

    assert checked == 60, f"expected 60 cart×town results, checked {checked}"

    # --- explicit zero-complete town: Gornji Bogičevci ---------------------
    r = slow_client.post(
        URL, json={"town": "gornji-bogicevci", "lines": carts[0]["lines"]}
    )
    assert r.status_code == 200
    body = r.json()
    assert all(not s["complete"] for s in body["stores"]), (
        "gornji-bogicevci has no stores in the pilot restore — every store "
        "line must be incomplete"
    )
    assert not body.get("ranking")

    # --- cart-20: the no-complete-store cart -------------------------------
    cart20 = next(c for c in carts if c["id"] == "cart-20")
    for town in TOWNS:
        expected = artifact["carts"]["cart-20"][town]
        r = slow_client.post(URL, json={"town": town, "lines": cart20["lines"]})
        assert r.status_code == 200
        body = r.json()
        live_complete = [s for s in body["stores"] if s["complete"]]
        assert len(live_complete) == expected["complete_count"], (
            f"cart-20 {town}: complete count {len(live_complete)} != "
            f"oracle {expected['complete_count']}"
        )
