"""issue #720 (S2): the history-annotations read of GET /v2/products/{ean}/
must degrade when the 2 s statement timeout cancels it, never 500 the
scanner's main read.

Prod evidence (#720, 2026-12-20 18:16-18:19, v0.1.10): 5 of 5 probes for two
widely sold EANs -> 500 from ``asyncpg.exceptions.QueryCanceledError`` at the
``_HISTORY_PRICES_SQL`` fetch inside ``_build_products_response`` (the
``with_akcija`` history read that only feeds the akcija / 30-day-low
annotations; the current-price rows were already fetched).

Degradation contract (issue guide):
  * 200 with the SAME price rows as without history;
  * history-derived fields (``akcija.history_min`` / ``akcija.history_days``
    and the verdict's history dependence) exactly as when no history exists;
  * ONE WARNING log line ``history_read_timeout`` — no EAN list longer than
    5, no SQL text;
  * the CURRENT-PRICE read still fails on cancellation (never a guessed
    price); a genuine (non-cancellation) DB error on the history read still
    500s.

Same injection mechanism as tests/test_search_timeout_1210.py: a genuine
``pg_sleep(1)`` under a 50 ms transaction-local ``statement_timeout`` so
asyncpg raises ``QueryCanceledError`` exactly as the saturated prod pool did.

SQL markers, unique to the intended call sites in service/routers/v2.py:
  "p.price_date >= $2::date"        -> _HISTORY_PRICES_SQL (the #720 frame)
  "cjena.current_store_prices"      -> _latest_prices (current-price read)
"""

from __future__ import annotations

import datetime as dt
import logging
from contextlib import asynccontextmanager, contextmanager

import pytest
from asyncpg import PostgresError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from tests._db_provision import (
    _pg,
    deprovision,
    provision_scratch,
    reload_cjena_schema,
    require_local_postgres,
)

TOWN = "s720town"
SEED_CHAIN = "s720"
SEED_STORE = "s720store"
EAN_HISTORY = "7200000000001"  # product A: priced WITH own history rows
EAN_NO_HISTORY = "7200000000002"  # product B: identical prices, NO history
EAN_CHEAPER_BEFORE = "7200000000003"  # product C: was cheaper than its "sale"
CP_HISTORY = "CP-720-A"
CP_NO_HISTORY = "CP-720-B"
CP_CHEAPER_BEFORE = "CP-720-C"

# Fixed past dates relative to the run day: the claim row is the newest
# price <= today; the history rows sit inside the [claim-30d, claim) window
# classify_akcija re-filters to, and inside the router's 2x30d fetch window.
TODAY = dt.date.today()
CLAIM_DATE = TODAY - dt.timedelta(days=1)
HIST_DAY_1 = TODAY - dt.timedelta(days=6)
HIST_DAY_2 = TODAY - dt.timedelta(days=13)

HISTORY_MARKER = "p.price_date >= $2::date"
CURRENT_PRICES_MARKER = "cjena.current_store_prices"


