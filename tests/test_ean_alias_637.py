"""Crawler #637. Real crawl shapes, in-process ASGI and isolated storage only."""

import asyncio
import csv
import json
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager
from copy import copy
from dataclasses import astuple, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from shutil import copytree
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from scripts.ai0 import ean_alias as job
from service.db.ro import ReadOnlyDatabase
from tests.test_basket_pack_parity import BasketDB, _load_v2
from tests.test_eggunit_253 import _latest_row

CARTON = job.Listing(
    "kaufland",
    "3858883520002",
    "Dukat",
    "Dukat svježe mlijeko 3,2% mm 1L tetrapak",
    "1",
    "KOM",
    "00400042",
)
SCAN = job.Listing(
    "plodine",
    "3850354000501",
    "DUKAT",
    "SVJEZE MLIJEKO 3,2% 1 L TB DUKAT",
    "1 L",
    "KOM",
    "021762",
)
PET = replace(
    SCAN, product_id="021763", ean="3850354016083", name=SCAN.name.replace("TB", "PET")
)
LARGE = replace(
    PET,
    product_id="021764",
    ean="3850354016090",
    name=PET.name.replace("1 L", "1,5 L"),
    quantity="1,5 L",
)
PAIR = job.Pair(CARTON, SCAN)
STAGE = "cjena_stage_grocery"


def archive(day, *rows):
    for chain in {r.chain for r in rows}:
        folder = day / chain
        folder.mkdir(exist_ok=True)
        with (folder / "products.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                ["barcode", "brand", "name", "quantity", "unit", "product_id"]
            )
            writer.writerows(astuple(r)[1:] for r in rows if r.chain == chain)


def test_archive_cross_chain_carton_only(tmp_path):
    archive(tmp_path, CARTON, SCAN, PET, LARGE, replace(SCAN, chain="spar"))
    pairs, counts = job.candidates(tmp_path, "kaufland")
    assert pairs == [PAIR]
    assert counts == {
        "chains": 3,
        "high_pairs": 1,
        "medium_pairs": 0,
        "rows": 1,
        "385888": 1,
        "candidates": 1,
        "high": 1,
        "medium": 0,
        "blocked": 0,
        "no_exact_ean": 1,
    }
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


@pytest.mark.parametrize(
    "third_name,third_brand",
    [("Dukat jogurt vanilija 1 L", "Dukat"), ("Jogurt vanilija 1 L", "")],
)
def test_other_chain_flavour_conflict_blocks(tmp_path, third_name, third_brand):
    base = replace(CARTON, name="Dukat jogurt jagoda 1 L", quantity="1 L")
    scan = replace(SCAN, name="Dukat jogurt jagoda 1 L", brand="Dukat")
    third = replace(
        scan, chain="konzum", name=third_name, brand=third_brand, product_id="9"
    )
    archive(tmp_path, base, scan, third)
    pairs, counts = job.candidates(tmp_path, "kaufland")
    assert pairs == []
    assert counts["blocked"] == 1
    archive(tmp_path, base, scan, replace(third, name="Dukat jogurt jagoda 1 L"))
    assert len(job.candidates(tmp_path, "kaufland")[0]) == 1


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


def test_review_binds_all_listings_and_scores():
    pairs = [job.Pair(CARTON, replace(SCAN, chain=f"chain{i}")) for i in range(60)]
    votes = {p.key: 0.99 for p in pairs}
    version = {"day": "2026-12-15", "sha256": "abc"}
    original = job.packet(pairs, votes, version)
    assert job.packet(pairs[::-1], votes, version) == original
    sampled = {r["key"] for r in original["review"]}
    assert len(sampled) == 60
    votes[next(iter(votes))] = 0.98
    changed = job.packet(pairs, votes, version)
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


@pytest.fixture
def complete_day(monkeypatch, tmp_path):
    day = tmp_path / "2026-12-15"
    day.mkdir()
    archive(day, CARTON, SCAN, PET, LARGE)
    monkeypatch.setattr(
        job.daily, "EXPECTED", {"kaufland": (1, 1, 1), "plodine": (1, 3, 1)}
    )
    for chain in job.daily.EXPECTED:
        for name in ("stores.csv", "prices.csv"):
            (day / chain / name).write_text("header\nrow\n")
    return day


def test_review_and_database_guards_before_connection(monkeypatch, complete_day):
    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    votes = {PAIR.key: 0.99}
    packet = job.packet([PAIR], votes, job.snapshot(complete_day))
    for approval in [None, False, 1, "true"]:
        packet["review"][0]["approved"] = approval
        with pytest.raises(ValueError, match="human review"):
            asyncio.run(job.publish(STAGE, "kaufland", complete_day, votes, packet))
    packet["review"][0]["approved"] = True
    for changed in [{}, {PAIR.key: 0.98}, {PAIR.key: 0.97}, {PAIR.key: float("nan")}]:
        with pytest.raises(ValueError):
            asyncio.run(job.publish(STAGE, "kaufland", complete_day, changed, packet))
    for database in ["", "other", STAGE + "?dbname=other", "cjena_stage_"]:
        with pytest.raises(ValueError, match="staging database"):
            asyncio.run(job.publish(database, "kaufland", complete_day, votes, packet))
    connect.assert_not_awaited()


def test_offline_cli_and_staging_publish(monkeypatch, tmp_path, complete_day):
    batch = tmp_path / "batch"
    post = AsyncMock(return_value='{"confidence":0.98}')
    monkeypatch.setattr(job.enrich_batch, "offpeak_ok", lambda: True)
    monkeypatch.setattr(job.enrich_batch, "_post_completion", post)
    conn = AsyncMock()
    conn.fetchval.return_value = STAGE
    conn.fetchrow.return_value = None

    @asynccontextmanager
    async def transaction():
        yield

    conn.transaction = transaction
    connect = AsyncMock(return_value=conn)
    monkeypatch.setattr(asyncpg, "connect", connect)
    argv = ["ean_alias", str(complete_day)]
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
        (
            "kaufland",
            CARTON.ean,
            SCAN.ean,
            job.METHOD,
            Decimal("0.98"),
            CARTON.product_id,
            CARTON.fingerprint(),
            SCAN.chain,
            SCAN.product_id,
            SCAN.fingerprint(),
            date(2026, 12, 15),
            packet["batch"],
        )
    ]
    assert (
        "DELETE FROM cjena.ean_alias WHERE chain = $1 AND method = $2"
        in conn.execute.await_args.args[0]
    )
    conn.close.assert_awaited_once()
    calls = [call.args[0] for call in conn.mock_calls if call.args]
    lock = next(i for i, sql in enumerate(calls) if sql.startswith("LOCK TABLE"))
    check = next(
        i for i, sql in enumerate(calls) if sql.startswith("SELECT snapshot_day")
    )
    delete = next(i for i, sql in enumerate(calls) if sql.startswith("DELETE FROM"))
    assert lock < check < delete
    conn.execute.reset_mock()
    for previous in [date(2026, 12, 16), date(2026, 12, 15)]:
        conn.fetchrow.return_value = {
            "snapshot_day": previous,
            "batch_hash": "different",
        }
        with pytest.raises(ValueError, match="stale"):
            job.main()
    assert all(
        "DELETE FROM" not in call.args[0] for call in conn.execute.await_args_list
    )
    conn.fetchrow.return_value = {
        "snapshot_day": date(2026, 12, 15),
        "batch_hash": packet["batch"],
    }
    job.main()
    conn.executemany.assert_awaited_once()
    conn.fetchval.return_value = "cjena_stage_wrong"
    with pytest.raises(ValueError, match="unexpected staging database"):
        job.main()
    conn.executemany.assert_awaited_once()


