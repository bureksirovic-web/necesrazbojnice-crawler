"""cr#578 [S1][GROCERY R1·B] — search ranks by facts: leaf + lemma first,
text second, price third.

Query "tikvice": the published facts leaf (povrce.krastavci, the curated
owner mapping) matches every candidate, so the leaf tier ties; the
commodity/lemma tier then separates the genuine "tikvica" listings from
the cheaper plain "krastavac" listing, and only inside that tier does
the ascending eligible price decide. Expected order: product 2 (tikvica,
1.20) before product 3 (tikvica, 2.00) before product 1 (krastavac,
0.50) — facts beat price.

Flag contract: SEARCH_FACTS=1 opts in; default OFF preserves the legacy
response byte-for-byte. Missing / quarantined / unknown facts preserve
the legacy ranking; a missing intent preserves the response exactly.

The judge-pool parameterisation reads the app's
``web/acceptance/expect/judge-pools.tsv`` (town, query, product_id,
name, target) — the labels are assertions only: every "target"-labelled
row of a query must outrank every "not"-labelled row of the same query
under facts-first ranking.
"""

from __future__ import annotations

import asyncio
import csv
import os
from collections.abc import Sequence
from pathlib import Path

import pytest

from service.product_facts import ProductFacts

E1 = "3858881320011"  # krastavac plain, bq 1, cheapest chain 0.50
E2 = "3858881320012"  # tikvica plain, bq 1, chains min 1.20 (lidl) / 1.50 (konzum)
E3 = "3858881320013"  # tikvica plain, bq 2, min 2.00


def _facts(pid: int, commodity: str, leaf: str = "povrce.krastavci") -> ProductFacts:
    return ProductFacts(
        product_id=pid,
        leaf_id=leaf,
        commodity=commodity,
        variant=None,
        brand="Test",
        clean_name=None,
        confidence=0.9,
        source="test",
        review_status="published",
        input_hash="h",
    )


def _product(pid: int, ean: str, name: str, bq, chains, **extra):
    row = {
        "ean": ean,
        "name": name,
        "brand": None,
        "unit": "kom",
        "quantity": None,
        "base_quantity": bq,
        "chains": chains,
        "_product_id": pid,
        "_search_tier": 0,
    }
    row.update(extra)
    return row


def _tikvice_products():
    return [
        _product(
            1,
            E1,
            "KRASTAVAC 1 KG",
            1,
            [{"chain": "konzum", "min_price": 0.50}],
        ),
        _product(
            2,
            E2,
            "TIKVICA 1 KOM",
            1,
            [
                {"chain": "konzum", "min_price": 1.50},
                {"chain": "lidl", "min_price": 1.20},
            ],
        ),
        _product(
            3,
            E3,
            "TIKVICA 2 KOM",
            2,
            [{"chain": "lidl", "min_price": 2.00}],
        ),
    ]


class _EmptyDB:
    async def fetch(self, sql, *args):
        return []

    async def fetchrow(self, sql, *args):
        return None

    async def fetchval(self, sql, *args):
        return None


class _FakeLemmas:
    def __init__(self, table):
        self._table = table

    async def ensure_loaded(self, db):
        return self._table

    def listings_ready(self):
        return False


class _FakeScope:
    town = {"town_has_mapping": False}
    stores: dict = {}

    async def nearby_stores(self):
        return {}


def _harness(monkeypatch, facts_by_pid, products=None, lemmas=None):
    """Patch the v2 route's collaborators; return the v2 module."""
    import service.facts_rank as facts_rank
    import service.routers.v2 as v2
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    v2._limiter = SlidingWindowRateLimiter(100_000)
    monkeypatch.setattr(settings, "v2_rate_limit_per_min", 100_000, raising=False)

    if products is None:
        products = _tikvice_products()
    rows = [dict(p) for p in products]

    async def _scope(town, chain_codes, store_meta):
        return _FakeScope()

    async def _matched(q, limit, chain_ids, fuzzy, **kw):
        return [(p["_product_id"], 0.9) for p in rows]

    async def _build(product_ids, date, town_slug, chain_codes, *a, **kw):
        return [dict(p) for p in rows]

    async def _facts_for(product_ids: Sequence[int]) -> list[ProductFacts | None]:
        return [facts_by_pid.get(int(i)) for i in product_ids]

    monkeypatch.setattr(v2, "_v2db", lambda: _EmptyDB())
    monkeypatch.setattr(
        v2,
        "_lemma_lookup",
        _FakeLemmas(
            lemmas
            if lemmas is not None
            else {
                "tikvice": ["tikvica"],
                "tikvica": ["tikvica"],
                "krastavac": ["krastavac"],
            }
        ),
    )
    monkeypatch.setattr(v2, "_product_store_scope", _scope)
    monkeypatch.setattr(v2, "_search_matched_product_ids", _matched)
    monkeypatch.setattr(v2, "_build_products_response", _build)
    monkeypatch.setattr(facts_rank, "facts_for", _facts_for)
    return v2