class InjectTimeoutDB:
    """Force genuine statement_timeout cancellations on selected reads.

    The cancellation runs on its OWN raw asyncpg connection (not the pool
    under test): a statement cancelled mid-flight leaves the pooled
    connection in a state asyncpg's pool reset then trips over
    ("another operation is in progress"), which would 500 every later read
    of the same request for the wrong reason.
    """

    def __init__(
        self,
        real,
        dsn,
        *,
        fail_history=False,
        fail_current_prices=False,
        fail_history_pinned=False,
        other_error=None,
    ):
        self._real = real
        self._dsn = dsn
        self.fail_history = fail_history
        self.fail_current_prices = fail_current_prices
        self.fail_history_pinned = fail_history_pinned
        self.other_error = other_error
        self.cut_off_next_history = False
        self.calls: list[str] = []

    async def _cancel(self) -> None:
        import asyncpg

        conn = await asyncpg.connect(self._dsn)
        try:
            await conn.execute("SET statement_timeout = '50ms'")
            await conn.fetchval("SELECT pg_sleep(1)")
        finally:
            await conn.close()
        pytest.fail("the injected statement should have timed out")

    async def _history(self, sql, args, delegate):
        """History-read injection. ``delegate`` is the real read the router
        would have used (``fetch`` pre-#735-savepoint, ``fetch_in_savepoint``
        after). Pinned mode cancels ON the request's own pinned connection
        (#735): a session-level 50 ms statement_timeout on that connection
        plus pg_sleep folded into the history SQL, so asyncpg raises
        QueryCanceledError inside the pinned repeatable-read transaction
        and aborts it — the prod SCAN_ALIAS=1 failure mode."""
        self.calls.append("history")
        if self.other_error is not None:
            raise self.other_error
        if self.cut_off_next_history:
            # Nothing is faked: the pool's own statement_timeout (2 s) cancels
            # the read on the connection the request itself uses.
            self.cut_off_next_history = False
            return await delegate(
                f"SELECT h.*, pg_sleep(3) AS _slept FROM ({sql}) h", *args
            )
        if self.fail_history_pinned:
            async with self._real._connection() as conn:
                await conn.fetchval("SET statement_timeout = '50ms'")
            try:
                return await delegate(
                    f"SELECT h.*, pg_sleep(0.3) AS _s720 FROM ({sql}) h", *args
                )
            finally:
                async with self._real._connection() as conn:
                    await conn.fetchval("SET statement_timeout = '0'")
        await self._cancel()
        return await delegate(sql, *args)

    def _inject_history(self) -> bool:
        return (
            self.fail_history or self.fail_history_pinned or self.cut_off_next_history
        )

    def snapshot(self):
        return self._real.snapshot()

    async def fetch(self, sql, *args, set_config=()):
        if HISTORY_MARKER in sql and self._inject_history():
            return await self._history(sql, args, self._real.fetch)
        if CURRENT_PRICES_MARKER in sql and self.fail_current_prices:
            self.calls.append("current_prices")
            if self.other_error is not None:
                raise self.other_error
            await self._cancel()
        return await self._real.fetch(sql, *args, set_config=set_config)

    async def fetch_in_savepoint(self, sql, *args):
        if HISTORY_MARKER in sql and self._inject_history():
            return await self._history(sql, args, self._real.fetch_in_savepoint)
        return await self._real.fetch_in_savepoint(sql, *args)

    async def fetchrow(self, sql, *args):
        return await self._real.fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        return await self._real.fetchval(sql, *args)


