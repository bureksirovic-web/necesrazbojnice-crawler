#!/usr/bin/env python3
"""cr#579 acceptance oracle — basket lines on facts (BASKET_FACTS=1).

Fixture mode (default, no --base-url): builds the POST /v2/basket/lines
responses OFFLINE for the towns Đakovo, Zagreb and Drenje over an
owner-list and a sized-list fixture (same fake-v2-db pattern as
tests/test_basket_facts_579.py), extracts each store's winning
(product ean, name, store_id, price, pack_count) per line and diffs
against the committed expected files under evidence/basket-facts-579/expected/.
Exit 0 on PASS, 1 on any diff.

--base-url mode: POSTs the same fixtures to a live server and diffs the
same winner tuples. Staging runs deferred until cjena_stage_grocery is
provisioned (binding guide on cr#579).

The fixtures pin the cr#579 contract per town:
- eligibility: "tikvice" is only answered by a listing whose
  product_name_lemmas carry tikvica, never by the cheaper krastavac
  listing on the same leaf (epic ruling 3);
- unit rule: bare "mlijeko" amount 2 buys two 1-l packs at the leaf's
  default unit (l), so the line price is 2 packs of the pack offer
  (epic ruling 2); the sized-list pins explicit kg/l compatibility.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
EXPECTED_DIR = REPO_ROOT / "evidence" / "basket-facts-579" / "expected"

TOWNS = {
    "dakovo": {"id": 1, "slug": "dakovo", "name": "Đakovo", "lat": 45.31, "lon": 18.39},
    "zagreb": {"id": 2, "slug": "zagreb", "name": "Zagreb", "lat": 45.81, "lon": 15.98},
    "drenje": {"id": 3, "slug": "drenje", "name": "Drenje", "lat": 45.62, "lon": 18.63},
}

_TOWN_IDS: dict[str, int] = {"dakovo": 1, "zagreb": 2, "drenje": 3}


# Per-town fixture: two stores. Store 1 stocks the krastavac-lemma
# cucumber (cheaper); store 2 stocks the tikvica-lemma cucumber and the
# milk. The milk listing is a 1-l pack offered per litre.
def _fixture(town_key: str) -> dict:
    t = TOWNS[town_key]
    tid = _TOWN_IDS[town_key]
    # Distinct effective prices per town keep the fixtures town-specific.
    prices = {
        "dakovo": {
            "cucumber_plain": "1.50",
            "cucumber_tikvica": "2.00",
            "milk": "1.20",
        },
        "zagreb": {
            "cucumber_plain": "1.90",
            "cucumber_tikvica": "1.70",
            "milk": "1.10",
        },
        "drenje": {
            "cucumber_plain": "1.40",
            "cucumber_tikvica": "1.60",
            "milk": "1.30",
        },
    }[town_key]
    return {
        "town": t["slug"],
        "town_row": t,
        "stores": [
            {
                "store_id": tid * 10 + 1,
                "chain_code": "lidl",
                "store_code": "S1",
                "city": t["name"],
            },
            {
                "store_id": tid * 10 + 2,
                "chain_code": "spar",
                "store_code": "S2",
                "city": t["name"],
            },
        ],
        "products": [
            {"id": 10, "ean": "111", "name": None},  # krastavac lemmas
            {"id": 20, "ean": "222", "name": None},  # tikvica lemmas
            {"id": 30, "ean": "333", "name": None},  # milk
        ],
        "chain_products": [
            {
                "id": 100,
                "product_id": 10,
                "code": "c10",
                "name": "KRASTAVAC SVJEZI",
                "category": "POVRCE",
                "unit": "kg",
                "quantity": "1",
            },
            {
                "id": 200,
                "product_id": 20,
                "code": "c20",
                "name": "TIKVICA KRASTAVAC SVJEZA",
                "category": "POVRCE",
                "unit": "kg",
                "quantity": "1",
            },
            {
                "id": 300,
                "product_id": 30,
                "code": "c30",
                "name": "MLIJEKO CIEDE 1 L",
                "category": "MLIJEKO",
                "unit": "L",
                "quantity": "1",
            },
        ],
        "prices": {
            100: [
                {
                    "store_id": tid * 10 + 1,
                    "eff_price": Decimal(prices["cucumber_plain"]),
                }
            ],
            200: [
                {
                    "store_id": tid * 10 + 2,
                    "eff_price": Decimal(prices["cucumber_tikvica"]),
                }
            ],
            300: [{"store_id": tid * 10 + 2, "eff_price": Decimal(prices["milk"])}],
        },
        "matches": {
            "tikvice": [(10, 0.9), (20, 0.8)],
            "krastavci": [(10, 0.9), (20, 0.8)],
            "mlijeko": [(30, 0.9)],
        },
        "lemmas_by_cp": {100: ["krastavac"], 200: ["tikvica"], 300: ["mlijeko"]},
        "query_lemmas": {
            "tikvice": ["tikvica"],
            "krastavci": ["krastavac"],
            "mlijeko": ["mlijeko"],
        },
    }


def _client_for(fixture: dict):
    """Wire the offline fake DB onto the router and return a TestClient."""
    import service.basket_lines as bl
    import service.routers.v2 as v2mod
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from service.config import settings
    from service.product_facts import OfferPack, ProductFacts
    from service.ratelimit import SlidingWindowRateLimiter

    town_row = fixture["town_row"]
    stores = fixture["stores"]
    products = fixture["products"]
    chain_products = fixture["chain_products"]
    prices = fixture["prices"]
    matches = fixture["matches"]
    lemmas_by_cp = fixture["lemmas_by_cp"]
    query_lemmas = fixture["query_lemmas"]

    facts_by_pid = {
        10: ProductFacts(
            10,
            "povrce.krastavci",
            None,
            None,
            None,
            None,
            1.0,
            "rule",
            "published",
            "h",
        ),
        20: ProductFacts(
            20,
            "povrce.krastavci",
            None,
            None,
            None,
            None,
            1.0,
            "rule",
            "published",
            "h",
        ),
        30: ProductFacts(
            30, "mlijeko.svjeze", None, None, None, None, 1.0, "rule", "published", "h"
        ),
    }
    packs_by_cid = {
        cid: OfferPack(cid, None, 1, 1, Decimal("1"), False, "rule", False, None, "h")
        for cid in (100, 200, 300)
    }

    class FakeV2Db:
        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql:
                return town_row if args[0] == town_row["slug"] else None
            return None

        async def fetch(self, sql, *args):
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
        return matches.get(q, [])[:limit]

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

    setattr(v2mod, "_v2db", lambda: FakeV2Db())
    setattr(v2mod, "_search_matched_product_ids", fake_matched)
    setattr(v2mod, "_latest_prices", fake_latest)
    setattr(bl, "facts_for", fake_facts)
    setattr(bl, "pack_for", fake_packs)
    import service.lemma_lookup as lemma_lookup

    setattr(lemma_lookup, "ensure_loaded", fake_lemma_lookup)
    setattr(v2mod, "_limiter", SlidingWindowRateLimiter(settings.v2_rate_limit_per_min))

    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    return TestClient(app)


OWNER_LIST = {
    "town": None,
    "lines": [{"query": "tikvice", "amount": 2}, {"query": "mlijeko", "amount": 2}],
}
SIZED_LIST = {
    "town": None,
    "lines": [
        {"query": "krastavci", "amount": 2, "unit": "kg"},
        {"query": "mlijeko", "amount": 1, "unit": "l"},
    ],
}


def _run_fixture(town_key: str, payload: dict) -> list[dict]:
    fixture = _fixture(town_key)
    payload = dict(payload)
    payload["town"] = town_key
    client = _client_for(fixture)
    r = client.post("/v2/basket/lines", json=payload)
    assert r.status_code == 200, r.text
    body = r.json()
    winners = []
    for store in body["stores"]:
        for line in store["lines"]:
            winners.append(
                {
                    "store_id": store["store_id"],
                    "line": line["line"],
                    "query": line["query"],
                    "missing": line["missing"],
                    "chosen_ean": (line["chosen"] or {}).get("ean"),
                    "chosen_name": (line["chosen"] or {}).get("name"),
                    "price": line.get("price"),
                    "pack_count": line.get("pack_count"),
                }
            )
    winners.sort(key=lambda w: (w["store_id"], w["line"]))
    return winners


def _run_live(base_url: str, town_key: str, payload: dict) -> list[dict]:
    import urllib.request

    payload = dict(payload)
    payload["town"] = town_key
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v2/basket/lines",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        body = json.loads(resp.read())
    winners = []
    for store in body["stores"]:
        for line in store["lines"]:
            winners.append(
                {
                    "store_id": store["store_id"],
                    "line": line["line"],
                    "query": line["query"],
                    "missing": line["missing"],
                    "chosen_ean": (line["chosen"] or {}).get("ean"),
                    "chosen_name": (line["chosen"] or {}).get("name"),
                    "price": line.get("price"),
                    "pack_count": line.get("pack_count"),
                }
            )
    winners.sort(key=lambda w: (w["store_id"], w["line"]))
    return winners


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--base-url",
        default=None,
        help="live server base URL (staging deferred until cjena_stage_grocery)",
    )
    ap.add_argument(
        "--write-expected",
        action="store_true",
        help="overwrite the committed expected files with the current winners",
    )
    args = ap.parse_args()

    import os

    os.environ["BASKET_FACTS"] = "1"

    failures = 0
    EXPECTED_DIR.mkdir(parents=True, exist_ok=True)
    for town_key in TOWNS:
        for kind, payload in (("owner", OWNER_LIST), ("sized", SIZED_LIST)):
            name = f"{town_key}_{kind}"
            if args.base_url:
                winners = _run_live(args.base_url, town_key, payload)
            else:
                winners = _run_fixture(town_key, payload)
            path = EXPECTED_DIR / f"{name}.json"
            if args.write_expected or not path.exists():
                path.write_text(
                    json.dumps(winners, indent=2, ensure_ascii=False) + "\n"
                )
                print(f"PASS {name}: expected written ({len(winners)} winners)")
                continue
            expected = json.loads(path.read_text())
            if winners == expected:
                print(f"PASS {name}")
            else:
                failures += 1
                print(f"FAIL {name}")
                print(f"  expected: {json.dumps(expected, ensure_ascii=False)}")
                print(f"  actual:   {json.dumps(winners, ensure_ascii=False)}")
    if failures:
        print(f"{failures} fixture(s) diverged from the committed expected files")
        return 1
    print("oracle PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