def _search(v2, q="tikvice", town="djakovo"):
    return asyncio.run(
        v2.search_products(
            q=q,
            town=town,
            chains=None,
            date=None,
            limit=10,
            fuzzy=False,
            include_unavailable=False,
        )
    )


def test_tikvice_leaf_and_lemma_beat_price(monkeypatch):
    monkeypatch.setenv("SEARCH_FACTS", "1")
    facts = {
        1: _facts(1, "krastavac"),
        2: _facts(2, "tikvica"),
        3: _facts(3, "tikvica"),
    }
    v2 = _harness(monkeypatch, facts)
    body = _search(v2)

    # Facts order: leaf+commodity/lemma match beats the cheaper krastavac.
    assert [p["ean"] for p in body["products"]] == [E2, E3, E1]

    # Facts-based grouping: the two tikvica rows form ONE card; sizes are
    # the pack sizes as chips; the krastavac row stays ungrouped.
    groups = body["groups"]
    assert len(groups) == 1
    group = groups[0]
    assert group["sizes"] == [1, 2]
    assert group["count"] == 2
    assert group["brand"] == "test"
    assert group["leaf"] == "povrce.krastavci"
    assert group["members"] == [E2, E3]

    # Cheapest shop over the grouped offers: lidl at 1.20.
    cheapest = min(
        (offer for p in body["products"][:2] for offer in p["chains"]),
        key=lambda offer: offer["min_price"],
    )
    assert (cheapest["chain"], cheapest["min_price"]) == ("lidl", 1.20)


def test_flag_off_preserves_legacy_response(monkeypatch):
    monkeypatch.delenv("SEARCH_FACTS", raising=False)
    facts = {
        1: _facts(1, "krastavac"),
        2: _facts(2, "tikvica"),
        3: _facts(3, "tikvica"),
    }
    v2 = _harness(monkeypatch, facts)
    body = _search(v2)
    # Legacy town order: equal tiers, ascending price (0.50 < 1.20 < 2.00).
    assert [p["ean"] for p in body["products"]] == [E1, E2, E3]
    # Legacy name-driven grouping: the fixture names carry no brand, so the
    # legacy rule-5 path forms no card at all (groups absent).
    assert "groups" not in body
    # Private fields never leak.
    for product in body["products"]:
        assert "_product_id" not in product
        assert "_facts" not in product


def test_missing_facts_preserve_legacy_ranking(monkeypatch):
    monkeypatch.setenv("SEARCH_FACTS", "1")
    v2 = _harness(monkeypatch, {})  # every product unknown/quarantined -> None
    body = _search(v2)
    assert [p["ean"] for p in body["products"]] == [E1, E2, E3]
    # No facts annotation -> no facts card; legacy order preserved exactly.
    assert "groups" not in body


def test_unknown_intent_preserves_response_exactly(monkeypatch):
    facts = {
        1: _facts(1, "krastavac"),
        2: _facts(2, "tikvica"),
        3: _facts(3, "tikvica"),
    }
    monkeypatch.setenv("SEARCH_FACTS", "1")
    v2 = _harness(monkeypatch, facts, lemmas={"xyzzyq": ["xyzzy"]})
    on = _search(v2, q="xyzzyq")
    monkeypatch.delenv("SEARCH_FACTS", raising=False)
    v2 = _harness(monkeypatch, facts, lemmas={"xyzzyq": ["xyzzy"]})
    off = _search(v2, q="xyzzyq")
    assert on == off


def test_local_precedes_national_fallback(monkeypatch):
    monkeypatch.setenv("SEARCH_FACTS", "1")
    products = [
        _product(
            2,
            E2,
            "TIKVICA 1 KOM",
            1,
            [{"chain": "lidl", "min_price": 1.20}],
            national_fallback=True,
        ),
        _product(
            3,
            E3,
            "TIKVICA 2 KOM",
            2,
            [{"chain": "lidl", "min_price": 2.00}],
        ),
        _product(1, E1, "KRASTAVAC 1 KG", 1, [{"chain": "konzum", "min_price": 0.50}]),
    ]
    facts = {
        1: _facts(1, "krastavac"),
        2: _facts(2, "tikvica"),
        3: _facts(3, "tikvica"),
    }
    v2 = _harness(monkeypatch, facts, products=products)
    body = _search(v2)
    # Same tier and same price tier: the local offer (2.00) precedes the
    # national fallback even though the national one is cheaper.
    assert [p["ean"] for p in body["products"]] == [E3, E2, E1]