def _seed_720(provision) -> None:
    """Real schema, real rows: two identically-priced products, only A has
    own history (two distinct days, both above the special price)."""
    reload_cjena_schema(provision)
    # SCAN_ALIAS=1 product detail reads cjena.product_equiv + the
    # product_equiv_valid validator (#652/#735 pinned-path test below);
    # both live in migrations the scratch reload does not apply. Grant
    # targets are rewritten to this run's private role.
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[1] / "service/db/migrations"
    _pg(
        (migrations / "2026-12-13_product_facts.sql").read_text(),
        database=provision.database,
    )
    _pg(
        (migrations / "2026-12-16_product_equiv.sql")
        .read_text()
        .replace("cjena_ro", provision.role),
        database=provision.database,
    )
    _pg(
        f"""
INSERT INTO cjena.towns (slug, name) VALUES ('{TOWN}', 'S720 Town');
INSERT INTO public.chains (code) VALUES ('{SEED_CHAIN}')
    ON CONFLICT (code) DO NOTHING;
INSERT INTO public.products (ean, brand, name, quantity, unit) VALUES
    ('{EAN_HISTORY}', 'TEST BRAND', 'Maslac 720 A 385 g', 0.385, 'kg'),
    ('{EAN_NO_HISTORY}', 'TEST BRAND', 'Maslac 720 B 385 g', 0.385, 'kg'),
    ('{EAN_CHEAPER_BEFORE}', 'TEST BRAND', 'Maslac 720 C 385 g', 0.385, 'kg')
    ON CONFLICT (ean) DO NOTHING;
INSERT INTO public.chain_products (chain_id, product_id, code, name, brand) VALUES
    ((SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'),
     (SELECT id FROM public.products WHERE ean = '{EAN_HISTORY}'),
     '{CP_HISTORY}', 'Maslac 720 A 385 g', 'TEST BRAND'),
    ((SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'),
     (SELECT id FROM public.products WHERE ean = '{EAN_NO_HISTORY}'),
     '{CP_NO_HISTORY}', 'Maslac 720 B 385 g', 'TEST BRAND'),
    ((SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'),
     (SELECT id FROM public.products WHERE ean = '{EAN_CHEAPER_BEFORE}'),
     '{CP_CHEAPER_BEFORE}', 'Maslac 720 C 385 g', 'TEST BRAND')
    ON CONFLICT (chain_id, code) DO NOTHING;
INSERT INTO public.stores (chain_id, code)
VALUES ((SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'), '{SEED_STORE}')
    ON CONFLICT (chain_id, code) DO NOTHING;
INSERT INTO cjena.store_town
    (store_key, chain_code, store_code, town_slug, method, confidence)
VALUES ('{SEED_STORE}', '{SEED_CHAIN}', '{SEED_STORE}', '{TOWN}', 'manual', 1)
    ON CONFLICT DO NOTHING;
-- Current (claim) rows: special 1.50 below regular 2.49, published
-- best_price_30 2.10 — identical for A, B and C.
INSERT INTO public.prices
    (chain_product_id, store_id, price_date, regular_price, special_price,
     best_price_30, available, special_sale_type)
VALUES
    ((SELECT id FROM public.chain_products WHERE code = '{CP_HISTORY}'),
     (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
     '{CLAIM_DATE}', 2.49, 1.50, 2.10, TRUE, 'Akcija'),
    ((SELECT id FROM public.chain_products WHERE code = '{CP_NO_HISTORY}'),
     (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
     '{CLAIM_DATE}', 2.49, 1.50, 2.10, TRUE, 'Akcija'),
    ((SELECT id FROM public.chain_products WHERE code = '{CP_CHEAPER_BEFORE}'),
     (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
     '{CLAIM_DATE}', 2.49, 1.50, 2.10, TRUE, 'Akcija')
    ON CONFLICT (chain_product_id, store_id, price_date) DO NOTHING;
-- A's OWN history: two distinct days above the special price. C's: one day
-- below it, so C's "sale" is dearer than C was six days earlier.
INSERT INTO public.prices
    (chain_product_id, store_id, price_date, regular_price, available)
VALUES
    ((SELECT id FROM public.chain_products WHERE code = '{CP_HISTORY}'),
     (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
     '{HIST_DAY_1}', 1.80, TRUE),
    ((SELECT id FROM public.chain_products WHERE code = '{CP_HISTORY}'),
     (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
     '{HIST_DAY_2}', 1.70, TRUE),
    ((SELECT id FROM public.chain_products WHERE code = '{CP_CHEAPER_BEFORE}'),
     (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
     '{HIST_DAY_1}', 1.40, TRUE)
    ON CONFLICT (chain_product_id, store_id, price_date) DO NOTHING;
-- #753: the history products' own history mirrored into cjena.price_spans
-- as one-day spans so the spans-based history read sees the same days and
-- the verdicts stay identical (history_days == 2, history_min == 1.70;
-- C's cheaper day 1.40 likewise).
INSERT INTO cjena.price_spans
    (chain_product_id, store_id, chain_id, valid_from, valid_to,
     regular_price, special_price, available)
VALUES
    ((SELECT id FROM public.chain_products WHERE code = '{CP_HISTORY}'),
     (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
     (SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'),
     '{HIST_DAY_2}', '{HIST_DAY_2}'::date + 1, 1.70, NULL, TRUE),
    ((SELECT id FROM public.chain_products WHERE code = '{CP_HISTORY}'),
     (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
     (SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'),
     '{HIST_DAY_1}', '{HIST_DAY_1}'::date + 1, 1.80, NULL, TRUE),
    ((SELECT id FROM public.chain_products WHERE code = '{CP_CHEAPER_BEFORE}'),
     (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
     (SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'),
     '{HIST_DAY_1}', '{HIST_DAY_1}'::date + 1, 1.40, NULL, TRUE)
    ON CONFLICT DO NOTHING;
GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
""",
        database=provision.database,
    )


