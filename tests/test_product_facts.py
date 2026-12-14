"""cr#580 (GROCERY F1·D, epic cr#577 scope v2 ruling 1): product_facts schema + reader.

Red-first: ``test_facts_bulk_and_unknown`` fails at import
(``ModuleNotFoundError: service.product_facts``) before the module exists.
Scratch-PostgreSQL integration applies the migration TWICE and asserts the
duplicate + cross-batch key constraints.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from service.product_facts import facts_for, pack_for

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "service"
    / "db"
    / "migrations"
    / "2026-12-13_product_facts.sql"
)

FACTS_A = dict(
    product_id=101,
    leaf_id="voce.banane",
    commodity="voce",
    variant="banane",
    brand=None,
    clean_name="Banane",
    confidence=1.0,
    source="rule",
    review_status="published",
    input_hash="h1",
)
FACTS_B = dict(
    FACTS_A,
    product_id=102,
    leaf_id="povrce.jabuke",
    review_status="published",
    source="rule",
)
FACTS_C = dict(FACTS_A, product_id=103, leaf_id="sl.cips", review_status="quarantined")
FACTS_D = dict(FACTS_A, product_id=104, leaf_id=None, review_status="published")
PACK_A = dict(
    chain_product_id=201,
    family="banane",
    inner_qty=1,
    pack_count=1,
    size=1.0,
    wholesale_case=False,
    evidence="rule",
    price_dependent=False,
    price_basis_date=None,
    input_hash="h1",
)
PACK_B = dict(PACK_A, chain_product_id=202, family="mlijeko")


def _has_local_postgres() -> bool:
    import shutil
    import subprocess

    if os.environ.get("CJENA_CI_DSN"):
        return True
    if shutil.which("sudo") is None:
        return False
    r = subprocess.run(
        ["sudo", "-n", "-u", "postgres", "psql", "-tAc", "SELECT 1"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return r.returncode == 0


class FakeRecords:
    def __init__(self, row):
        self._row = row

    def __getitem__(self, key):
        return self._row[key]


class FakeReader:
    def __init__(self, rows):
        self.rows = rows
        self.queries: list[tuple[str, tuple]] = []

    async def fetch(self, query, *args, **kwargs):
        self.queries.append((query, args))
        return [FakeRecords(r) for r in self.rows]


def _patch_db(reader):
    return patch("service.product_facts._db", lambda: reader)


class TestProductFacts(unittest.IsolatedAsyncioTestCase):
    async def test_facts_bulk_and_unknown(self):
        reader = FakeReader([FACTS_A, FACTS_B, FACTS_C, FACTS_D])
        with _patch_db(reader):
            out = await facts_for([101, 102, 103, 104, 999])
        self.assertEqual(len(out), 5)
        a, b, c, d, e = out
        if a is None or b is None:
            self.fail("expected facts for published products with a leaf")
        self.assertEqual(a.product_id, 101)
        self.assertEqual(a.leaf_id, "voce.banane")
        self.assertEqual(b.leaf_id, "povrce.jabuke")
        self.assertIsNone(c)  # quarantined -> None
        self.assertIsNone(d)  # published but unknown leaf -> None
        self.assertIsNone(e)  # unknown product -> None
        self.assertEqual(len(reader.queries), 1)  # one query per bulk

    async def test_facts_empty_returns_empty_without_query(self):
        reader = FakeReader([])
        with _patch_db(reader):
            self.assertEqual(await facts_for([]), [])
        self.assertEqual(reader.queries, [])

    async def test_facts_duplicate_inputs_preserve_order(self):
        reader = FakeReader([FACTS_A, FACTS_B])
        with _patch_db(reader):
            out = await facts_for([101, 101, 102])
        self.assertEqual(len(out), 3)
        a, a2, b = out
        if a is None or a2 is None or b is None:
            self.fail("expected facts for known products")
        self.assertEqual(a.product_id, 101)
        self.assertEqual(a2.product_id, 101)
        self.assertEqual(b.product_id, 102)

    async def test_pack_bulk_and_unknown(self):
        reader = FakeReader([PACK_A, PACK_B])
        with _patch_db(reader):
            out = await pack_for([201, 202, 999])
        self.assertEqual(len(out), 3)
        a, b, c = out
        if a is None or b is None:
            self.fail("expected packs for known offers")
        self.assertEqual(a.chain_product_id, 201)
        self.assertEqual(a.family, "banane")
        self.assertEqual(b.chain_product_id, 202)
        self.assertIsNone(c)
        self.assertEqual(len(reader.queries), 1)

    async def test_pack_empty(self):
        reader = FakeReader([])
        with _patch_db(reader):
            self.assertEqual(await pack_for([]), [])
        self.assertEqual(reader.queries, [])

    async def test_db_errors_propagate(self):
        class Boom:
            async def fetch(self, query, *args, **kwargs):
                raise RuntimeError("db down")

        with _patch_db(Boom()):
            with self.assertRaises(RuntimeError):
                await facts_for([101])


@unittest.skipUnless(
    os.environ.get("CJENA_REQUIRE_DB") or _has_local_postgres(),
    "no local postgres reachable",
)
class TestProductFactsScratchDB(unittest.IsolatedAsyncioTestCase):
    def test_migration_twice_and_key_constraints(self):
        from tests._db_provision import _pg, deprovision, provision_scratch

        prov = provision_scratch(with_schema=True)
        try:
            import asyncpg

            # Superuser setup: schema cjena + grants for the private role.
            _pg(
                f"CREATE SCHEMA IF NOT EXISTS cjena; "
                f"GRANT CREATE ON DATABASE {prov.database} TO {prov.role}; "
                f"GRANT USAGE, CREATE ON SCHEMA cjena TO {prov.role}; "
                f"GRANT ALL ON ALL TABLES IN SCHEMA cjena TO {prov.role}; "
                f"GRANT ALL ON ALL SEQUENCES IN SCHEMA cjena TO {prov.role}; "
                f"GRANT ALL ON public.products TO {prov.role}; "
                f"GRANT ALL ON public.chain_products TO {prov.role}; "
                f"GRANT ALL ON public.chains TO {prov.role}; "
                f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
                database=prov.database,
            )

            async def run():
                conn = await asyncpg.connect(prov.dsn)
                sql = MIGRATION.read_text(encoding="utf-8")
                await conn.execute(sql)  # once
                await conn.execute(sql)  # twice: idempotent

                # seed products + chain_products the facts reference
                await conn.execute(
                    "INSERT INTO public.products (id, ean) VALUES (101, '1234567890128'), (102, '2234567890125')"
                )
                await conn.execute(
                    "INSERT INTO public.chains (id, code) VALUES (1, 'konzum')"
                )
                await conn.execute(
                    "INSERT INTO public.chain_products (id, chain_id, code, name) "
                    "VALUES (201, 1, '0012', 'Banane'), (202, 1, '0013', 'Mlijeko')"
                )
                await conn.execute(
                    "INSERT INTO cjena.facts_batch (id, taxonomy_sha, rules_sha) VALUES (1, 't', 'r')"
                )
                await conn.execute(
                    "INSERT INTO cjena.facts_batch (id, taxonomy_sha, rules_sha) VALUES (2, 't2', 'r2')"
                )
                await conn.execute(
                    "UPDATE cjena.facts_head SET batch_id = 1 WHERE singleton"
                )

                await conn.execute(
                    """
                    INSERT INTO cjena.product_facts
                        (batch_id, product_id, leaf_id, commodity, variant, brand,
                         clean_name, confidence, source, review_status, input_hash)
                    VALUES (1, 101, 'voce.banane', 'voce', 'banane', NULL, 'Banane', 1.0, 'rule', 'published', 'h1')
                    """
                )
                # duplicate (batch_id, product_id) rejected
                with self.assertRaises(asyncpg.exceptions.UniqueViolationError):
                    await conn.execute(
                        """
                        INSERT INTO cjena.product_facts
                            (batch_id, product_id, confidence, source, review_status, input_hash)
                        VALUES (1, 101, 0.5, 'rule', 'published', 'h2')
                        """
                    )
                # cross-batch same product ok (different batch_id)
                await conn.execute(
                    """
                    INSERT INTO cjena.product_facts
                        (batch_id, product_id, confidence, source, review_status, input_hash)
                    VALUES (2, 102, 0.5, 'rule', 'published', 'h3')
                    """
                )
                await conn.execute(
                    """
                    INSERT INTO cjena.offer_pack
                        (batch_id, chain_product_id, family, inner_qty, pack_count, size,
                         wholesale_case, evidence, price_dependent, price_basis_date, input_hash)
                    VALUES (1, 201, 'banane', 1, 1, 1.0, false, 'rule', false, NULL, 'h1')
                    """
                )
                # duplicate (batch_id, chain_product_id) rejected
                with self.assertRaises(asyncpg.exceptions.UniqueViolationError):
                    await conn.execute(
                        """
                        INSERT INTO cjena.offer_pack
                            (batch_id, chain_product_id, input_hash)
                        VALUES (1, 201, 'h2')
                        """
                    )
                # head move publishes: active view shows batch 1 only
                rows = await conn.fetch(
                    "SELECT product_id FROM cjena.product_facts_active"
                )
                self.assertEqual([r["product_id"] for r in rows], [101])
                # rollback head to batch 2 (which has product 102, not 101):
                # batch 1's row disappears — rollback really hides the old batch.
                await conn.execute(
                    "UPDATE cjena.facts_head SET batch_id = 2 WHERE singleton"
                )
                rows = await conn.fetch(
                    "SELECT product_id FROM cjena.product_facts_active"
                )
                self.assertEqual([r["product_id"] for r in rows], [102])
                await conn.close()

            asyncio.run(run())
        finally:
            deprovision(prov)
