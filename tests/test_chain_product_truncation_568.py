"""cr#568: add_many_chain_products must clip each chain-product field to its
temp-table / chain_products width before copy_records_to_table, or an over-wide
value (pevex publishes one 820-char product name; name is VARCHAR(255)) raises
StringDataRightTruncationError and fails the whole chain-day staging.
products.name is TEXT, so clipping at the temp-table width is the minimal fix.
"""

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator, cast

import asyncpg

from service.db.models import ChainProduct
from service.db.psql import PostgresDatabase, _clip, _clip_code

# The measured pevex name (820 chars, marketing copy inside the name).
PEVEX_NAME = "Gumeni otirač Luance Home smeđi dimenzija 45 × 75 cm praktičan je i dekorativan dodatak za ulaz u dom. S toplim natpisom HOME pruža ugodnu dobrodošlicu ukućanima i gostima, dok gumena površina učinkovito zadržava prljavštinu i vlagu s obuće. Protuklizna podloga povećava sigurnost pri korištenju, a izdržljiv materijal omogućuje dugotrajnu upotrebu. Karakteristike: Gumeni otirač Luance Home Dekorativni natpis HOME Boja: smeđa Dimenzije: 45 × 75 cm Štiti prostor od vanjskih nečistoća i vlage Protuklizna površina za sigurnije korištenje Izdržljiv i jednostavan za održavanje Idealan za ulaze, vrata, hodnike i terase Prikladan za unutarnje i vanjske prostore Specifikacije: Proizvod: Gumeni otirač Luance Home Materijal: Guma Boja: Smeđa Dimenzija: 45 × 75 cm Dizajn: HOME natpis Namjena: Čišćenje obuće i zaštita poda"
assert len(PEVEX_NAME) == 820, len(PEVEX_NAME)


class _FakeConn:
    def __init__(self):
        self.copied = {}

    async def execute(self, sql, *args):
        # asyncpg returns a status string; the method splits it for rowcount.
        return "INSERT 0 1"

    async def copy_records_to_table(self, table_name, records=()):
        self.copied[table_name] = list(records)


def _db_with_conn():
    db = PostgresDatabase("postgresql://unused/unused")
    conn = _FakeConn()

    @asynccontextmanager
    async def _cm() -> AsyncIterator[asyncpg.Connection]:
        yield cast(asyncpg.Connection, conn)

    db._atomic = lambda *args, **kwargs: _cm()
    return db, conn


def test_clip_passes_through_none_and_truncates():
    assert _clip(None, 255) is None
    assert _clip("abc", 255) == "abc"
    assert _clip("x" * 300, 255) == "x" * 255
    assert len(_clip("y" * 820, 255)) == 255


def test_overwide_fields_are_clipped_to_temp_table_widths():
    db, conn = _db_with_conn()
    cp = ChainProduct(
        chain_id=1,
        product_id=7,
        code="zoocity:" + "c" * 120,  # 129 chars -> code VARCHAR(100)
        name=PEVEX_NAME,  # 820 -> name VARCHAR(255)
        brand="b" * 300,  # -> brand VARCHAR(255)
        category="cat" * 120,  # 360 -> category VARCHAR(255)
        unit="k" * 60,  # -> unit VARCHAR(50)
        quantity="q" * 60,  # -> quantity VARCHAR(50)
    )
    asyncio.run(db.add_many_chain_products([cp]))
    row = conn.copied["temp_chain_products"][0]
    chain_id, product_id, code, name, brand, category, unit, quantity = row
    assert (chain_id, product_id) == (1, 7)
    assert len(code) == 100 and code.startswith("zoocity:")
    assert (
        code
        == "zoocity:"
        + "c" * (36 - len("zoocity:"))
        + __import__("hashlib").blake2b(cp.code.encode(), digest_size=32).hexdigest()
    )
    assert len(name) == 255 and name == PEVEX_NAME[:255]
    assert len(brand) == 255
    assert len(category) == 255
    assert len(unit) == 50
    assert len(quantity) == 50


def test_distinct_overlong_codes_stay_distinct():
    """Luna round 1 on PR #569: two codes sharing the first 92 chars must get
    distinct clipped codes (the hash suffix keeps them apart), both <= 100."""
    shared = "c" * 105
    a = shared + "XS"
    b = shared + "S"
    assert len(a) > 100 and len(b) > 100
    assert a[:36] == b[:36]
    assert _clip_code(a) != _clip_code(b)
    assert len(_clip_code(a)) == 100 and len(_clip_code(b)) == 100


def test_optional_fields_stay_none():
    db, conn = _db_with_conn()
    cp = ChainProduct(chain_id=1, product_id=8, code="spar:1", name="Kava")
    asyncio.run(db.add_many_chain_products([cp]))
    row = conn.copied["temp_chain_products"][0]
    assert row[4] is None and row[5] is None and row[6] is None and row[7] is None
    assert row[2] == "spar:1" and row[3] == "Kava"