@pytest.fixture(scope="module")
def seeded_pg():
    """A fresh scratch DB with the real schema + the #720 seed rows."""
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _seed_720(provision)
        yield provision
    finally:
        deprovision(provision)


@contextmanager
def _detail_client(
    provision,
    monkeypatch,
    *,
    fail_history=False,
    fail_current_prices=False,
    fail_history_pinned=False,
    other_error=None,
):
    """TestClient on the real v2 router, pool on the scratch DB, injection
    points wired. Rate limiter widened so the requests here never 429."""
    import service.routers.v2 as v2mod

    db = ReadOnlyDatabase(provision.dsn, min_size=1, max_size=1)
    wrapper = InjectTimeoutDB(
        db,
        provision.dsn,
        fail_history=fail_history,
        fail_current_prices=fail_current_prices,
        fail_history_pinned=fail_history_pinned,
        other_error=other_error,
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: wrapper)
    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(v2mod.router, prefix="/v2")
    with TestClient(app, raise_server_exceptions=False) as client:
        client.wrapper = wrapper
        yield client, wrapper.calls


def _get_detail(client, ean):
    return client.get(f"/v2/products/{ean}/", params={"town": TOWN})


def _no_verdict(akcija):
    """The no-history payload with the verdict and its reference withdrawn."""
    return {
        **akcija,
        "verdict": "insufficient-history",
        "reference_min": None,
        "reference": None,
        "reason": "own price history could not be read in time — no verdict",
    }


def _chains_without_akcija(body):
    return [
        {k: v for k, v in chain.items() if k != "akcija"} for chain in body["chains"]
    ]


# --------------------------------------------------------------------------
# 1. Baseline: history-backed akcija verdict on the detail read
# --------------------------------------------------------------------------


def test_detail_baseline_carries_history_backed_verdict(seeded_pg, monkeypatch):
    """Falsifiability guard: with no injection the detail read answers 200
    and the akcija verdict is built on A's OWN history (2 distinct days,
    history_min 1.70) — the degradations below are caused by the
    injections, not by the seed."""
    with _detail_client(seeded_pg, monkeypatch) as (client, calls):
        r = _get_detail(client, EAN_HISTORY)
    assert r.status_code == 200, r.text
    assert calls == []
    akcija = r.json()["chains"][0]["akcija"]
    assert akcija["verdict"] == "genuine"
    assert akcija["history_days"] == 2
    assert akcija["history_min"] == pytest.approx(1.70)


# --------------------------------------------------------------------------
# 2. The regression guard: history-read cancellation degrades to an honest
#    200 with the same price rows and the no-history annotation shape
# --------------------------------------------------------------------------


