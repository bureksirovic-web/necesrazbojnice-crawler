"""Crawler #637. Real crawl shapes, in-process ASGI and isolated storage only."""

import asyncio
import csv
import json
import sqlite3
import sys
from contextlib import asynccontextmanager
from dataclasses import astuple, replace
from decimal import Decimal
from unittest.mock import AsyncMock

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from scripts.ai0 import ean_alias as job
from tests.test_basket_pack_parity import BasketDB, _load_v2
from tests.test_eggunit_253 import _latest_row

CARTON = job.Listing(
    "kaufland",
    "3858883520002",
    "Dukat",
    "Dukat svježe mlijeko 3,2% mm 1L tetrapak",
    "1",
    "KOM",
)
SCAN = job.Listing(
    "plodine",
    "3850354000501",
    "DUKAT",
    "SVJEZE MLIJEKO 3,2% 1 L TB DUKAT",
    "1 L",
    "KOM",
)
PET = replace(SCAN, ean="3850354016083", name=SCAN.name.replace("TB", "PET"))
LARGE = replace(
    PET, ean="3850354016090", name=PET.name.replace("1 L", "1,5 L"), quantity="1,5 L"
)
PAIR = job.Pair(CARTON, SCAN)
STAGE = "cjena_stage_grocery"


def archive(day, *rows):
    for chain in {r.chain for r in rows}:
        folder = day / chain
        folder.mkdir(exist_ok=True)
        with (folder / "products.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["barcode", "brand", "name", "quantity", "unit"])
            writer.writerows(astuple(r)[1:] for r in rows if r.chain == chain)


def test_archive_cross_chain_carton_only(tmp_path):
    archive(tmp_path, CARTON, SCAN, PET, LARGE, replace(SCAN, chain="spar"))
    pairs, counts = job.candidates(tmp_path, "kaufland")
    assert pairs == [PAIR]
    assert counts == {"rows": 1, "385888": 1, "candidates": 1}
    archive(tmp_path, CARTON, SCAN, replace(SCAN, chain="kaufland"))
    assert not job.candidates(tmp_path, "kaufland")[0]


@pytest.mark.parametrize(
    "other",
    [
        PET,
        LARGE,
        replace(LARGE, name=LARGE.name.replace("PET", "TB")),
        replace(SCAN, name=SCAN.name.replace(" TB", "")),
        replace(SCAN, name=SCAN.name.replace("3,2", "2,8")),
        replace(SCAN, name=SCAN.name.replace("1 L", "2x1 L")),
        replace(SCAN, name=SCAN.name + " LIGHT"),
        replace(SCAN, brand="Another"),
        replace(SCAN, quantity="1.5 L"),
        replace(SCAN, ean="3850354000500"),
    ],
)
def test_reject_unsafe_match(tmp_path, other):
    archive(tmp_path, CARTON, other)
    assert job.candidates(tmp_path, "kaufland")[0] == []


def test_ambiguous_candidates_are_excluded(tmp_path):
    archive(tmp_path, CARTON, SCAN, replace(SCAN, ean=PET.ean))
    assert not job.candidates(tmp_path, "kaufland")[0]
    archive(tmp_path, CARTON, SCAN, replace(PET, chain="spar", ean=SCAN.ean))
    assert not job.candidates(tmp_path, "kaufland")[0]


def test_volume_normalized_without_changing_packaging():
    assert (
        replace(SCAN, name=SCAN.name.replace("1 L", "1000 ml")).identity()
        == CARTON.identity()
    )
    assert replace(CARTON, quantity="1.5").identity() is None


def test_held_out_sample_binds_even_unsampled_scores():
    pairs = [job.Pair(CARTON, replace(SCAN, chain=f"chain{i}")) for i in range(60)]
    votes = {p.key: 0.99 for p in pairs}
    original = job.packet(pairs, votes)
    assert job.packet(pairs[::-1], votes) == original
    sampled = {r["key"] for r in original["review"]}
    assert len(sampled) == 50
    votes[next(iter(votes.keys() - sampled))] = 0.98
    changed = job.packet(pairs, votes)
    assert changed["review"] == original["review"]
    assert changed["batch"] != original["batch"]


def test_disabled_by_default(monkeypatch):
    from service.config import Settings

    monkeypatch.delenv("V2_EAN_ALIASES", raising=False)
    assert not Settings().v2_ean_aliases
    monkeypatch.setenv("V2_EAN_ALIASES", "true")
    assert Settings().v2_ean_aliases


def test_gate_rejects_bad_scores_and_closed_engine(monkeypatch):
    monkeypatch.setattr(job.enrich_batch, "offpeak_ok", lambda: False)
    post = AsyncMock()
    monkeypatch.setattr(job.enrich_batch, "_post_completion", post)
    with pytest.raises(RuntimeError, match="gate closed"):
        asyncio.run(job.propose([PAIR]))
    post.assert_not_awaited()
    monkeypatch.setattr(job.enrich_batch, "offpeak_ok", lambda: True)
    for response in [
        '{"confidence":true}',
        '{"confidence":2}',
        '{"confidence":1,"name":"X"}',
    ]:
        post.return_value = response
        with pytest.raises(ValueError):
            asyncio.run(job.propose([PAIR]))


def test_review_and_database_guards_before_connection(monkeypatch):
    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    votes = {PAIR.key: 0.99}
    packet = job.packet([PAIR], votes)
    for approval in [None, False, 1, "true"]:
        packet["review"][0]["approved"] = approval
        with pytest.raises(ValueError, match="human review"):
            asyncio.run(job.publish(STAGE, "kaufland", [PAIR], votes, packet))
    packet["review"][0]["approved"] = True
    for changed in [{}, {PAIR.key: 0.98}, {PAIR.key: 0.97}, {PAIR.key: float("nan")}]:
        with pytest.raises(ValueError):
            asyncio.run(job.publish(STAGE, "kaufland", [PAIR], changed, packet))
    for database in ["", "other", STAGE + "?dbname=other", "cjena_stage_"]:
        with pytest.raises(ValueError, match="staging database"):
            asyncio.run(job.publish(database, "kaufland", [PAIR], votes, packet))
    connect.assert_not_awaited()


def test_offline_cli_and_staging_publish(monkeypatch, tmp_path):
    archive(tmp_path, CARTON, SCAN, PET, LARGE)
    batch = tmp_path / "batch"
    post = AsyncMock(return_value='{"confidence":0.98}')
    monkeypatch.setattr(job.enrich_batch, "offpeak_ok", lambda: True)
    monkeypatch.setattr(job.enrich_batch, "_post_completion", post)
    conn = AsyncMock()
    conn.fetchval.return_value = STAGE

    @asynccontextmanager
    async def transaction():
        yield

    conn.transaction = transaction
    connect = AsyncMock(return_value=conn)
    monkeypatch.setattr(asyncpg, "connect", connect)
    argv = ["ean_alias", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", argv)
    job.main()
    post.assert_not_awaited()
    monkeypatch.setattr(sys, "argv", argv + ["--propose", str(batch)])
    job.main()
    connect.assert_not_awaited()
    assert post.await_args is not None
    body = job.enrich_batch._build_request(*post.await_args.args[:2])
    assert body["response_format"]["json_schema"]["schema"]["required"] == [
        "confidence"
    ]
    review = batch / "review.json"
    packet = json.loads(review.read_text())
    assert packet["review"][0]["approved"] is None
    packet["review"][0]["approved"] = True
    review.write_text(json.dumps(packet))
    monkeypatch.setattr(sys, "argv", argv + ["--publish", str(batch)])
    job.main()
    connect.assert_awaited_once_with(database=STAGE, host="/run/postgresql", port=5432)
    assert conn.executemany.await_args.args[1] == [
        ("kaufland", CARTON.ean, SCAN.ean, job.METHOD, Decimal("0.98"))
    ]
    assert (
        "DELETE FROM cjena.ean_alias WHERE chain = $1 AND method = $2"
        in conn.execute.await_args.args[0]
    )
    conn.close.assert_awaited_once()
    conn.fetchval.return_value = "cjena_stage_wrong"
    with pytest.raises(ValueError, match="unexpected staging database"):
        job.main()
    conn.executemany.assert_awaited_once()


class Offers(BasketDB):
    """Run the actual alias join in memory with SQLite equivalents for PG arrays."""

    def __init__(self):
        product = dict(
            id=1,
            ean=SCAN.ean,
            brand=SCAN.brand,
            name=SCAN.name,
            quantity=None,
            unit=None,
        )
        super().__init__(
            product=product,
            cp_rows=[],
            latest_rows=[],
            chain_rows=[dict(id=28, code="kaufland")],
        )
        self.store_rows[0].update(
            store_code="1330", chain_code="kaufland", town_name="Đakovo"
        )
        self.price(42, "1.29")
        self.alias_reads = 0
        self.missing_table = False
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            ATTACH ':memory:' AS cjena;
            ATTACH ':memory:' AS public;
            CREATE TABLE public.chains(id,code);
            INSERT INTO public.chains VALUES(28,'kaufland'),(29,'spar');
            CREATE TABLE public.products(id,ean);
            CREATE TABLE public.chain_products(id,chain_id,product_id,code,name,brand,category,quantity,unit);
            CREATE TABLE cjena.ean_alias(chain,chain_ean,canonical_ean,confidence);
        """)
        self.db.executemany(
            "INSERT INTO public.products VALUES (?,?)", [(1, SCAN.ean), (2, CARTON.ean)]
        )
        self.db.execute(
            "INSERT INTO cjena.ean_alias VALUES ('kaufland',?,?,0.98)",
            (CARTON.ean, SCAN.ean),
        )
        self.db.executemany(
            "INSERT INTO public.chain_products VALUES (?,?,2,'00400042',?,'Dukat','HRANA','1','KOM')",
            [(42, 28, CARTON.name), (43, 29, CARTON.name)],
        )

    def price(self, cp, amount):
        price = Decimal(amount)
        self.latest_rows.append(_latest_row(cp, unit_price=price, regular=price))

    async def fetch(self, sql, *args):
        if "FROM cjena.ean_alias" in sql:
            self.alias_reads += 1
            if self.missing_table:
                raise asyncpg.UndefinedTableError()
            eans, chains, threshold = args
            sql = sql.replace(
                "= ANY($1::text[])", "IN (SELECT value FROM json_each(?1))"
            )
            sql = (
                sql.replace("$2::text[] IS NULL", "?2 IS NULL")
                .replace("= ANY($2::text[])", "IN (SELECT value FROM json_each(?2))")
                .replace("$3", "?3")
            )
            return list(
                self.db.execute(
                    sql,
                    (
                        json.dumps(eans),
                        json.dumps(chains) if chains else None,
                        float(threshold),
                    ),
                )
            )
        if "SELECT id FROM public.chains" in sql:
            return [{"id": 28}]
        if "FROM public.prices" in sql:
            if "anchor_price_date" not in sql:
                return []
            assert args[2] == [903] and args[3] is False
            if 42 in args[0]:
                assert "s.chain_id = listing.chain_id" in sql
            return [r for r in self.latest_rows if r["chain_product_id"] in args[0]]
        if "FROM public.products WHERE ean = ANY" in sql and CARTON.ean in args[0]:
            return [self.product, dict(self.product, id=2, ean=CARTON.ean)]
        if "FROM public.chain_products" in sql and 2 in args[0]:
            return [
                dict(
                    self.db.execute(
                        "SELECT * FROM public.chain_products WHERE id=42"
                    ).fetchone()
                )
            ]
        return await super().fetch(sql, *args)

    async def fetchrow(self, sql, *args):
        if "public.product_info" in sql:
            assert args == (SCAN.ean,)
            return None
        return await super().fetchrow(sql, *args)


@pytest.fixture
def offers(monkeypatch):
    v2 = _load_v2()
    db = Offers()
    monkeypatch.setattr(v2.settings, "v2_ean_aliases", True)
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "pack_for", AsyncMock(return_value=[]))
    monkeypatch.setattr(v2, "_nearby_offer_stores", AsyncMock(return_value=[]))
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")

    async def get(path="basket", **params):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                f"/v2/{path}/",
                params={"town": "djakovo", "chains": "kaufland", **params},
            )
            assert response.status_code == 200, response.text
            return response.json()

    yield db, get
    db.db.close()


def test_carton_basket_and_resolve(offers):
    db, get = offers
    basket = asyncio.run(get(eans="0" + SCAN.ean))
    store = basket["stores"][0]
    assert store["store_code"] == "1330" and store["missing_eans"] == []
    assert store["complete"] and store["total"] == basket["cheapest"]["total"] == 1.29
    item = store["items"][0]
    assert item["ean"] == SCAN.ean and item["price"] == 1.29
    product = asyncio.run(get("products/" + SCAN.ean))
    offer = product["chains"][0]
    assert product["ean"] == SCAN.ean and offer["min_price"] == 1.29
    assert offer["code"] == "00400042"
    for row in [item, offer]:
        assert row["alias_of"] == SCAN.ean and row["chain_ean"] == CARTON.ean
        assert row["base_quantity"] == 1 and row["unit_price_min"] == 1.29
    assert db.alias_reads == 2


def test_exact_wins_even_when_dearer(offers):
    db, get = offers
    db.cp_rows.append(
        dict(
            db.db.execute("SELECT * FROM public.chain_products WHERE id=42").fetchone(),
            id=44,
            product_id=1,
        )
    )
    db.price(44, "1.49")
    basket = asyncio.run(get(eans=SCAN.ean))
    item = basket["stores"][0]["items"][0]
    offer = asyncio.run(get("products/" + SCAN.ean))["chains"][0]
    assert item["price"] == offer["min_price"] == offer["avg_price"] == 1.49
    for row in [item, offer]:
        assert row["unit_price_min"] == 1.49
        assert "alias_of" not in row and "chain_ean" not in row


def test_both_barcodes_requested(offers):
    db, get = offers
    result = asyncio.run(get(eans=f"{SCAN.ean},{CARTON.ean}"))
    alias, exact = result["stores"][0]["items"]
    assert alias["chain_ean"] == exact["ean"] == CARTON.ean
    assert "alias_of" not in exact and db.alias_reads == 1


@pytest.mark.parametrize("condition", ["disabled", "absent", "low", "unpriced"])
def test_missing_stays_incomplete(offers, monkeypatch, condition):
    db, get = offers
    if condition == "disabled":
        monkeypatch.setattr(_load_v2().settings, "v2_ean_aliases", False)
    if condition == "absent":
        db.missing_table = True
    if condition == "low":
        db.db.execute("UPDATE cjena.ean_alias SET confidence=0.979")
    if condition == "unpriced":
        db.latest_rows.clear()
    result = asyncio.run(get(eans=SCAN.ean))
    store = result["stores"][0]
    assert store["missing_eans"] == [SCAN.ean] and store["total"] is None
    assert result["ranking"] == [] and store["items"] == [
        {"ean": SCAN.ean, "price": None}
    ]
    assert db.alias_reads == int(condition != "disabled")


def test_chain_scope_and_one_way_lookup(offers):
    db, _ = offers
    lookup = _load_v2()._alias_listings
    assert asyncio.run(lookup([SCAN.ean], ["spar"])) == []
    assert asyncio.run(lookup([CARTON.ean], None)) == []
    assert [r["id"] for r in asyncio.run(lookup([SCAN.ean], None))] == [42]
