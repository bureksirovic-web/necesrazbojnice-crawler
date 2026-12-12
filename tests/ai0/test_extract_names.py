"""Tests for scripts/ai0/extract_names.py (issue #329, AI-0 extract).

Uses a scratch Postgres database (peer auth as the current user) created and
dropped per test session. The extractor itself only runs SELECT statements.
"""

import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path

import asyncpg
import pytest

REPO = Path(__file__).resolve().parents[2]
MODULE_PATH = REPO / "scripts" / "ai0" / "extract_names.py"

ADMIN_DSN = os.getenv("AI0_TEST_ADMIN_DSN", "postgresql:///postgres")


def _load_module():
    spec = importlib.util.spec_from_file_location("extract_names", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def module():
    return _load_module()


@pytest.fixture(scope="module")
def scratch_dsn():
    """A scratch database with the minimal schema and fixture rows."""
    dsn = f"{ADMIN_DSN.rsplit('/', 1)[0]}/ai0_test_329_{os.getpid()}"
    admin = asyncio.run(_setup(dsn))
    yield admin
    asyncio.run(_teardown(dsn))


async def _setup(dsn: str) -> str:
    conn = await asyncpg.connect(ADMIN_DSN)
    await conn.execute(f"DROP DATABASE IF EXISTS {dsn.rsplit('/', 1)[1]}")
    await conn.execute(f"CREATE DATABASE {dsn.rsplit('/', 1)[1]}")
    await conn.close()

    db = await asyncpg.connect(dsn)
    await db.execute(
        """
        CREATE TABLE chains (
            id SERIAL PRIMARY KEY,
            code VARCHAR(50) UNIQUE NOT NULL
        );
        CREATE TABLE stores (
            id SERIAL PRIMARY KEY,
            chain_id INTEGER NOT NULL,
            code VARCHAR(100) NOT NULL,
            address VARCHAR(255),
            city VARCHAR(100)
        );
        CREATE TABLE products (
            id SERIAL PRIMARY KEY,
            ean VARCHAR(50) UNIQUE,
            brand VARCHAR(255),
            name VARCHAR(255),
            quantity DECIMAL(10, 3),
            unit VARCHAR(10)
        );
        CREATE TABLE chain_products (
            id SERIAL PRIMARY KEY,
            chain_id INTEGER NOT NULL,
            product_id INTEGER,
            code VARCHAR(100) NOT NULL,
            brand VARCHAR(255),
            name VARCHAR(255) NOT NULL,
            category VARCHAR(255),
            unit VARCHAR(50),
            quantity VARCHAR(50)
        );
        """
    )
    await db.execute(
        """
        INSERT INTO chains (code) VALUES ('konzum'), ('spar'), ('lidl');
        INSERT INTO products (ean, brand, name, quantity, unit) VALUES
            ('3850102030405', 'Domaća čokolada', 'Čokolino čokoladni napitak', 0.350, 'kg'),
            ('3123456789012', 'Šperl', 'Voda Šperl', 0.250, 'L'),
            ('3850001234567', 'Cedevita', 'Cedevita citrus', 0.500, 'L');
        INSERT INTO chain_products
            (chain_id, product_id, code, brand, name, category, unit, quantity) VALUES
            -- duplicate raw name inside konzum; second row has no product (NULL ean)
            ((SELECT id FROM chains WHERE code = 'konzum'),
             (SELECT id FROM products WHERE ean = '3850102030405'),
             'K1', NULL, 'Dječji čokolino 35g', 'Napitci', 'kom', '35g'),
            ((SELECT id FROM chains WHERE code = 'konzum'),
             NULL, 'K2', 'Privatna etiketa', 'Dječji čokolino 35g', NULL, NULL, NULL),
            -- same raw name in another chain -> its own row
            ((SELECT id FROM chains WHERE code = 'spar'),
             (SELECT id FROM products WHERE ean = '3123456789012'),
             'S1', 'Šperl', 'Dječji čokolino 35g', 'Napitci', 'kom', '35g'),
            ((SELECT id FROM chains WHERE code = 'lidl'),
             (SELECT id FROM products WHERE ean = '3850001234567'),
             'L1', 'Cedevita', 'Čokolino obiteljsko 500g', 'Napitci', 'kom', '500g'),
            -- NULL ean row with a distinct name
            ((SELECT id FROM chains WHERE code = 'spar'),
             NULL, 'S2', NULL, 'Šperl klasik 10cl', NULL, 'kom', NULL);
        INSERT INTO stores (chain_id, code, address, city) VALUES
            ((SELECT id FROM chains WHERE code = 'konzum'), 'Z-01', 'Ilica 217', 'Zagreb'),
            ((SELECT id FROM chains WHERE code = 'konzum'), 'Z-01', 'Ilica 217', 'Zagreb'),
            ((SELECT id FROM chains WHERE code = 'spar'), 'S-12', 'Trg Republike 5', 'Osijek'),
            ((SELECT id FROM chains WHERE code = 'lidl'), 'L-3', 'Vukovarska 234', 'Zagreb');
        """
    )
    await db.close()
    return dsn


async def _teardown(dsn: str) -> None:
    conn = await asyncpg.connect(ADMIN_DSN)
    await conn.execute(f"DROP DATABASE IF EXISTS {dsn.rsplit('/', 1)[1]}")
    await conn.close()


def _read_jsonl(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _run_extract(dsn: str, module, *out_paths: Path) -> None:
    """Connect, extract to every path, close — all in one event loop."""

    async def go():
        conn = await asyncpg.connect(dsn)
        try:
            for path in out_paths:
                await module.extract(conn, path)
        finally:
            await conn.close()

    asyncio.run(go())


@pytest.fixture
def out(tmp_path, scratch_dsn, module):
    """Run extract() once and return (products_path, stores_path, rows)."""
    products_path = tmp_path / "names.jsonl"
    _run_extract(scratch_dsn, module, products_path)
    stores_path = products_path.with_name(
        products_path.stem + ".stores" + products_path.suffix
    )
    return products_path, stores_path, _read_jsonl(products_path)


def test_one_row_per_chain_raw_name_with_dedup(out):
    _, _, rows = out
    keys = [(r["chain"], r["raw_name"]) for r in rows]
    assert sorted(keys) == [
        ("konzum", "Dječji čokolino 35g"),
        ("lidl", "Čokolino obiteljsko 500g"),
        ("spar", "Dječji čokolino 35g"),
        ("spar", "Šperl klasik 10cl"),
    ]
    by_key = {(r["chain"], r["raw_name"]): r for r in rows}
    # Duplicate within konzum collapsed to the row carrying the EAN (lowest id).
    assert by_key[("konzum", "Dječji čokolino 35g")]["ean"] == "3850102030405"
    assert by_key[("konzum", "Dječji čokolino 35g")]["unit"] == "kom"
    assert by_key[("konzum", "Dječji čokolino 35g")]["quantity"] == "35g"
    assert by_key[("konzum", "Dječji čokolino 35g")]["category"] == "Napitci"
    # Cross-chain duplicate is a separate row with its own EAN.
    assert by_key[("spar", "Dječji čokolino 35g")]["ean"] == "3123456789012"
    # NULL ean is preserved as null, not dropped.
    assert by_key[("spar", "Šperl klasik 10cl")]["ean"] is None
    # Row fields present.
    for row in rows:
        assert set(row) == {
            "chain",
            "raw_name",
            "ean",
            "unit",
            "quantity",
            "brand",
            "category",
            "source_row_hash",
            "key",
        }


def test_diacritics_survive_utf8(out, tmp_path):
    products_path, stores_path, rows = out
    raw = products_path.read_bytes()
    # ensure_ascii=False: raw UTF-8 letters, no \uXXXX escapes.
    assert b"\\u" not in raw
    assert "Dječji čokolino 35g".encode("utf-8") in raw
    assert "Čokolino obiteljsko 500g".encode("utf-8") in raw
    assert "Šperl klasik 10cl".encode("utf-8") in raw
    store_raw = stores_path.read_bytes()
    assert b"\\u" not in store_raw


def test_row_key_is_sha256_of_chain_and_name(module):
    expected = hashlib.sha256(
        "konzum|Dječji čokolino 35g".encode("utf-8")
    ).hexdigest()
    assert module.row_key("Dječji čokolino 35g", "konzum") == expected


def test_work_key_follows_amendment_b24(module, out):
    _, _, rows = out
    by_key = {(r["chain"], r["raw_name"]): r for r in rows}
    row = by_key[("konzum", "Dječji čokolino 35g")]
    # key = sha256(chain|ean|raw_name|quantity|unit|source_row_hash|
    #              prompt_version|validator_version|model_id)
    parts = [
        "konzum",
        "3850102030405",
        "Dječji čokolino 35g",
        "35g",
        "kom",
        row["source_row_hash"],
        module.PROMPT_VERSION,
        module.VALIDATOR_VERSION,
        module.MODEL_ID,
    ]
    assert row["key"] == hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    # A change in any component invalidates (changes) the key.
    base = row["key"]
    for i, value in enumerate(["spar", "3123456789012", "x", "500g", "L", "h" * 64,
                               module.PROMPT_VERSION + "-2",
                               module.VALIDATOR_VERSION + "-2",
                               module.MODEL_ID + "-x"]):
        parts[i] = value
        assert (
            hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest() != base
        ), f"component {i} did not change the key"


def test_extract_is_idempotent(tmp_path, scratch_dsn, module):
    first = tmp_path / "a" / "names.jsonl"
    first.parent.mkdir()
    second = tmp_path / "b" / "names.jsonl"
    second.parent.mkdir()
    _run_extract(scratch_dsn, module, first, second)
    assert first.read_bytes() == second.read_bytes()
    first_rows = _read_jsonl(first)
    second_rows = _read_jsonl(second)
    assert [r["key"] for r in first_rows] == [r["key"] for r in second_rows]
    # Keys are stable across runs.
    assert len({r["key"] for r in first_rows}) == len(first_rows)


def test_store_queue(out):
    _, stores_path, _ = out
    assert stores_path.exists()
    stores = _read_jsonl(stores_path)
    triples = [(s["chain"], s["store_name"], s["address"]) for s in stores]
    assert sorted(triples) == [
        ("konzum", "Z-01", "Ilica 217"),
        ("lidl", "L-3", "Vukovarska 234"),
        ("spar", "S-12", "Trg Republike 5"),
    ]
    for s in stores:
        assert set(s) == {"chain", "store_name", "address", "city"}