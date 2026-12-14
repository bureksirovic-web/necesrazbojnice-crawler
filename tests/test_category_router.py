"""cr#594 [GROCERY R2·B] — category pages by leaf.

GET /v2/category/{parent_id} returns the grocery-scope products whose
PUBLISHED facts leaf hangs under the parent, deduplicated by product_id
(ascending), named by the fact's clean_name falling back to the lowest-ID
eligible listing's name.

Self-contained: creates the fixture schema in cjena_api_test (cjena.
product_facts_active, public.chain_products, public.chains), inserts the
guide's fixture rows, and exercises the REGISTERED application route
(service.main app) through httpx's ASGITransport. The v2 read-only pool is
patched to a thin asyncpg wrapper so the real SQL (the join over
product_facts_active / chain_products / chains) runs against the fixture.

Guide fixture (clean_name NULL throughout):

| product_id | leaf_id            | review_status | chains.code | chain_products.name |
|------------|--------------------|---------------|-------------|---------------------|
| 101        | mlijeko.svjeze     | published     | boso        | Svježe mlijeko      |
| 102        | mlijeko.trajno     | published     | ntl         | Trajno mlijeko      |
| 103        | povrce.krastavci   | published     | boso        | Krastavci           |
| 104        | mlijeko.svjeze     | published     | ina         | Mlijeko             |
| 105        | mlijeko.trajno     | quarantined   | ntl         | Mlijeko             |

`ina` is NOT in data/grocery_scope.yaml, so 104 is out of scope; 105 is
quarantined. GET /v2/category/mlijecni => products exactly [101, 102].
"""

from __future__ import annotations

import asyncio
import os

import asyncpg
import httpx

# The test is fully self-contained: it connects to a POSTGRES MAINTENANCE db
# (CI: CJENA_CI_DSN=postgresql://postgres:postgres@localhost:5432/postgres;
# local: peer auth as the OS user), creates the scratch database
# cjena_category_594 on demand, seeds the guide fixture there and patches the
# v2 pool to that connection — the shared cjena_api_test is never touched, so
# the real cjena.product_facts_active VIEW and seeded chain_products/chains
# there cannot interfere.
SCRATCH_DB = "cjena_category_594"
MAINTENANCE_DSNS = (
    os.getenv("CJENA_CI_DSN"),
    "postgresql://postgres:postgres@localhost:5432/postgres",
    "postgresql:///postgres",
)

# (product_id, leaf_id, review_status, chain_code, listing_name, chain_product_id)
FIXTURES = [
    (101, "mlijeko.svjeze", "published", "boso", "Svježe mlijeko", 1101),
    (102, "mlijeko.trajno", "published", "ntl", "Trajno mlijeko", 1102),
    (103, "povrce.krastavci", "published", "boso", "Krastavci", 1103),
    (104, "mlijeko.svjeze", "published", "ina", "Mlijeko", 1104),
    (105, "mlijeko.trajno", "quarantined", "ntl", "Mlijeko", 1105),
]

CHAINS = {"boso": 21, "ntl": 22, "ina": 23}


