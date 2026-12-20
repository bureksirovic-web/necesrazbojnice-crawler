"""Pin: the v2 ro pool gives NEW connections a 180 s connect window.

When the pool is exhausted, an acquire opens a NEW connection, and asyncpg's
default 60 s connect window expires under load — the measured TimeoutError
CI flake in test_search_trgm / test_stage2_exact_carts / test_v2_nobrand_785
(ci.yml V2_DB_CONNECTION_BUDGET comment; runs 49960021498, 50653970819 and
50665857746 reruns 156350094422/156354699718). The conftest live-DB probe
already uses a 180 s CI connect window (tests/conftest.py live_dsn); the
pool must match it. The server-side statement_timeout (2 s) still caps every
query — only the connection-establishment window widens.
"""

from __future__ import annotations

import asyncio

import asyncpg

from service.db.ro import ReadOnlyDatabase


def test_ro_pool_connect_window_is_180s(monkeypatch):
    seen: dict = {}

    async def fake_create_pool(dsn, **kwargs):
        seen["dsn"] = dsn
        seen.update(kwargs)

        class _FakePool:
            async def close(self):
                pass

        return _FakePool()

    monkeypatch.setattr(asyncpg, "create_pool", fake_create_pool)

    db = ReadOnlyDatabase("postgresql://cjena_ro:pw@127.0.0.1:5432/cjena_api_test")

    async def run():
        await db.connect()

    asyncio.run(run())

    assert seen.get("timeout") == 180, (
        "new pool connections must get the 180 s connect window "
        f"(asyncpg default is 60 s and expires under CI load), got "
        f"{seen.get('timeout')!r}"
    )
