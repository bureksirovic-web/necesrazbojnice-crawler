"""Read-only database pool for the public v2 API (Cjena.hr addition).

Why a separate pool instead of the upstream `settings.get_db()` singleton:

1. **Credential separation.** The v2 router must ONLY ever talk to PostgreSQL
   as `cjena_ro` (SELECT-only, scram-sha-256 password from the systemd
   credential store). The importer/writer credential (`cjena_rw`) belongs to
   `ops/run-import.sh`, never to the public API process. A separate DSN
   (`V2_DB_DSN`) makes that auditable — and there is deliberately NO fallback
   to `DB_DSN`: an unset `V2_DB_DSN` makes `connect()` refuse to start rather
   than silently run the public API on the writer key (issue #54). A DSN that
   names a writer/superuser role is rejected the same way.
2. **statement_timeout.** Every v2 query runs with a server-side
   `statement_timeout` (default 2000 ms, plan-v2 §11) so one expensive public
   request cannot pin a connection or the database. Set via pool
   `server_settings`, i.e. per-connection GUC — no role-level change needed
   (a role-level `ALTER ROLE cjena_ro SET statement_timeout` is recommended
   as defence in depth; tracked separately).
3. **Small pool.** Public traffic gets min 1 / max 10 connections by default
   (`V2_DB_MIN_CONNECTIONS` / `V2_DB_MAX_CONNECTIONS`), independent of the
   writer pool sizing.

The class deliberately exposes ONLY fetch/fetchrow/fetchval — there is no
execute/insert/update path on this object at all, so "public endpoints are
read-only" is enforced by the code surface, not by review alone.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

# Roles the public API must NEVER run as, even if an operator points
# V2_DB_DSN at them: the writer role and any superuser. (Issue #54 defence in
# depth — the SELECT-only grant is the primary control; this catches the
# misconfiguration before a single query runs.)
_FORBIDDEN_V2_ROLES = {"cjena_rw", "postgres"}
_DSN_USER_RE = re.compile(r"://([^:/@?]+)(?::|@|\?|$)")

# Pool-wide pg_trgm.similarity_threshold for the public API (issues
# #166/#167): the historic 0.15 typo-tolerance bar. It stays the pool
# default because the typo guarantee for longer queries depends on it
# (tests/test_v2_public.py::test_search_typo_tolerance_and_chain_filter).
# The v2 search router RAISES the threshold transaction-locally to 0.3
# (the pg_trgm default) for queries <=5 chars: at 0.15 every issue query
# of <=5 chars was cancelled by the 2 s statement_timeout on the live
# 977K-row DB (secer, sir, sabun, sok, sace, sce, scec, pastu), because
# short queries share trigrams with most of the table and a low bar
# explodes the candidate set. Longer queries keep 0.15 unchanged (worst
# measured 1.1 s vs the 2.0 s budget). An earlier comment here claimed
# 0.15 was needed because similarity('mljeko', 'mlijeko punomasno…') =
# 0.217; measured, that pair scores 0.25 and the best live-catalog
# matches are 'MLIJEKO 0,1' at 0.357 and 'Mljekarica' at 0.385 — the
# 0.217 figure was stale. Measurements: evidence/search-fuzzy-166/.
DEFAULT_TRGM_SIMILARITY_THRESHOLD = "0.15"


def assert_public_safe_dsn(dsn: str) -> None:
    """Refuse empty DSNs and DSNs whose role may write (issue #54)."""
    if not dsn or not dsn.strip():
        raise RuntimeError(
            "V2_DB_DSN is not set: the public /v2 API refuses to run on the "
            "writer DB_DSN (issue #54 — a silent fallback would put an "
            "unauthenticated endpoint on cjena_rw). Set V2_DB_DSN to a "
            "cjena_ro (SELECT-only) DSN, e.g. "
            "V2_DB_DSN=postgresql://cjena_ro:<password>@127.0.0.1:5432/cjena"
        )
    m = _DSN_USER_RE.search(dsn)
    user = m.group(1) if m else ""
    if user in _FORBIDDEN_V2_ROLES:
        raise RuntimeError(
            f"V2_DB_DSN uses role '{user}' — the public API must run as the "
            "SELECT-only 'cjena_ro' role (issue #54). Refusing to connect."
        )


class ReadOnlyDatabase:
    """A minimal read-only asyncpg pool with a server-side statement timeout."""

    def __init__(
        self,
        dsn: str,
        *,
        statement_timeout_ms: int = 2000,
        min_size: int = 1,
        max_size: int = 10,
        application_name: str = "cjena-v2-read",
        connect_timeout: float = 10.0,
    ) -> None:
        self.dsn = dsn
        self.statement_timeout_ms = statement_timeout_ms
        self.min_size = min_size
        self.max_size = max_size
        self.application_name = application_name
        self.connect_timeout = connect_timeout
        self._pool: asyncpg.Pool | None = None
        self._pinned = ContextVar[asyncpg.Connection | None](
            "v2_snapshot", default=None
        )

    def _server_settings(self) -> dict[str, str]:
        """Per-connection GUCs handed to every pool connection."""
        return {
            "statement_timeout": str(self.statement_timeout_ms),
            "application_name": self.application_name,
            # Read-only transactions by default: even a future code
            # mistake cannot write through this pool.
            "default_transaction_read_only": "on",
            # See DEFAULT_TRGM_SIMILARITY_THRESHOLD above (issue #166).
            "pg_trgm.similarity_threshold": DEFAULT_TRGM_SIMILARITY_THRESHOLD,
        }

    async def connect(self) -> None:
        if self._pool is not None:
            return
        assert_public_safe_dsn(self.dsn)
        self._pool = await asyncpg.create_pool(
            self.dsn,
            min_size=self.min_size,
            max_size=self.max_size,
            # Keep the fixed eight-term staple statement in asyncpg's bounded
            # cache. Its shared search predicates exceed the 15 KiB default.
            max_cacheable_statement_size=64 * 1024,
            server_settings=self._server_settings(),
            # Bound the TCP connect (#748): asyncpg's default is 60 s.
            timeout=self.connect_timeout,
            # Never close idle connections mid-session (#748): asyncpg's
            # default closes one idle for 300 s and re-opens it on the next request.
            max_inactive_connection_lifetime=0,
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def connected(self) -> bool:  # pragma: no cover - trivial
        return self._pool is not None

    def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("ReadOnlyDatabase.connect() was not called")
        return self._pool

    @asynccontextmanager
    async def _acquired(self):
        """One pooled connection. Opening a connection that times out is retried once (#748)."""
        pool = self._require_pool()
        # asyncpg 0.30: pool.acquire() is a sync method returning an async
        # context manager; __aenter__ is where the (bounded) connect happens.
        cm = pool.acquire()
        try:
            conn = await cm.__aenter__()
        except TimeoutError:
            logger.warning(
                "v2 pool: opening a connection timed out after %.1f s; retrying once",
                self.connect_timeout,
            )
            cm = pool.acquire()
            conn = await cm.__aenter__()
        try:
            yield conn
        finally:
            await cm.__aexit__(None, None, None)

    def _connection(self):
        conn = self._pinned.get()
        return nullcontext(conn) if conn is not None else self._acquired()

    @asynccontextmanager
    async def snapshot(self):
        """Pin this task's sequential reads, including nested helpers, to one snapshot."""
        async with self._acquired() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                token = self._pinned.set(conn)
                try:
                    yield
                finally:
                    self._pinned.reset(token)

    async def fetch(
        self,
        query: str,
        *args: Any,
        set_config: Sequence[tuple[str, str]] = (),
    ) -> list[asyncpg.Record]:
        """SELECT rows, optionally with transaction-local GUC overrides.

        ``set_config`` entries are applied with ``set_config(..., true)``
        inside a transaction that is ALWAYS rolled back, so an override
        (e.g. a per-query ``pg_trgm.similarity_threshold``, issue #166)
        can never leak to the next query on the same pooled connection.
        The pool's ``default_transaction_read_only=on`` still applies, and
        the rollback keeps this method read-only by construction — it is
        not a general execute path. With no ``set_config`` entries the
        query runs exactly as before (implicit single-statement
        transaction).
        """
        if not set_config:
            async with self._connection() as conn:
                return await conn.fetch(query, *args)
        async with self._connection() as conn:
            txn = conn.transaction()
            await txn.start()
            try:
                for key, value in set_config:
                    await conn.fetchval("SELECT set_config($1, $2, true)", key, value)
                return await conn.fetch(query, *args)
            finally:
                # Rollback failure must not MASK the original query
                # exception (e.g. QueryTimeoutError): the pool discards a
                # broken connection on release anyway, so a failed rollback
                # is logged, not raised over the real error.
                try:
                    await txn.rollback()
                except Exception:
                    logger.warning(
                        "set_config transaction rollback failed; pool will "
                        "discard the connection",
                        exc_info=True,
                    )

    async def fetchrow(self, query: str, *args: Any) -> asyncpg.Record | None:
        async with self._connection() as conn:
            return await conn.fetchrow(query, *args)

    async def fetch_in_savepoint(self, query: str, *args: Any) -> list[asyncpg.Record]:
        """SELECT rows inside a SAVEPOINT on this task's connection.

        #723/#735: under ``SCAN_ALIAS=1`` the product-detail request pins
        one connection inside a repeatable-read transaction
        (``snapshot()``); a statement cancelled there by the pool's
        statement_timeout aborts the WHOLE transaction, so the reads that
        follow a degraded history read (chain codes, packs) would answer
        ``InFailedSQLTransactionError`` instead of degrading honestly. In
        a savepoint the cancellation rolls back to the savepoint only and
        the enclosing pinned transaction survives; with no enclosing
        transaction this is an ordinary transaction with the same rows
        and cancellation semantics.
        """
        async with self._connection() as conn:
            async with conn.transaction():
                return await conn.fetch(query, *args)

    async def fetchval(self, query: str, *args: Any) -> Any:
        async with self._connection() as conn:
            return await conn.fetchval(query, *args)