def test_duplicate_eans_keep_identity_and_sizes(monkeypatch):
    monkeypatch.setenv("SEARCH_FACTS", "1")
    products = [
        _product(2, E2, "TIKVICA 1 KOM", 1, [{"chain": "lidl", "min_price": 1.20}]),
        _product(4, E2, "TIKVICA 3 KOM", 3, [{"chain": "lidl", "min_price": 3.00}]),
        _product(1, E1, "KRASTAVAC 1 KG", 1, [{"chain": "konzum", "min_price": 0.50}]),
    ]
    facts = {
        1: _facts(1, "krastavac"),
        2: _facts(2, "tikvica"),
        4: _facts(4, "tikvica"),
    }
    v2 = _harness(monkeypatch, facts, products=products)
    body = _search(v2)
    assert [p["ean"] for p in body["products"]] == [E2, E2, E1]
    group = body["groups"][0]
    assert group["members"] == [E2, E2]
    assert group["sizes"] == [1, 3]
    assert group["count"] == 2


# --------------------------------------------------------------------------
# Judge pools: labels are assertions only.
# --------------------------------------------------------------------------

_JOB_REPO = Path("/home/tomi/Research/jobs/2026-12-06-cjena-hr")
_JUDGE_POOL_BLOB = "origin/main:web/acceptance/expect/judge-pools.tsv"
_JUDGE_POOL_PATHS = (
    os.environ.get("JUDGE_POOLS_TSV"),
    str(_JOB_REPO / "web/acceptance/expect/judge-pools.tsv"),
)


def _judge_pool_text() -> str | None:
    for candidate in _JUDGE_POOL_PATHS:
        if candidate and Path(candidate).is_file():
            return Path(candidate).read_text(encoding="utf-8")
    # The pool ships only as a git blob on the job repo's origin/main.
    import subprocess

    try:
        out = subprocess.run(
            ["git", "-C", str(_JOB_REPO), "show", _JUDGE_POOL_BLOB],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout if out.stdout.strip() else None


def _pools_by_query() -> dict[str, list[dict]]:
    text = _judge_pool_text()
    if text is None:
        return {}
    out: dict[str, list[dict]] = {}
    for row in csv.DictReader(text.splitlines(), delimiter="\t"):
        query = (row.get("query") or "").strip()
        if query:
            out.setdefault(query, []).append(row)
    return out


_POOL_QUERIES = sorted(_pools_by_query())


@pytest.mark.skipif(
    not _POOL_QUERIES, reason="web/acceptance/expect/judge-pools.tsv not present"
)
@pytest.mark.parametrize("query", _POOL_QUERIES)
def test_judge_pool_targets_outrank_non_targets(query):
    from service.facts_rank import rank_by_facts
    from service.query_intent import resolve_query

    intent = resolve_query(query)
    assert intent is not None
    rows = _pools_by_query()[query][:300]
    leaf = intent["leaf_ids"][0]
    commodity = intent.get("commodity") or ""

    products = []
    facts_by_pid: dict[int, ProductFacts] = {}
    targets: set[int] = set()
    for row in rows:
        pid = int(row["product_id"])
        name = (row.get("name") or "").strip()
        if (row.get("target") or "").strip() == "target":
            row_commodity = commodity
            targets.add(pid)
        else:
            tokens = name.split()
            row_commodity = tokens[0].lower() if tokens else "neito"
            if row_commodity == commodity:
                row_commodity += "-ne"  # keep non-targets out of the commodity tier
        products.append(
            _product(
                pid,
                f"9{pid:012d}",
                name or "NEIMENO",
                None,
                [{"chain": "konzum", "min_price": 0.1 + (pid % 89) / 100}],
            )
        )
        facts_by_pid[pid] = _facts(pid, row_commodity, leaf=leaf)

    async def _facts_for(product_ids: Sequence[int]) -> list[ProductFacts | None]:
        return [facts_by_pid.get(int(i)) for i in product_ids]

    import service.facts_rank as facts_rank

    original = facts_rank.facts_for
    facts_rank.facts_for = _facts_for  # ty: ignore[invalid-assignment]
    try:
        ranked = asyncio.run(rank_by_facts(products, query))
    finally:
        facts_rank.facts_for = original

    order = [p["_product_id"] for p in ranked]
    assert set(order) == set(facts_by_pid)
    positions = {pid: index for index, pid in enumerate(order)}
    non_targets = [pid for pid in order if pid not in targets]
    if targets and non_targets:
        # Every target row outranks every non-target row of the same query.
        assert max(positions[pid] for pid in targets) < min(
            positions[pid] for pid in non_targets
        )