def test_history_timeout_degrades_to_200_with_no_history_annotations(
    seeded_pg, monkeypatch, caplog
):
    """The issue's exact failure (prod 2026-12-20 18:16-18:19): a cancelled
    _HISTORY_PRICES_SQL read yields 200 — the SAME price rows as the
    un-injected read, the akcija payload exactly the no-history shape (the
    identically-priced product B, which has no history rows), and ONE
    WARNING ``history_read_timeout`` line with at most 5 EANs and no SQL."""
    with _detail_client(seeded_pg, monkeypatch) as (baseline_client, _):
        baseline = _get_detail(baseline_client, EAN_HISTORY).json()
    with _detail_client(seeded_pg, monkeypatch) as (nohist_client, _):
        nohist = _get_detail(nohist_client, EAN_NO_HISTORY).json()

    with caplog.at_level(logging.WARNING, logger="service.routers.v2"):
        with _detail_client(seeded_pg, monkeypatch, fail_history=True) as (
            client,
            calls,
        ):
            r = _get_detail(client, EAN_HISTORY)

    assert r.status_code == 200, r.text
    assert calls == ["history"]
    body = r.json()
    # Same price rows as without the cancellation.
    assert _chains_without_akcija(body) == _chains_without_akcija(baseline)
    assert body["ean"] == EAN_HISTORY
    # History-derived fields exactly as when no history exists: product B is
    # the same claim row minus any history rows.
    akcija = body["chains"][0]["akcija"]
    assert akcija == _no_verdict(nohist["chains"][0]["akcija"])
    assert akcija["history_days"] == 0
    assert akcija["history_min"] is None
    # The chain's published figure is a fact of its own and stays. The verdict
    # does not: "not read" is not "none exists" (see section 5).
    assert akcija["best_price_30"] == pytest.approx(2.10)
    # ONE WARNING line carrying the #720 marker (unrelated environment
    # warnings — SSR secret, missing name table, pack-read fallback — are
    # not the degradation signal), <=5 EANs, no SQL text.
    warns = [
        rec
        for rec in caplog.records
        if rec.levelno == logging.WARNING and "history_read_timeout" in rec.getMessage()
    ]
    assert len(warns) == 1, [rec.getMessage() for rec in warns]
    msg = warns[0].getMessage()
    assert "history_read_timeout" in msg
    assert "SELECT" not in msg and "public.prices" not in msg
    ean_part = msg.split("eans=", 1)[1]
    assert ean_part.count(",") <= 4  # at most 5 EANs


# --------------------------------------------------------------------------
# 3. Specificity: the current-price read still fails; genuine errors 500
# --------------------------------------------------------------------------


def test_current_price_timeout_still_500(seeded_pg, monkeypatch):
    """The degrade is ONLY the history/annotation read: a cancellation on
    the current-price read (_latest_prices) must still surface as 500 —
    never a guessed price."""
    with _detail_client(seeded_pg, monkeypatch, fail_current_prices=True) as (
        client,
        calls,
    ):
        r = _get_detail(client, EAN_HISTORY)
    assert r.status_code == 500, (r.status_code, r.text)
    assert calls == ["current_prices"]


def test_genuine_error_on_history_read_still_500(seeded_pg, monkeypatch):
    """``PostgresError`` (parent of ``QueryCanceledError``) is NOT a
    cancellation: a genuine backend failure on the history read must still
    surface as 500, not be swallowed into a degraded 200."""
    err = PostgresError("simulated backend failure")
    with _detail_client(seeded_pg, monkeypatch, fail_history=True, other_error=err) as (
        client,
        calls,
    ):
        r = _get_detail(client, EAN_HISTORY)
    assert r.status_code == 500, (r.status_code, r.text)
    assert calls == ["history"]


# --------------------------------------------------------------------------
# 4. #735 (nano PR #723 round 1): SCAN_ALIAS=1 pins ONE connection inside a
#    repeatable-read transaction; the cancellation must fire on that pinned
#    connection and the transaction must survive the degrade.
# --------------------------------------------------------------------------


