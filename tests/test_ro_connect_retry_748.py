"""#748: the read-only v2 pool bounds its connect and retries a hung one once.

Fakes only, no database: the pool is replaced by a small fake whose
``acquire()`` raises the scripted sequence it was constructed with. The DSN
passes ``assert_public_safe_dsn`` (role ``cjena_ro``, not a forbidden role)
without ever opening a socket — ``connect()`` is only exercised in test 1,
where ``asyncpg.create_pool`` itself is faked.
"""

import asyncio
import logging
from typing import cast

import pytest

import asyncpg

from service.db.ro import ReadOnlyDatabase

DSN = "postgresql://cjena_ro:x@127.0.0.1:5432/cjena"


class _FakeConn:
    async def fetch(self, query, *args):
        return [{"one": 1}]

    def transaction(self, **kwargs):
        return _FakeTxn()


class _FakeTxn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    """Scripted pool mirroring asyncpg 0.30's API: ``acquire()`` is a sync
    method returning an async context manager whose ``__aenter__`` pops the
    next item and raises it when it is an exception; counts calls, records
    releases in ``__aexit__`` (what ``pool.release`` means to asyncpg)."""

    def __init__(self, items):
        self._items = list(items)
        self.acquire_calls = 0
        self.released: list = []

    def acquire(self):
        self.acquire_calls += 1
        return _FakeAcquireCM(self)

    async def release(self, conn):
        self.released.append(conn)


class _FakeAcquireCM:
    def __init__(self, pool):
        self._pool = pool
        self._conn = None

    async def __aenter__(self):
        item = self._pool._items.pop(0)
        if isinstance(item, BaseException):
            raise item
        self._conn = item
        return item

    async def __aexit__(self, *exc):
        self._pool.released.append(self._conn)
        return False


def test_create_pool_gets_the_connect_timeout_and_no_idle_expiry(monkeypatch):
    recorded: dict = {}

    class _Pool:
        async def close(self):
            pass

    async def fake(dsn, **kwargs):
        recorded.update(kwargs)
        return _Pool()

    monkeypatch.setattr("service.db.ro.asyncpg.create_pool", fake)
    db = ReadOnlyDatabase(DSN)
    asyncio.run(db.connect())
    assert recorded["timeout"] == 10.0
    assert recorded["max_inactive_connection_lifetime"] == 0

    recorded.clear()
    db2 = ReadOnlyDatabase(DSN, connect_timeout=3.5)
    asyncio.run(db2.connect())
    assert recorded["timeout"] == 3.5


def test_acquire_is_retried_once_after_a_connect_timeout(caplog):
    conn = _FakeConn()
    pool = _FakePool([TimeoutError(), conn])
    db = ReadOnlyDatabase(DSN)
    db._pool = cast(asyncpg.Pool, pool)

    async def _go():
        return await db.fetch("SELECT 1")

    with caplog.at_level(logging.WARNING, logger="service.db.ro"):
        rows = asyncio.run(_go())

    assert rows == [{"one": 1}]
    assert pool.acquire_calls == 2
    assert pool.released == [conn]
    warnings = [
        r
        for r in caplog.records
        if r.name == "service.db.ro" and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "retrying once" in warnings[0].getMessage()


def test_a_second_connect_timeout_reaches_the_caller():
    pool = _FakePool([TimeoutError(), TimeoutError()])
    db = ReadOnlyDatabase(DSN)
    db._pool = cast(asyncpg.Pool, pool)

    async def _go():
        return await db.fetch("SELECT 1")

    with pytest.raises(TimeoutError):
        asyncio.run(_go())
    assert pool.acquire_calls == 2
    assert pool.released == []


def test_snapshot_uses_the_same_retry_and_pins_one_connection():
    conn = _FakeConn()
    pool = _FakePool([TimeoutError(), conn])
    db = ReadOnlyDatabase(DSN)
    db._pool = cast(asyncpg.Pool, pool)

    async def _go():
        async with db.snapshot():
            return await db.fetch("SELECT 1")

    rows = asyncio.run(_go())
    assert rows == [{"one": 1}]
    assert pool.acquire_calls == 2
    assert pool.released == [conn]