def test_reviewed_revocation(monkeypatch, complete_day, tmp_path):
    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    archive(complete_day, replace(CARTON, brand="Unrelated"))
    batch = tmp_path / "empty"
    monkeypatch.setattr(
        sys, "argv", ["ean_alias", str(complete_day), "--propose", str(batch)]
    )
    job.main()
    packet = json.loads((batch / "review.json").read_text())
    assert packet["review"] == [{"revoke_all": "kaufland", "approved": None}]
    for approval in [None, False, 1, "true"]:
        packet["review"][0]["approved"] = approval
        with pytest.raises(ValueError, match="human review"):
            asyncio.run(job.publish(STAGE, "kaufland", complete_day, {}, packet))
    packet["review"][0]["approved"] = True
    with pytest.raises(ValueError, match="human review"):
        asyncio.run(job.publish(STAGE, "plodine", complete_day, {}, packet))
    connect.assert_not_awaited()


@pytest.fixture
def staging_pg(tmp_path, monkeypatch):
    """Run real publisher transactions via stdin in a private socketless cluster."""
    pg = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
    data = tmp_path / "pg"
    subprocess.run(
        [pg / "initdb", "-D", data, "--no-sync", "--no-locale", "-E", "UTF8"],
        check=True,
    )
    backend = [
        pg / "postgres",
        "--single",
        "-D",
        data,
        "-j",
        "-F",
        "-c",
        "exit_on_error=on",
    ]

    def sql(statement, database=STAGE):
        return subprocess.run(
            [*backend, database],
            input=statement + "\n\n",
            text=True,
            stdout=subprocess.PIPE,
            check=True,
        ).stdout

    sql(f"CREATE DATABASE {STAGE};", "postgres")
    sql("CREATE ROLE cjena_ro; CREATE SCHEMA cjena;")

    # Adapt only the transport. PREPARE checks the original $n parameters,
    # and PostgreSQL supplies both the current database and snapshot guard.
    @asynccontextmanager
    async def transaction():
        with subprocess.Popen(
            [*backend, STAGE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as process:
            stdin, stdout = process.stdin, process.stdout
            assert stdin is not None and stdout is not None

            async def execute(query, *params):
                if params:
                    values = ", ".join(
                        "'" + str(v).replace("'", "''") + "'" for v in params
                    )
                    query = f"PREPARE q AS {query}; EXECUTE q({values}); DEALLOCATE q"
                # -j terminates input on a semicolon followed by a blank line.
                stdin.write(query.rstrip(";\n").replace("\n\n", "\n") + ";\n\n")

            async def executemany(query, rows):
                for row in rows:
                    await execute(query, *row)

            async def fetchrow(query, *params):
                await execute(
                    f"SELECT coalesce((SELECT row_to_json(r) FROM ({query}) r), 'null'::json) AS result",
                    *params,
                )
                stdin.flush()
                for line in stdout:
                    if "FATAL:" in line:
                        pytest.fail(line)
                    if 'result = "' in line:
                        row, _ = json.JSONDecoder().raw_decode(
                            line.split('result = "', 1)[1]
                        )
                        if row and "snapshot_day" in row:
                            row["snapshot_day"] = date.fromisoformat(
                                row["snapshot_day"]
                            )
                        return row
                pytest.fail("PostgreSQL closed before returning the result")

            async def fetchval(query):
                return (await fetchrow(query))["current_database"]

            conn.execute, conn.executemany = execute, executemany
            conn.fetchrow, conn.fetchval = fetchrow, fetchval
            await execute("BEGIN")
            yield
            output, _ = process.communicate("COMMIT;\n\n", timeout=10)
            if process.returncode:
                raise RuntimeError(output)

    conn = SimpleNamespace(transaction=transaction, close=AsyncMock())
    monkeypatch.setattr(asyncpg, "connect", AsyncMock(return_value=conn))
    return sql


@pytest.mark.parametrize(
    "empty_score", [None, 0.97], ids=["no-pairs", "below-threshold"]
)
def test_postgres_replacement_and_rollback(staging_pg, complete_day, empty_score):
    def publish(day, score):
        folder = copytree(complete_day, complete_day.with_name(day), dirs_exist_ok=True)
        if score is None:
            archive(folder, replace(CARTON, brand="Unrelated"))
        pairs, version = job.reviewed_inputs(folder, "kaufland")
        votes = {pair.key: score for pair in pairs}
        packet = job.packet(pairs, votes, version, chain="kaufland")
        packet["review"][0]["approved"] = True
        asyncio.run(job.publish(STAGE, "kaufland", folder, votes, packet))
        return packet["batch"]

    first = publish("2026-12-11", 0.98)
    assert first in staging_pg("SELECT batch_hash FROM cjena.ean_alias;")
    # Simulate upgrading staging with an existing reviewed row.
    staging_pg("DROP TABLE cjena.ean_alias_snapshot;")
    with pytest.raises(ValueError, match="stale"):
        publish("2026-12-11", 0.99)
    second = publish("2026-12-12", 0.99)
    assert second in staging_pg("SELECT batch_hash FROM cjena.ean_alias;")
    staging_pg(
        "ALTER TABLE cjena.ean_alias ADD CONSTRAINT force_failure CHECK (confidence < 1);"
    )
    with pytest.raises(RuntimeError, match='violates check constraint "force_failure"'):
        publish("2026-12-13", 1.0)
    for table in ["ean_alias", "ean_alias_snapshot"]:
        assert second in staging_pg(f"SELECT batch_hash FROM cjena.{table};")
    revoked = publish("2026-12-14", empty_score)
    assert 'count = "0"' in staging_pg("SELECT count(*) FROM cjena.ean_alias;")
    assert revoked in staging_pg("SELECT batch_hash FROM cjena.ean_alias_snapshot;")
    assert publish("2026-12-14", empty_score) == revoked
    for day in ("2026-12-13", "2026-12-14"):
        with pytest.raises(ValueError, match="stale"):
            publish(day, 0.98)
    assert 'count = "0"' in staging_pg("SELECT count(*) FROM cjena.ean_alias;")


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
        self.history = []
        self.alias_reads = 0
        self.missing_table = False
        self.no_products = False
        self.no_retailer_product = False
        self.import_after_lookup = None
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.create_function("jsonb_build_array", 4, lambda *args: json.dumps(args))
        self.db.executescript("""
            ATTACH ':memory:' AS cjena;
            ATTACH ':memory:' AS public;
            CREATE TABLE public.chains(id,code);
            INSERT INTO public.chains VALUES(28,'kaufland'),(29,'spar'),(30,'plodine');
            CREATE TABLE public.products(id,ean);
            CREATE TABLE public.chain_products(id,chain_id,product_id,code,name,brand,category,quantity,unit);
            CREATE TABLE cjena.ean_alias(chain,chain_ean,canonical_ean,confidence,retailer_code,retailer_pack,canonical_chain,canonical_code,canonical_pack,snapshot_day);
        """)
        self.db.executemany(
            "INSERT INTO public.products VALUES (?,?)", [(1, SCAN.ean), (2, CARTON.ean)]
        )
        self.db.execute(
            "INSERT INTO cjena.ean_alias VALUES ('kaufland',?,?,0.98,?,?,?,?,?,'2026-12-08')",
            (
                CARTON.ean,
                SCAN.ean,
                CARTON.product_id,
                CARTON.fingerprint(),
                SCAN.chain,
                SCAN.product_id,
                SCAN.fingerprint(),
            ),
        )
        self.db.execute(
            "INSERT INTO public.chain_products VALUES (46,30,1,?,?,?,'HRANA',?,?)",
            (SCAN.product_id, SCAN.name, SCAN.brand, SCAN.quantity, SCAN.unit),
        )
        self.db.executemany(
            "INSERT INTO public.chain_products VALUES (?,?,2,'00400042',?,'Dukat','HRANA','1','KOM')",
            [(42, 28, CARTON.name), (43, 29, CARTON.name)],
        )

    def price(self, cp, amount):
        price = Decimal(amount)
        self.latest_rows.append(_latest_row(cp, unit_price=price, regular=price))

    def exact_price(self, amount):
        listing = self.db.execute(
            "SELECT * FROM public.chain_products WHERE id=42"
        ).fetchone()
        self.cp_rows.append(dict(listing, id=44, product_id=1))
        self.price(44, amount)

    @asynccontextmanager
    async def acquire(self):
        # A new checkout sees committed imports. A repeatable-read checkout
        # keeps the prices it saw when it validated the two listings.
        snapshot = None
        aborted = False

        @asynccontextmanager
        async def transaction(*, isolation=None, readonly=False):
            nonlocal snapshot, aborted
            if isolation == "repeatable_read":
                assert readonly
                snapshot = copy(self)
            try:
                yield
            except asyncpg.PostgresError:
                aborted = False  # rollback of a transaction or savepoint
                raise

        async def fetch(sql, *args):
            nonlocal aborted
            assert not aborted, "query after failed statement without rollback"
            if "FROM public.prices" in sql and snapshot is not None:
                return await snapshot.fetch(sql, *args)
            try:
                rows = await self.fetch(sql, *args)
            except asyncpg.PostgresError:
                aborted = True
                raise
            if "FROM cjena.ean_alias" in sql and snapshot is not None:
                snapshot.alias_reads = self.alias_reads
            if "FROM cjena.ean_alias" in sql and self.import_after_lookup:
                self.db.execute(
                    "UPDATE public.chain_products SET name='changed' WHERE id=?",
                    (self.import_after_lookup,),
                )
                self.latest_rows = [
                    dict(row, eff_price=Decimal("0.79")) for row in self.latest_rows
                ]
                self.history = []
                self.import_after_lookup = None
            return rows

        yield SimpleNamespace(
            transaction=transaction,
            fetch=fetch,
            fetchrow=self.fetchrow,
            fetchval=self.fetchval,
        )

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
            rows = self.db.execute(
                sql,
                (
                    json.dumps(eans),
                    json.dumps(chains) if chains else None,
                    float(threshold),
                ),
            )
            return [
                {
                    k: date.fromisoformat(r[k]) if k == "snapshot_day" else r[k]
                    for k in r.keys()
                }
                for r in rows
            ]
        if "cjena.product_equiv" in sql:
            return []
        if "FROM public.products WHERE id = ANY" in sql:
            # #697: the product-detail path loads products BY ID (the
            # requested side), never the blanket first-product answer the
            # basket harness gives — a reverse retailer-EAN lookup must see
            # exactly the requested product row, like the real DB.
            ids = list(args[0])
            rows = self.db.execute(
                f"SELECT id, ean FROM public.products WHERE id IN ({','.join('?' * len(ids))})",
                ids,
            ).fetchall()
            return [
                dict(
                    r,
                    brand=(SCAN.brand if r["ean"] == SCAN.ean else CARTON.brand),
                    name=(SCAN.name if r["ean"] == SCAN.ean else CARTON.name),
                    quantity=None,
                    unit=None,
                    display_name=None,
                )
                for r in rows
            ]
        if "SELECT id FROM public.chains" in sql:
            return [r for r in self.chain_rows if r["code"] in args[0]]
        if "FROM public.prices" in sql:
            if "anchor_price_date" not in sql:
                return self.history
            assert args[3] is False
            if 42 in args[0] and "current_store_prices" in sql and self.alias_reads:
                assert "s.chain_id = listing.chain_id" in sql
            return [
                r
                for r in self.latest_rows
                if r["chain_product_id"] in args[0]
                and r["store_id"] in args[2]
                and r["price_date"] <= args[1]
            ]
        if "FROM public.products WHERE ean = ANY" in sql and self.no_products:
            return []
        if "FROM public.products WHERE ean = ANY" in sql and CARTON.ean in args[0]:
            if self.no_retailer_product:
                return [self.product]
            return [self.product, dict(self.product, id=2, ean=CARTON.ean)]
        if "FROM public.chain_products" in sql and 2 in args[0]:
            return [
                dict(row)
                for row in self.db.execute(
                    "SELECT * FROM public.chain_products WHERE chain_id=28 AND product_id=2"
                )
            ]
        return await super().fetch(sql, *args)

    async def fetchrow(self, sql, *args):
        if "public.product_info" in sql:
            assert args[0] in (SCAN.ean, CARTON.ean)
            return None
        if "FROM public.products WHERE ean = $1" in sql:
            # #697/#698: _product_detail resolves the requested EAN through
            # the real products table (an alias-only EAN has NO row and must
            # miss the exact lookup before the alias fallback).
            row = self.db.execute(
                "SELECT id, ean FROM public.products WHERE ean=?", (args[0],)
            ).fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "ean": row["ean"],
                "brand": SCAN.brand if row["ean"] == SCAN.ean else CARTON.brand,
                "name": SCAN.name if row["ean"] == SCAN.ean else CARTON.name,
                "quantity": None,
                "unit": None,
            }
        return await super().fetchrow(sql, *args)


@pytest.fixture
def offers(monkeypatch):
    v2 = _load_v2()
    db = Offers()
    monkeypatch.setattr(v2.settings, "v2_ean_aliases", True)
    reader = ReadOnlyDatabase(STAGE)
    monkeypatch.setattr(reader, "_require_pool", lambda: db)
    monkeypatch.setattr(v2, "_v2db", lambda: reader)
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


def test_alias_resolves_without_canonical_product_row(offers):
    # Luna #638: a scanned EAN with no product row of its own still resolves
    # through its reviewed alias — the retailer listing is added and the
    # basket keeps the canonical identity instead of reporting it missing.
    db, get = offers
    db.no_products = True
    basket = asyncio.run(get(eans=SCAN.ean))
    assert basket["unknown_eans"] == []
    store = basket["stores"][0]
    assert store["missing_eans"] == [] and store["complete"]
    item = store["items"][0]
    assert item["ean"] == SCAN.ean and item["price"] == 1.29
    assert item["alias_of"] == SCAN.ean and item["chain_ean"] == CARTON.ean


def test_retailer_barcode_without_product_row_is_priced(offers):
    # Luna #638 r2: the REQUESTED barcode is the retailer (alias chain_ean)
    # and has no product row — the alias still loads and prices under the
    # canonical identity instead of staying unknown/unpriced.
    db, get = offers
    db.no_products = True
    basket = asyncio.run(get(eans=CARTON.ean))
    assert basket["unknown_eans"] == []
    store = basket["stores"][0]
    assert store["missing_eans"] == [] and store["complete"]
    item = store["items"][0]
    assert item["ean"] == SCAN.ean and item["price"] == 1.29
    assert item["alias_of"] == SCAN.ean and item["chain_ean"] == CARTON.ean


def test_retailer_product_row_absent_quotes_canonical_listing(offers):
    # Luna #638 r5: the retailer barcode (alias chain_ean) has NO product row
    # AT ALL. The old INNER JOIN public.products retailer dropped the whole
    # alias, so the item stayed unknown/unpriced even though the reviewed
    # canonical listing exists (the r4 test above masked this: no_products
    # only empties the basket's prod_rows read, not the alias join's products).
    db, get = offers
    db.no_retailer_product = True
    db.db.execute("DELETE FROM public.products WHERE ean=?", (CARTON.ean,))
    db.db.execute("DELETE FROM public.chain_products WHERE id=46")
    # The canonical listing now lives on the retailer's own chain, so the
    # store-chain guard attributes its price to the requested chain's stores.
    db.db.execute(
        "INSERT INTO public.chain_products VALUES (47,28,1,'CANON1','Dukat canon','Dukat','HRANA','1','KOM')"
    )
    db.db.execute(
        "UPDATE cjena.ean_alias SET canonical_chain='kaufland', canonical_code='CANON1',"
        " canonical_pack=? WHERE chain_ean=?",
        (json.dumps(["Dukat canon", "Dukat", "1", "KOM"]), CARTON.ean),
    )
    rows = asyncio.run(_load_v2()._alias_listings([CARTON.ean], None))
    assert [r["id"] for r in rows] == [47]
    db.price(47, "1.19")
    basket = asyncio.run(get(eans=CARTON.ean))
    assert basket["unknown_eans"] == []
    store = basket["stores"][0]
    item = store["items"][0]
    assert item["ean"] == SCAN.ean and item["chain_ean"] == CARTON.ean
    assert item["price"] == 1.19


def test_empty_listings_and_nearby_never_unbind_nearby_ids(offers):
    # Luna #638 r4 finding 2: nearby_ids/nearby are assigned OUTSIDE the
    # `if listing_ids:` block, so a basket with NO priced listings AND no
    # nearby offers (listing_ids empty, nearby_prices empty) must still bind
    # them — no UnboundLocalError at store_rows.extend(nearby[...]).
    db, get = offers
    db.no_products = True
    db.latest_rows = []

    orig_fetch = db.fetch

    async def fetch(sql, *args):
        if "FROM public.chain_products" in sql:
            return []
        return await orig_fetch(sql, *args)

    db.fetch = fetch
    basket = asyncio.run(get(eans=SCAN.ean))
    store = basket["stores"][0]
    assert store["items"][0]["price"] is None  # no listings -> null price, no crash


def test_zero_price_exact_does_not_outrank_alias(offers):
    # Luna #638: with aliases enabled, positive-price filtering covers ALL
    # exact ranking candidates — a zero-price exact offer on a chain that is
    # not competing with the alias must not win over the valid alias.
    db, get = offers
    db.store_rows.append(
        {
            "store_id": 904,
            "chain_code": "spar",
            "store_code": "2204",
            "address": None,
            "store_type": None,
            "town_name": "Đakovo",
        }
    )
    db.cp_rows.append(
        {
            "id": 45,
            "chain_id": 29,
            "product_id": 1,
            "code": "00400042",
            "name": CARTON.name,
            "brand": CARTON.brand,
            "category": "HRANA",
            "quantity": "1",
            "unit": "KOM",
        }
    )
    db.price(45, "0")
    db.latest_rows[-1]["store_id"] = 904
    basket = asyncio.run(get(eans=SCAN.ean, chains=None))
    stores = {s["store_code"]: s for s in basket["stores"]}
    # The spar exact row is zero-priced on a non-competing chain; under the
    # old rules it won the (store, EAN) key at 0.00 and the store looked
    # complete. With positive-price filtering on all alias-enabled exact
    # candidates the zero row drops and the item is simply not carried there.
    assert stores["2204"]["items"][0]["price"] is None
    assert stores["1330"]["items"][0]["price"] == 1.29


@pytest.mark.parametrize("listing_id", [42, 46])
@pytest.mark.parametrize("store_id", [903, 905])
@pytest.mark.parametrize("basket", [True, False])
def test_alias_snapshot_during_import(nearby_offers, listing_id, store_id, basket):
    db, get, _ = nearby_offers
    claim = db.latest_rows[0]
    claim.update(
        store_id=store_id, price_date=date(2026, 12, 10), special_price=Decimal("1.29")
    )
    db.history = [dict(claim, price_date=date(2026, 12, 9))]
    db.import_after_lookup = listing_id
    if basket:
        assert asyncio.run(get(eans=SCAN.ean))["cheapest"]["total"] == 1.29
    else:
        offer = asyncio.run(get("products/" + SCAN.ean))["chains"][0]
        assert offer["min_price"] == 1.29
        assert offer["akcija"]["history_days"] == 1
    assert db.import_after_lookup is None
    assert asyncio.run(get(eans=SCAN.ean))["cheapest"] is None


def test_missing_alias_table_preserves_exact_price(offers):
    db, get = offers
    db.exact_price("1.49")
    db.missing_table = True
    assert asyncio.run(get(eans=SCAN.ean))["cheapest"]["total"] == 1.49


def test_exact_wins_even_when_dearer(offers):
    db, get = offers
    db.exact_price("1.49")
    basket = asyncio.run(get(eans=SCAN.ean))
    item = basket["stores"][0]["items"][0]
    offer = asyncio.run(get("products/" + SCAN.ean))["chains"][0]
    assert item["price"] == offer["min_price"] == offer["avg_price"] == 1.49
    for row in [item, offer]:
        assert row["unit_price_min"] == 1.49
        assert "alias_of" not in row and "chain_ean" not in row


@pytest.fixture
def nearby_offers(offers, monkeypatch):
    db, _ = offers
    v2 = _load_v2()
    monkeypatch.setattr(v2, "NEARBY_STORE_BATCH_SIZE", 1)
    nearby = [
        dict(db.store_rows[0], store_id=i, distance_m=i, nearby=True)
        for i in [904, 905]
    ]
    monkeypatch.setattr(v2, "_nearby_offer_stores", AsyncMock(return_value=nearby))
    return *offers, nearby


@pytest.mark.parametrize("exact_store", [904, 905])
def test_nearby_detail_exact_wins(nearby_offers, exact_store):
    db, get, _ = nearby_offers
    db.latest_rows[0]["store_id"] = 904
    db.exact_price("1.49")
    db.latest_rows[-1]["store_id"] = exact_store
    offer = asyncio.run(get("products/" + SCAN.ean))["chains"][0]
    assert offer["min_price"] == offer["avg_price"] == 1.49
    assert "alias_of" not in offer


def test_nearby_detail_keeps_other_chains_alias(nearby_offers):
    db, get, stores = nearby_offers
    db.chain_rows.append(dict(id=29, code="spar"))
    db.latest_rows[0]["store_id"] = 904
    db.exact_price("1.49")
    db.cp_rows[-1]["chain_id"] = 29
    db.latest_rows[-1]["store_id"] = 905
    stores[1]["chain_code"] = "spar"
    detail = asyncio.run(get("products/" + SCAN.ean, chains="kaufland,spar"))
    offers = {o["chain"]: o for o in detail["chains"]}
    assert offers["kaufland"]["alias_of"] == SCAN.ean
    assert offers["spar"]["min_price"] == 1.49


def test_pre_snapshot_price_is_not_an_alias(offers, monkeypatch):
    db, get = offers
    db.latest_rows[0]["price_date"] = date(2026, 12, 7)
    both = asyncio.run(get(eans=f"{SCAN.ean},{CARTON.ean}"))
    alias, exact = both["stores"][0]["items"]
    assert alias["price"] is None and exact["price"] == 1.29
    monkeypatch.setattr(
        _load_v2(), "_product_price_fallback", AsyncMock(return_value={})
    )
    detail = asyncio.run(get("products/" + SCAN.ean, date="2026-12-07"))
    assert not detail["chains"]


def test_nearby_skips_pre_snapshot_prices(nearby_offers):
    db, get, _ = nearby_offers
    db.latest_rows[0].update(store_id=904, price_date=date(2026, 12, 7))
    db.price(42, "1.39")
    db.latest_rows[-1]["store_id"] = 905
    assert asyncio.run(get("products/" + SCAN.ean))["chains"][0]["min_price"] == 1.39
    basket = asyncio.run(get(eans=SCAN.ean))
    assert basket["cheapest"]["total"] == 1.39
    assert len(basket["stores"]) == 2


@pytest.mark.parametrize("old_store", [903, 904])
def test_both_barcodes_nearby(nearby_offers, old_store):
    db, get, _ = nearby_offers
    db.latest_rows[0].update(store_id=old_store, price_date=date(2026, 12, 7))
    db.price(42, "1.39")
    db.latest_rows[-1]["store_id"] = 905
    both = asyncio.run(get(eans=f"{SCAN.ean},{CARTON.ean}"))
    assert both["cheapest"] is not None
    assert both["cheapest"]["total"] == 2.78
    priced = [s for s in both["stores"] if s["items"][1]["price"] is not None]
    assert [s["items"][0]["price"] for s in priced] == [None, 1.39]
    assert [s["items"][1]["price"] for s in priced] == [1.29, 1.39]


def test_discount_excludes_pre_snapshot_history(offers):
    db, get = offers
    claim = db.latest_rows[0]
    claim.update(
        special_price=Decimal("1.29"),
        regular_price=Decimal("2.29"),
        best_price_30=Decimal("0.39"),
        price_date=date(2026, 12, 10),
    )
    db.history = [
        dict(claim, price_date=date(2026, 12, day), eff_price=Decimal(price))
        for day, price in [(7, "0.39"), (8, "1.59"), (9, "1.69")]
    ]
    offer = asyncio.run(get("products/" + SCAN.ean))["chains"][0]
    flag = offer["akcija"]
    assert flag["verdict"] == "genuine"
    assert flag["best_price_30"] is None
    assert flag["reference_min"] == flag["history_min"] == 1.59
    assert flag["reference"] == "history_min"
    db.history.clear()
    flag = asyncio.run(get("products/" + SCAN.ean))["chains"][0]["akcija"]
    assert flag["verdict"] == "insufficient-history"
    assert flag["reference_min"] is None


@pytest.mark.parametrize("day, expected", [(6, None), (7, 0.39)])
def test_discount_review_boundary(offers, day, expected):
    db, get = offers
    # The claim lags the request. Jan 7 is exactly 30 days after review.
    db.latest_rows[0].update(
        price_date=date(2027, 1, day),
        special_price=Decimal("1.29"),
        regular_price=Decimal("2.29"),
        best_price_30=Decimal("0.39"),
    )
    # A newer branch's full window cannot stand in for the claim's short one.
    db.store_rows.append(dict(db.store_rows[0], store_id=904, store_code="1331"))
    db.price(42, "2.29")
    db.latest_rows[-1].update(
        store_id=904, price_date=date(2027, 1, 8), best_price_30=Decimal("0.49")
    )
    offer = asyncio.run(get("products/" + SCAN.ean, date="2027-01-08"))["chains"][0]
    assert offer["akcija"]["best_price_30"] == expected


@pytest.mark.parametrize("amount", ["0", "-1"])
def test_flag_off_preserves_exact_basket(offers, monkeypatch, amount):
    db, get = offers
    monkeypatch.setattr(_load_v2().settings, "v2_ean_aliases", False)
    db.latest_rows.clear()
    db.price(42, amount)
    store = asyncio.run(get(eans=CARTON.ean))["stores"][0]
    assert store["complete"] and store["total"] == float(amount)


def test_both_barcodes_requested(offers):
    db, get = offers
    result = asyncio.run(get(eans=f"{SCAN.ean},{CARTON.ean}"))
    alias, exact = result["stores"][0]["items"]
    assert alias["chain_ean"] == exact["ean"] == CARTON.ean
    assert "alias_of" not in exact and db.alias_reads == 1


@pytest.mark.parametrize(
    "condition", ["disabled", "absent", "low", "unpriced", "undated"]
)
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
    if condition == "undated":
        db.db.execute("UPDATE cjena.ean_alias SET snapshot_day=NULL")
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
    # Luna #638 r2: the retailer barcode resolves too — the alias loads via
    # its chain_ean so a requested barcode with no product row still prices.
    assert [r["id"] for r in asyncio.run(lookup([CARTON.ean], None))] == [42]
    assert [r["id"] for r in asyncio.run(lookup([SCAN.ean], None))] == [42]


def test_reviewed_listing_only(offers):
    db, get = offers
    db.db.execute(
        "INSERT INTO public.chain_products VALUES (45,28,2,'other',?,'Dukat','HRANA','1','KOM')",
        (PET.name,),
    )
    db.price(45, "0.79")
    basket = asyncio.run(get(eans=SCAN.ean))
    assert basket["cheapest"]["total"] == 1.29
    assert asyncio.run(get("products/" + SCAN.ean))["chains"][0]["min_price"] == 1.29
    both = asyncio.run(get(eans=f"{SCAN.ean},{CARTON.ean}"))
    alias, exact = both["stores"][0]["items"]
    assert alias["price"] == alias["unit_price_min"] == 1.29
    assert exact["price"] == exact["unit_price_min"] == 0.79


@pytest.mark.parametrize("column", ["code", "name", "brand", "unit", "quantity"])
@pytest.mark.parametrize("listing_id", [42, 46])
def test_reviewed_pack_drift(offers, column, listing_id):
    db, get = offers
    db.db.execute(
        f"UPDATE public.chain_products SET {column}='changed' WHERE id=?", (listing_id,)
    )
    assert asyncio.run(get(eans=SCAN.ean))["cheapest"] is None
    assert not asyncio.run(_load_v2()._alias_listings([SCAN.ean], None))


@pytest.mark.parametrize("listing", [CARTON, SCAN])
def test_conflicting_brand_anywhere(tmp_path, listing):
    conflict = replace(listing, chain="boso", brand="Another", ean="0" + listing.ean)
    archive(tmp_path, CARTON, SCAN, conflict)
    assert job.candidates(tmp_path, "kaufland")[0] == []


@pytest.mark.parametrize("amount", ["0", "-1"])
def test_positive_before_ranking(offers, amount):
    db, get = offers
    db.exact_price(amount)
    basket = asyncio.run(get(eans=SCAN.ean))
    assert basket["cheapest"]["total"] == 1.29
    assert basket["stores"][0]["items"][0]["chain_ean"] == CARTON.ean
    db.latest_rows.pop(0)
    assert asyncio.run(get(eans=SCAN.ean))["ranking"] == []


def test_coverage_outside_prefixes(tmp_path):
    own = replace(
        CARTON,
        ean="4008455474311",
        name="Dr.Beckmann Miris za rublje Spring 250ml",
        brand="Dr.Beckmann",
        quantity="0.250",
    )
    other = replace(
        SCAN,
        ean="4008455076317",
        name="SPRING MIRIS ZA RUBLJE",
        brand="DR BECKMANN",
        quantity="250 ml",
    )
    archive(
        tmp_path,
        own,
        other,
        CARTON,
        replace(CARTON, chain="spar", ean="0" + CARTON.ean),
    )
    pairs, counts = job.candidates(tmp_path, "kaufland")
    assert pairs == [job.Pair(own, other)]
    assert counts["no_exact_ean"] == counts["medium"] == 1
    assert counts["rows"] == 2 and counts["high"] == 0
    for conflict in (
        replace(other, name=other.name + " LIGHT"),
        replace(other, name=other.name + " PET"),
        replace(other, quantity="250 g"),
        replace(other, quantity="500 ml"),
    ):
        archive(tmp_path, conflict)
        assert not job.candidates(tmp_path, "kaufland")[0]


@pytest.mark.parametrize(
    "damage", ["undated", "older", "roster", "missing", "partial", "changed"]
)
def test_snapshot_guard(monkeypatch, complete_day, damage):
    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    votes = {PAIR.key: 0.99}
    packet = job.packet([PAIR], votes, job.snapshot(complete_day))
    packet["review"][0]["approved"] = True
    if damage == "undated":
        complete_day = complete_day.rename(complete_day.with_name("latest"))
    elif damage == "older":
        complete_day = complete_day.rename(complete_day.with_name("2026-12-14"))
    elif damage == "roster":
        monkeypatch.setitem(job.daily.EXPECTED, "spar", (1, 1, 1))
    elif damage == "missing":
        (complete_day / "plodine" / "prices.csv").unlink()
    elif damage == "partial":
        archive(complete_day, SCAN)
    else:
        archive(complete_day, SCAN, PET, replace(LARGE, product_id="new"))
    with pytest.raises(ValueError):
        asyncio.run(job.publish(STAGE, "kaufland", complete_day, votes, packet))
    connect.assert_not_awaited()


def test_title_support_never_overrides_brand_or_pack(tmp_path):
    secondary = replace(SCAN, brand="", chain="boso")
    archive(tmp_path, CARTON, SCAN, secondary)
    assert job.candidates(tmp_path, "kaufland")[0] == [PAIR]
    for conflict in [
        replace(secondary, name=PET.name),
        replace(secondary, brand="Another"),
        replace(secondary, name="No brand 2 L", quantity="2 L"),
    ]:
        archive(tmp_path, conflict)
        assert not job.candidates(tmp_path, "kaufland")[0]


def test_preview_bands_and_samples(tmp_path, monkeypatch, capsys):
    rice = replace(
        CARTON,
        ean="8001420010114",
        name="Riso Gallo riža arborio 500 g",
        brand="Riso Gallo",
        quantity="0.500",
    )
    other = replace(
        SCAN,
        ean="8001420002140",
        name="RIŽA ARBORIO 500g GALLO",
        brand="RISO GALLO",
        quantity="0.50 kg",
    )
    archive(
        tmp_path,
        rice,
        other,
        CARTON,
        SCAN,
        replace(SCAN, chain="boso", brand="Another"),
    )
    monkeypatch.setattr(sys, "argv", ["ean_alias", str(tmp_path), "--samples", "20"])
    job.main()
    counts, matched, blocked = map(json.loads, capsys.readouterr().out.splitlines())
    assert counts["candidates"] == counts["medium"] == counts["blocked"] == 1
    assert matched["band"] == "medium" and not matched["blocked"]
    assert matched["retailer"]["ean"] == rice.ean
    assert blocked["band"] == "high" and blocked["blocked"]
    assert blocked["canonical"]["ean"] == SCAN.ean


def test_alias_savepoint_failure_leaves_snapshot_usable(v2_dsn):
    # Luna #638 r3: with aliases enabled the basket runs inside a
    # repeatable-read snapshot. A failing alias lookup (undefined table) is
    # rolled back to a SAVEPOINT (recoverable=True), so the OUTER snapshot must
    # stay usable for the exact-price fallback — it must NOT be left aborted.
    # Measured against the real ReadOnlyDatabase pool, not the in-memory shim.
    async def scenario():
        db = ReadOnlyDatabase(v2_dsn)
        await db.connect()
        try:
            async with db.repeatable_read():
                try:
                    await db.fetch(
                        "SELECT * FROM cjena.ean_alias_missing_xyz",
                        recoverable=True,
                    )
                except Exception:
                    pass  # the alias lookup is optional; exact prices follow
                rows = await db.fetch("SELECT id FROM public.products LIMIT 1")
                # If the savepoint rollback had aborted the outer snapshot this
                # fetch would raise InFailedSqlTransaction; returning a list is
                # the proof the snapshot survived.
                assert isinstance(rows, list)
        finally:
            await db.close()

    asyncio.run(scenario())


def test_product_detail_retailer_ean_reverse_lookup(offers):
    # #697: the REQUESTED barcode is the retailer's (the alias chain_ean)
    # and BOTH product rows exist. The alias row carries the CANONICAL
    # product id while only the retailer product was loaded — the
    # town-scoped assembly must key the alias by the requested side
    # instead of raising KeyError on the canonical id.
    db, get = offers
    product = asyncio.run(get("products/" + CARTON.ean))
    assert product["ean"] == CARTON.ean
    offer = product["chains"][0]
    assert offer["code"] == "00400042" and offer["min_price"] == 1.29
    # Without town scope the alias listing must still attach to the
    # requested product (it used to be detached: the alias carried the
    # foreign/NULL product id and no prices were assembled).
    plain = asyncio.run(get("products/" + CARTON.ean, town=None, chains=None))
    assert plain["ean"] == CARTON.ean
    assert plain["chains"][0]["min_price"] == 1.29


def test_alias_only_ean_product_detail(offers):
    # #698: the canonical EAN has NO products row — the basket already
    # prices it through the reviewed alias. Product detail must resolve
    # the alias BEFORE the exact-product 404, and keep the 404 for EANs
    # with no reviewed alias at all.
    db, get = offers
    db.db.execute("DELETE FROM public.products WHERE ean=?", (SCAN.ean,))
    db.no_products = True
    product = asyncio.run(get("products/" + SCAN.ean))
    assert product["ean"] == SCAN.ean
    offer = product["chains"][0]
    assert offer["min_price"] == 1.29
    assert offer["alias_of"] == SCAN.ean and offer["chain_ean"] == CARTON.ean

    async def status_of(ean_str):
        import httpx as _httpx

        from fastapi import FastAPI as _FastAPI

        v2 = _load_v2()
        app = _FastAPI()
        app.include_router(v2.router, prefix="/v2")
        async with _httpx.AsyncClient(
            transport=_httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                f"/v2/products/{ean_str}/", params={"town": "djakovo"}
            )
        return response.status_code

    # A genuinely unknown EAN (no products row, no reviewed alias) still 404s.
    assert asyncio.run(status_of("5901234123457")) == 404


def test_one_pool_connection_per_request_with_aliases(offers, monkeypatch):
    # #693/#699: ONE request = ONE pool acquisition = ONE snapshot. The
    # basket used to acquire an outer repeatable_read PLUS the nested
    # _alias_snapshot (and a third with SCAN_ALIAS=1); product detail ran
    # pack/topology reads on a SECOND connection after the alias snapshot
    # exited, so an import committing between reads could mix two
    # snapshots within one request. Counting pool acquisitions is the
    # deterministic proof: one acquire per request means every read
    # (prices, aliases, history, packs, topology) shares one snapshot.
    db, get = offers
    acquires = []
    orig_acquire = db.acquire

    @asynccontextmanager
    async def counted_acquire():
        acquires.append(1)
        async with orig_acquire() as conn:
            yield conn

    monkeypatch.setattr(db, "acquire", counted_acquire)
    asyncio.run(get(eans=SCAN.ean))
    assert acquires == [1], f"basket acquired {len(acquires)} pool connections"
    acquires.clear()
    asyncio.run(get("products/" + SCAN.ean))
    assert acquires == [1], f"product detail acquired {len(acquires)} pool connections"
    acquires.clear()
    monkeypatch.setenv("SCAN_ALIAS", "1")
    asyncio.run(get(eans=SCAN.ean))
    assert acquires == [1], f"scan basket acquired {len(acquires)} pool connections"


# Published price-list rows copied verbatim from the 2026-12-15 archive: the
# barcode 3850354000501 (Dukat 1 L) as every chain titles it.
REAL = [
    (
        "boso",
        "3850354000501",
        "DUKAT",
        "SVJEŽ DUKAT 1 L MLIJE.3,2%MM",
        "1000 ML",
        "KOM",
        "800800",
    ),
    (
        "branka",
        "3850354000501",
        "",
        "MLIJEKO SVJEŽE LURA 1/1 3.2%",
        "1.000 L",
        "KOM",
        "605/125",
    ),
    (
        "bure",
        "3850354000501",
        "",
        "MLIJ.SV.3,2% 1 L DUKAT LOT:23122026",
        "",
        "KOM",
        "3850354000501",
    ),
    (
        "dukat",
        "3850354000501",
        "DUKAT",
        "DUKAT SVJEŽE MLIJEKO 1L KARTON",
        "1.000 L",
        "L",
        "000000000000010120",
    ),
    (
        "konzum",
        "3850354000501",
        "DUKAT",
        "MLIJEKO SVJEŽE 3.2% 1L PURE DUKAT",
        "1.00 l",
        "ko",
        "02230137",
    ),
    (
        "ktc",
        "3850354000501",
        "DUKAT D.D. ZAGREB",
        "SVJEŽE MLIJEKO 3,2% 1/1 DUKAT",
        "1.00",
        "L",
        "04042",
    ),
    (
        "lorenco",
        "3850354000501",
        "",
        "SVJEŽE MLIJEKO DUKAT 3,2% 1/1",
        "",
        "KOM",
        "3850354000501",
    ),
    (
        "ntl",
        "3850354000501",
        "DUKAT MLJEČNA INDUSTRIJA DIONIČKO DRUŠTV",
        "MLIJEKO SVJEŽE 3,2 mm 1L BRIK DUKAT",
        "1",
        "l",
        "162501",
    ),
    (
        "plodine",
        "3850354000501",
        "DUKAT",
        "SVJEZE MLIJEKO 3,2% 1 L TB DUKAT",
        "1 L",
        "KOM",
        "021762",
    ),
    (
        "studenac",
        "3850354000501",
        "DUKAT UKUPNO BEZ GAUDE",
        "MLIJEKO SVJEŽE DUKAT3,2% 1L",
        "",
        "kom",
        "9",
    ),
    (
        "trgovina-krk",
        "3850354000501",
        "DUKAT - mliječno",
        "MLIJEKO SVJEŽE 3,2%MM 1L LURA",
        "1",
        "l",
        "7",
    ),
    (
        "vrutak",
        "3850354000501",
        "DUKAT",
        "N-MLIJEKO DUKAT 1.00L 3.2%MM SVJEŽE -12/1- 120",
        "1 L",
        "KOM",
        "8",
    ),
    (
        "kaufland",
        "3858883520002",
        "Dukat",
        "Dukat svježe mlijeko 3,2% mm 1L tetrapak",
        "1",
        "KOM",
        "00400042",
    ),
    (
        "stridon",
        "3858883520002",
        "DUKAT",
        "MLIJEKO SVJEŽE 3.2%MM 1 L DUKAT",
        "1 L",
        "kom",
        "5",
    ),
]


def real_rows(*extra):
    rows = [job.Listing(*r[:1], *r[1:]) for r in REAL]
    return [*rows, *extra]


def test_real_archive_dukat_pair_is_a_candidate(tmp_path):
    """Seen at head: candidates=4, blocked=125 on the real day, Dukat excluded."""
    archive(tmp_path, *real_rows())
    pairs, counts = job.candidates(tmp_path, "kaufland")
    assert [(p.retailer.ean, p.canonical.ean) for p in pairs] == [
        (CARTON.ean, SCAN.ean)
    ]
    assert counts["blocked"] == 0


@pytest.mark.parametrize(
    "conflict",
    [
        (
            "spar",
            "3850354000501",
            "Dukat",
            "Dukat svježe mlijeko 3,2% mm 1,5 l PET",
            "1.5 L",
            "KOM",
            "1",
        ),
        (
            "spar",
            "3850354000501",
            "DUKAT",
            "SVJEZE MLIJEKO 2,8% 1 L DUKAT",
            "1 L",
            "KOM",
            "1",
        ),
        (
            "spar",
            "3850354000501",
            "DUKAT",
            "SVJEZE MLIJEKO 3,2% 1 L PET DUKAT",
            "1 L",
            "KOM",
            "1",
        ),
        (
            "spar",
            "3850354000501",
            "Zdenka",
            "SVJEZE MLIJEKO 3,2% 1 L",
            "1 L",
            "KOM",
            "1",
        ),
    ],
)
def test_real_archive_conflicting_occurrence_still_blocks(tmp_path, conflict):
    archive(tmp_path, *real_rows(job.Listing(*conflict)))
    assert job.candidates(tmp_path, "kaufland")[0] == []


@pytest.mark.parametrize("pad", ["0" * 2, "0" * 3])
def test_non_gtin_lengths_never_form_or_pass_a_pair(tmp_path, pad):
    # 15 digits (a GTIN-14 padded again) and a 9 digit code are not GTINs.
    long_scan = replace(SCAN, ean=pad + SCAN.ean)
    archive(tmp_path, CARTON, long_scan)
    assert job.candidates(tmp_path, "kaufland")[0] == []
    # a malformed occurrence of an otherwise good pair's barcode blocks it
    archive(tmp_path, CARTON, SCAN, replace(SCAN, chain="spar", ean=pad + SCAN.ean))
    assert job.candidates(tmp_path, "kaufland")[0] == []


def test_strict_ean_lengths():
    # check digit validates for the 9 digit zero-stripped form of a GTIN-8
    assert job.strict_ean("12345670") == "12345670"
    assert job.strict_ean("012345670") is None
    assert job.strict_ean(SCAN.ean) == SCAN.ean
    assert job.strict_ean("0" + SCAN.ean) == SCAN.ean  # GTIN-14 form
    assert job.strict_ean("00" + SCAN.ean) is None


def test_conflicting_alias_candidates_are_all_dropped(tmp_path):
    # two distinct canonical barcodes for one retailer code, and a chain
    second = replace(
        SCAN,
        chain="spar",
        ean="3850354000518",
        name=SCAN.name.replace("TB", "TETRAPAK"),
    )
    archive(tmp_path, CARTON, SCAN, second)
    assert job.candidates(tmp_path, "kaufland")[0] == []
    # a canonical barcode that is itself another retailer code is chained
    chained = replace(SCAN, chain="kaufland", ean="3858883520019", product_id="x")
    archive(tmp_path, CARTON, chained, SCAN)
    assert job.candidates(tmp_path, "kaufland")[0] == []


def _reverse_alias_only(db):
    """The scanned retailer barcode has NO products row; only the reviewed
    canonical listing (Plodine, quantity text "1 L") exists."""
    db.no_retailer_product = True
    db.db.execute("DELETE FROM public.products WHERE ean=?", (CARTON.ean,))
    db.db.execute("DELETE FROM public.chain_products WHERE product_id=2")
    db.db.execute(
        "UPDATE cjena.ean_alias SET chain='plodine' WHERE chain_ean=?", (CARTON.ean,)
    )


def test_reverse_alias_only_detail_keeps_scan_identity(offers):
    # Nano #638 round 2 / #697 + #698: scanning the RETAILER code that has no
    # products row must answer for that code (not the canonical EAN) and must
    # not 500 on the listing's text quantity ("1 L").
    db, get = offers
    _reverse_alias_only(db)
    product = asyncio.run(get("products/" + CARTON.ean, chains="plodine"))
    assert product["ean"] == CARTON.ean
    assert product["quantity"] in (None, 1.0)
    # the forward direction keeps answering with the canonical barcode
    assert asyncio.run(get("products/" + SCAN.ean, chains="plodine"))["ean"] == SCAN.ean


def test_exact_listing_is_not_relabelled_or_date_floored_by_its_own_alias(
    offers, monkeypatch
):
    # Nano #638 round 2: scanning the retailer's own barcode loads cp 42 as an
    # EXACT listing AND as the alias quote for the same product. The duplicate
    # id used to label the exact offer alias_of and drop its pre-snapshot price.
    db, get = offers
    db.latest_rows[0]["price_date"] = date(2026, 12, 7)
    monkeypatch.setattr(
        _load_v2(), "_product_price_fallback", AsyncMock(return_value={})
    )
    detail = asyncio.run(get("products/" + CARTON.ean, date="2026-12-07"))
    (offer,) = detail["chains"]
    assert offer["min_price"] == 1.29
    assert "alias_of" not in offer and "chain_ean" not in offer


def test_nearby_and_national_fallback_include_reviewed_aliases(monkeypatch):
    # Nano #638 round 2: the product-only nearby/national fallback only knew
    # the exact product's listings, so a scan priced only through its alias in
    # a nearby town showed no fallback at all. Measured against real
    # PostgreSQL in the job notes; here the contract: alias listing ids join
    # the candidate listings, carry their snapshot-day floor, and label the
    # offer they source.
    v2 = _load_v2()
    seen = []
    quoted = dict(
        id=42, snapshot_day=date(2026, 12, 8), alias_of=SCAN.ean, chain_ean=CARTON.ean
    )

    class Capture:
        async def fetch(self, sql, *args):
            return [{"id": 46}]

        async def fetchrow(self, sql, *args):
            seen.append((sql, args))
            if "earth_box" in sql:
                return dict(
                    product_id=1,
                    listing_id=42,
                    chain="kaufland",
                    city=None,
                    address=None,
                    price=Decimal("1.29"),
                    price_date=date(2026, 12, 10),
                    distance_m=0.0,
                )
            if "national" in sql:
                return dict(
                    min=Decimal("1.29"), min_id=-42, max=Decimal("1.29"), max_id=-42
                )
            return dict(lat=45.3, lon=18.4)

    monkeypatch.setattr(v2, "_v2db", lambda: Capture())
    monkeypatch.setattr(
        v2, "_resolve_town", AsyncMock(return_value={"lat": 45.3, "lon": 18.4})
    )
    monkeypatch.setattr(v2, "_chain_id_to_code", AsyncMock(return_value={}))
    result = asyncio.run(
        v2._product_price_fallback(
            1, "djakovo", date(2026, 12, 20), None, 20.0, False, ean_aliases=[quoted]
        )
    )
    nearby, national = (a for sql, a in seen if "earth_box" in sql or "national" in sql)
    assert (
        nearby[0] == [46, 42] and nearby[6] == [42] and nearby[7] == [date(2026, 12, 8)]
    )
    assert national[0] == [46, 42] and national[4] == [42]
    assert result["nearby_offer"]["alias_of"] == SCAN.ean
    assert result["nearby_offer"]["chain_ean"] == CARTON.ean
    assert result["national_price_range"]["min_chain_ean"] == CARTON.ean


def test_postgres_rejects_conflicting_and_chained_aliases(staging_pg, complete_day):
    pairs, version = job.reviewed_inputs(complete_day, "kaufland")
    votes = {pair.key: 0.99 for pair in pairs}
    packet = job.packet(pairs, votes, version, chain="kaufland")
    packet["review"][0]["approved"] = True
    asyncio.run(job.publish(STAGE, "kaufland", complete_day, votes, packet))

    def insert(chain, chain_ean, canonical_ean):
        staging_pg(
            "INSERT INTO cjena.ean_alias (chain, chain_ean, canonical_ean, method,"
            f" confidence) VALUES ('{chain}', '{chain_ean}', '{canonical_ean}', 'x', 1);"
        )

    # one retailer code, two canonical barcodes (in another chain)
    with pytest.raises(subprocess.CalledProcessError):
        insert("spar", CARTON.ean, "4008455076317")
    # chained: the canonical barcode is itself a retailer code
    with pytest.raises(subprocess.CalledProcessError):
        insert("spar", SCAN.ean, "4008455076317")
    # chained the other way: a retailer code that is already canonical
    with pytest.raises(subprocess.CalledProcessError):
        insert("spar", "4008455076317", CARTON.ean)
    # the same mapping from a second chain is consistent
    insert("spar", CARTON.ean, SCAN.ean)


@pytest.mark.parametrize(
    "extra",
    [
        ("spar", "3858883520002", "4008455076317"),
        ("spar", "3850354000501", "4008455076317"),
        ("spar", "4008455076317", "3858883520002"),
    ],
)
def test_reader_never_serves_conflicting_or_chained_rows(offers, extra):
    db, get = offers
    db.db.execute(
        "INSERT INTO cjena.ean_alias VALUES (?,?,?,0.98,'c',?,?,'c',?,'2026-12-08')",
        (*extra[:1], extra[1], extra[2], "[]", "plodine", "[]"),
    )
    assert asyncio.run(_load_v2()._alias_listings([SCAN.ean, CARTON.ean], None)) == []


def test_snapshot_survives_any_failed_read_and_shares_across_child_tasks(v2_dsn):
    # Nano #638 round 2 (#693/#699): inside the pinned snapshot an optional
    # read that fails WITHOUT being marked recoverable (fetchrow / fetchval, or
    # any caller that merely catches the error) must not abort the snapshot,
    # and child tasks (gather / TaskGroup copy the context) must not drive the
    # one connection concurrently ("another operation is in progress").
    async def scenario():
        db = ReadOnlyDatabase(v2_dsn)
        await db.connect()
        try:
            async with db.repeatable_read():
                for call in (db.fetch, db.fetchrow, db.fetchval):
                    with pytest.raises(asyncpg.PostgresError):
                        await call("SELECT * FROM cjena.ean_alias_missing_xyz")
                    assert await db.fetchval("SELECT 1") == 1

                async def run_one(n):
                    row = await db.fetchrow("SELECT $1::int AS n", n)
                    assert row is not None
                    return row["n"]

                got = await asyncio.gather(*(run_one(n) for n in range(8)))
                assert got == list(range(8))
                # every task sees the one pinned transaction
                pids = await asyncio.gather(
                    *(db.fetchval("SELECT pg_backend_pid()") for _ in range(4))
                )
                assert len(set(pids)) == 1
        finally:
            await db.close()

    asyncio.run(scenario())