def test_scan_alias_pinned_history_timeout_degrades(seeded_pg, monkeypatch, caplog):
    """Under ``SCAN_ALIAS=1`` the detail request runs inside
    ``ReadOnlyDatabase.snapshot()`` — one pinned connection, one
    repeatable-read transaction. A statement cancelled ON that connection
    aborts the whole transaction; without savepoint recovery the reads that
    follow the degraded history read (``_chain_id_to_code``,
    ``_reviewed_packs``) answer ``InFailedSQLTransactionError`` and the
    request 500s (nano's measured repro). The pinned cancellation must
    degrade to the honest 200 shape and leave the transaction usable."""
    monkeypatch.setenv("SCAN_ALIAS", "1")
    with _detail_client(seeded_pg, monkeypatch) as (baseline_client, _):
        baseline = _get_detail(baseline_client, EAN_HISTORY).json()
    with _detail_client(seeded_pg, monkeypatch) as (nohist_client, _):
        nohist = _get_detail(nohist_client, EAN_NO_HISTORY).json()

    with caplog.at_level(logging.WARNING, logger="service.routers.v2"):
        with _detail_client(seeded_pg, monkeypatch, fail_history_pinned=True) as (
            client,
            calls,
        ):
            r = _get_detail(client, EAN_HISTORY)

    assert r.status_code == 200, r.text
    assert calls == ["history"]
    body = r.json()
    assert _chains_without_akcija(body) == _chains_without_akcija(baseline)
    akcija = body["chains"][0]["akcija"]
    assert akcija == _no_verdict(nohist["chains"][0]["akcija"])
    assert akcija["history_days"] == 0
    assert akcija["history_min"] is None
    warns = [
        rec
        for rec in caplog.records
        if rec.levelno == logging.WARNING and "history_read_timeout" in rec.getMessage()
    ]
    assert len(warns) == 1, [rec.getMessage() for rec in warns]


# --------------------------------------------------------------------------
# 5. "Not read" is not "none exists": a cut-off history read withdraws the
#    verdict. The published 30-day low alone would call C's sale genuine,
#    although C's own history (1.40, not read) contradicts it.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("scan_alias", ["0", "1"])
def test_cut_off_history_never_turns_a_false_discount_genuine(
    seeded_pg, monkeypatch, scan_alias
):
    """The pool's own 2 s limit cancels the read on the request's own (only)
    connection. The answer keeps price and published figure and gives no
    verdict; the next request on the same connection has the full verdict."""
    monkeypatch.setenv("SCAN_ALIAS", scan_alias)
    with _detail_client(seeded_pg, monkeypatch) as (client, calls):
        before = _get_detail(client, EAN_CHEAPER_BEFORE)
        client.wrapper.cut_off_next_history = True
        cut = _get_detail(client, EAN_CHEAPER_BEFORE)
        after = _get_detail(client, EAN_CHEAPER_BEFORE)

    assert [r.status_code for r in (before, cut, after)] == [200, 200, 200], cut.text
    assert client.wrapper.cut_off_next_history is False
    full = before.json()["chains"][0]["akcija"]
    assert full["verdict"] == "not-genuine"
    assert full["reference"] == "history_min"
    akcija = cut.json()["chains"][0]["akcija"]
    assert akcija["verdict"] == "insufficient-history"
    assert akcija["reference_min"] is None and akcija["reference"] is None
    assert akcija["best_price_30"] == pytest.approx(2.10)
    assert _chains_without_akcija(cut.json()) == _chains_without_akcija(before.json())
    assert after.json() == before.json()


@pytest.mark.parametrize(
    ("special", "regular", "published"),
    [
        ("1.50", "2.49", "2.10"),  # would be genuine
        ("1.50", "2.49", "1.40"),  # would be not-genuine
        ("1.50", "1.50", "2.10"),  # would be no-discount
        ("2.60", "2.49", "2.10"),  # sale dearer than the regular price
        ("1.50", "2.49", None),  # nothing published
    ],
)
def test_no_verdict_of_any_kind_without_the_history(special, regular, published):
    from decimal import Decimal

    from service.routers.v2 import _chain_akcija

    row = {
        "chain_product_id": 1,
        "store_id": 1,
        "price_date": CLAIM_DATE,
        "eff_price": Decimal(special),
        "special_price": Decimal(special),
        "regular_price": Decimal(regular),
        "best_price_30": Decimal(published) if published else None,
    }
    akcija = _chain_akcija([row], {}, history_unavailable=True)
    assert akcija is not None
    assert akcija["verdict"] == "insufficient-history"
    assert akcija["reference_min"] is None and akcija["reference"] is None
    assert akcija["current_price"] == pytest.approx(float(special))
    assert akcija["best_price_30"] == (float(published) if published else None)