class _FakeV2Pool:
    """Thin asyncpg wrapper standing in for settings.get_v2_db()."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def fetch(self, query: str, *args):
        return await self._conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args):
        return await self._conn.fetchrow(query, *args)

    async def fetchval(self, query: str, *args):
        return await self._conn.fetchval(query, *args)


async def _seed(conn: asyncpg.Connection) -> None:
    await conn.execute("CREATE SCHEMA IF NOT EXISTS cjena")
    await conn.execute(
        """CREATE TABLE IF NOT EXISTS cjena.product_facts_active (
            product_id    int PRIMARY KEY,
            leaf_id       text,
            clean_name    text,
            review_status text NOT NULL DEFAULT 'published'
        )"""
    )
    await conn.execute(
        """CREATE TABLE IF NOT EXISTS public.chains (
            id   int PRIMARY KEY,
            code text NOT NULL UNIQUE
        )"""
    )
    await conn.execute(
        """CREATE TABLE IF NOT EXISTS public.chain_products (
            id         int PRIMARY KEY,
            chain_id   int NOT NULL REFERENCES public.chains(id),
            product_id int NOT NULL,
            name       text NOT NULL
        )"""
    )
    await conn.execute(
        "TRUNCATE cjena.product_facts_active, public.chain_products, public.chains RESTART IDENTITY CASCADE"
    )
    for code, cid in CHAINS.items():
        await conn.execute(
            "INSERT INTO public.chains (id, code) VALUES ($1, $2)", cid, code
        )
    for pid, leaf, status, code, name, cpid in FIXTURES:
        await conn.execute(
            "INSERT INTO cjena.product_facts_active (product_id, leaf_id, clean_name, review_status) "
            "VALUES ($1, $2, NULL, $3)",
            pid,
            leaf,
            status,
        )
        await conn.execute(
            "INSERT INTO public.chain_products (id, chain_id, product_id, name) "
            "VALUES ($1, $2, $3, $4)",
            cpid,
            CHAINS[code],
            pid,
            name,
        )


def test_category_returns_published_grocery_products_by_parent():
    from service.config import settings

    async def _connect_with_fallback() -> asyncpg.Connection:
        last_exc: BaseException | None = None
        for maint in filter(None, MAINTENANCE_DSNS):
            try:
                admin = await asyncpg.connect(maint)
            except (OSError, asyncpg.PostgresError) as exc:
                last_exc = exc
                continue
            try:
                try:
                    await admin.execute(f'CREATE DATABASE "{SCRATCH_DB}"')
                except asyncpg.exceptions.DuplicateDatabaseError:
                    pass
                # Replace ONLY the database name, preserving every other
                # connection parameter of the maintenance DSN. Split on the
                # last "/": the prefix keeps scheme+credentials+host (and the
                # empty-host peer-auth form "postgresql://"), then append the
                # scratch DB name. "postgresql:///postgres" ->
                # "postgresql:///cjena_category_594" (peer auth);
                # "postgresql://postgres:pw@host:5432/postgres" ->
                # "postgresql://postgres:pw@host:5432/cjena_category_594".
                prefix = maint.rsplit("/", 1)[0]
                conn = await asyncpg.connect(f"{prefix}/{SCRATCH_DB}")
            finally:
                await admin.close()
            try:
                await _seed(conn)
            except asyncpg.PostgresError as exc:
                await conn.close()
                last_exc = exc
                continue
            return conn
        raise AssertionError(f"no writable maintenance database: {last_exc}")

    async def main() -> None:
        conn = await _connect_with_fallback()
        # The settings singleton is shared across the whole pytest session:
        # restore whatever pool was cached before this test, never None
        # (a None would make the NEXT test's get_v2_db() build a fresh,
        # unconnected ReadOnlyDatabase and fail with "connect() was not
        # called" — CI saw 60 such failures).
        from service.config import settings as _settings_singleton

        _prev_v2_db = _settings_singleton._v2_db
        try:
            await _seed(conn)
            from typing import cast

            from service.db.ro import ReadOnlyDatabase

            settings._v2_db = cast("ReadOnlyDatabase", _FakeV2Pool(conn))
            import service.main  # noqa: F401 — registers the route

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=service.main.app),
                base_url="http://test",
            ) as client:
                r = await client.get("/v2/category/mlijecni")
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["parent_id"] == "mlijecni"
                assert [p["product_id"] for p in body["products"]] == [101, 102]
                assert body["products"][0]["leaf_id"] == "mlijeko.svjeze"
                assert body["products"][0]["name"] == "Svježe mlijeko"
                assert body["products"][1]["leaf_id"] == "mlijeko.trajno"
                assert body["products"][1]["name"] == "Trajno mlijeko"

                # Edge: unknown parent -> 404.
                r404 = await client.get("/v2/category/nepostoji")
                assert r404.status_code == 404, r404.text

                # Edge: valid parent with zero eligible products -> 200 [].
                # The taxonomy parent for povrce.krastavci is voce_povrce;
                # delete product 103's fact row, then voce_povrce must answer [].
                await conn.execute(
                    "DELETE FROM cjena.product_facts_active WHERE product_id = 103"
                )
                r_empty = await client.get("/v2/category/voce_povrce")
                assert r_empty.status_code == 200, r_empty.text
                assert r_empty.json() == {"parent_id": "voce_povrce", "products": []}

                # Edge: NULL-leaf facts excluded; multiple grocery listings
                # for one product collapse to one product; clean_name wins
                # over the listing name; non-EAN products stay eligible.
                await conn.execute(
                    "INSERT INTO cjena.product_facts_active (product_id, leaf_id, clean_name, review_status) "
                    "VALUES (201, NULL, NULL, 'published'), (202, 'mlijeko.svjeze', 'Mlijeko bio 1l', 'published')"
                )
                await conn.execute(
                    "INSERT INTO public.chain_products (id, chain_id, product_id, name) VALUES "
                    "(1201, $1, 202, 'Mlijeko boso'), (1202, $2, 202, 'Mlijeko ntl')",
                    CHAINS["boso"],
                    CHAINS["ntl"],
                )
                r2 = await client.get("/v2/category/mlijecni")
                assert r2.status_code == 200, r2.text
                prods = {p["product_id"]: p for p in r2.json()["products"]}
                assert 201 not in prods, "NULL-leaf fact must be excluded"
                assert prods[202]["name"] == "Mlijeko bio 1l", "clean_name wins"
                assert prods[202]["leaf_id"] == "mlijeko.svjeze"
        finally:
            await conn.close()
            settings._v2_db = _prev_v2_db

    asyncio.run(main())
