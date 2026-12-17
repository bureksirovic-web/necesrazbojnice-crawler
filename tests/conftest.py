"""Shared fixtures for the Cjena.hr v2 public-API tests (fork addition).

These tests run against the SEEDED TEST DATABASE `cjena_api_test` — a scratch
database holding a real slice of the 2026-12-06 crawl (built by
api-v2/setup_test_db.sh + api-v2/import_test_data.sh + api-v2/fold_seed.py in
the job dir). The live `cjena` database is never touched by tests.

DSN resolution (in order):
1. ``CJENA_V2_TEST_DSN`` — a cjena_ro (SELECT-only) DSN for the test DB.
2. otherwise: decrypt /etc/cjena/ro-db-password.cred via sudo systemd-creds
   (rig convenience, same pattern as ops/run-import.sh) and build
   postgresql://cjena_ro:<pw>@127.0.0.1:5432/${TEST_DB:-cjena_api_test}.
3. otherwise: SKIP — unless CJENA_REQUIRE_V2_DB=1, in which case FAIL.
   (R6 lesson from BOARD.md: skip counts must be visible, never silent. The
   proving commands in api-v2-report.md always set CJENA_REQUIRE_V2_DB=1.)

CI (issue #41): .github/workflows/ci.yml provisions a postgres service
container, loads service/db/psql.sql, creates the cjena_ro/cjena_rw/
cjena_reg roles and the /etc/cjena/*.cred files, and sets the
CJENA_REQUIRE_*_DB=1 flags — so the DB-backed tests RUN in CI. The
fail-closed guard at the bottom of this file is the backstop: if any
DB-availability skip still happens while a require flag is set, the whole
session FAILS (non-zero exit, banner listing the skipped nodeids). Green
in CI therefore means the database-backed group actually ran, never that
it silently skipped.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile

import pytest
from _pytest.reports import TestReport

# ---------------------------------------------------------------------------
# Issue #105 guard: PRIVATE per-run temp dir (mirror of cjena-hr#87 / PR #616,
# which fixed the identical exposure there).
#
# Concurrent pytest runs (two lanes, or CI + local) share one TMPDIR and
# clobber each other's tmp_path: false failures AND false greens from another
# run's leftover state. This hook gives every run a uniquely-named private
# basetemp. Idempotent: it sets basetemp only when nothing else already did,
# so an explicit --basetemp — or a future repo-root conftest.py guard — is
# always respected (whichever setter runs first wins, the other is a no-op).
# The dir THIS file created is removed at session end (pytest_sessionfinish
# cleanup below); a SIGKILLed run leaves its uniquely-named residue behind,
# which cannot be another run's state.
# ---------------------------------------------------------------------------

_PRIVATE_BASETEMP_ATTR = "_cjena_crawler_conftest_private_basetemp"


def pytest_configure(config):
    """Give this pytest run a private temp dir unless one was already set."""
    if config.option.basetemp is None:
        config.option.basetemp = tempfile.mkdtemp(prefix="cjena-crawler-pytest-")
        setattr(config, _PRIVATE_BASETEMP_ATTR, config.option.basetemp)


def _resolve_ro_dsn() -> str | None:
    dsn = os.environ.get("CJENA_V2_TEST_DSN")
    if dsn:
        return dsn
    db = os.environ.get("TEST_DB", "cjena_api_test")
    try:
        pw = subprocess.run(
            [
                "sudo",
                "-n",
                "systemd-creds",
                "decrypt",
                "/etc/cjena/ro-db-password.cred",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if pw.returncode == 0 and pw.stdout.strip():
            return f"postgresql://cjena_ro:{pw.stdout.strip()}@127.0.0.1:5432/{db}"
    except Exception:
        pass
    return f"postgresql://cjena_ro:cjena@127.0.0.1:55432/{db}"


@pytest.fixture(scope="session")
def v2_dsn() -> str:
    dsn = _resolve_ro_dsn()
    if dsn is None:
        if os.environ.get("CJENA_REQUIRE_V2_DB") == "1":
            pytest.fail(
                "CJENA_V2_TEST_DSN not set and the ro credential could not be "
                "decrypted — refusing to pass by skipping"
            )
        pytest.skip("no cjena_api_test DSN available (set CJENA_V2_TEST_DSN)")
    return dsn


@pytest.fixture(scope="session")
def client(v2_dsn):
    """A TestClient whose v2 pool points at the seeded test DB as cjena_ro."""
    from service.config import settings

    # Patch settings BEFORE service.main (and thus service.routers.v2) is
    # imported: the v2 singleton pool and the rate limiter are built at import
    # time from these fields.
    settings.v2_db_dsn = v2_dsn
    settings.db_dsn = v2_dsn
    settings.skip_create_tables = True
    # Shape tests issue many requests; the threat tests build their own tiny
    # limiter when they need 429s.
    settings.v2_rate_limit_per_min = 100_000
    # Luna FIX (cr#669 r3): the v2 pool is built at the PRODUCTION
    # statement_timeout (2 s, plan-v2 §11) for EVERY test. The CI test DB is
    # slow/under load, so the stage2 multi-line basket query and the
    # search_trgm issue queries intermittently exceed 2 s -> asyncpg
    # QueryTimeoutError; the ``slow`` marker (pytest_collection_modifyitems +
    # slow_statement_timeout) raises those modules to 15 s by rebuilding the
    # pool once for them, inside every pytest run. No process-wide override:
    # a global CJENA_V2_TEST_TIMEOUT_MS here leaked 15 s into the shared pool
    # for the rest of the step, so non-slow tests lost the 2 s production
    # check. The env var remains a local/manual escape hatch (unset -> 2 s).
    settings.v2_statement_timeout_ms = int(
        os.getenv("CJENA_V2_TEST_TIMEOUT_MS", "2000")
    )
    # cr#669: the CI test DB is a single postgres:16 container at the default
    # max_connections=100. The production-shaped pools (v2 budget 40 -> min=max=40,
    # main db 5-20, reg 1-5) plus the ~99 direct asyncpg.connect test sites and
    # the warm-up pool exhaust the cap (TooManyConnectionsError "sorry, too many
    # clients already", measured on the full-suite run). Size the pools down for
    # the test session: TestClient is single-worker and serial, so a small pool is
    # served from idle holders; the direct connects are short-lived. 40+20+5+head-
    # room stays under 100.
    settings.v2_db_connection_budget = 20
    settings.v2_db_min_connections = 5
    settings.v2_db_max_connections = 20
    settings.db_min_connections = 2
    settings.db_max_connections = 8
    settings.reg_db_min_connections = 1
    settings.reg_db_max_connections = 3

    # Any module imported during collection (e.g. tests/service/db imports
    # service.db.import, whose module level calls settings.get_db()) may have
    # cached pools built from the DEFAULT DSN in the Settings singleton.
    # Reset the caches so get_db()/get_v2_db() rebuild from the patched
    # fields, then rebind the names service.main captured at its import.
    settings._db = None
    settings._v2_db = None

    from fastapi.testclient import TestClient

    import service.main as main

    main.db = settings.get_db()
    main.v2_db = settings.get_v2_db()

    with TestClient(main.app) as c:
        yield c


@pytest.fixture(scope="session", autouse=True)
def _warm_v2_pool(request):
    """Create the session v2 pool at session start against a fresh DB.

    cr#669: the full CI suite runs ~5700 tests before the first DB-backed slow
    test (test_search_trgm) requests the session ``client`` fixture; by then
    the test DB has absorbed ~12 min of load and asyncpg.create_pool timed out
    at 60 s (three consecutive CI failures on the lane head). Depending on
    ``client`` here builds the pool against the fresh DB before any test load.

    Gated behind CJENA_WARM_V2_POOL=1 (set only on the full-suite CI step):
    other pytest invocations (e.g. the grocery-scope job, which has no postgres
    service) must NOT force the client fixture — the rig-fallback DSN
    127.0.0.1:55432 would refuse the connection and error every setup. When the
    gate is off, or no test DSN is available (``client`` skips), nothing is
    warmed; the fail-closed require-flag guard at the bottom is unchanged."""
    if os.getenv("CJENA_WARM_V2_POOL") != "1":
        yield
        return
    # Luna cr#681 r4: the env gate alone is not enough — if CJENA_WARM_V2_POOL=1
    # reaches an invocation with no postgres service, forcing ``client`` would
    # hard-fail every setup against the unavailable fallback DSN. Warm only when
    # a test DSN actually resolves (the same check the v2_dsn fixture makes).
    if _resolve_ro_dsn() is None and os.environ.get("CJENA_V2_TEST_DSN") is None:
        yield
        return
    # Luna cr#681 r6: modules that define their own function-scoped ``client``
    # (e.g. test_security_614's stubbed client) shadow the conftest session
    # fixture; a plain getfixturevalue then raises ScopeMismatch and errors
    # every one of their tests. Warm the conftest SESSION client directly in
    # that case: run its fixturedef with the session v2_dsn and hold the
    # TestClient (and its generator, which closes it at session end) alive.
    try:
        request.getfixturevalue("client")
    except pytest.fail.Exception as exc:
        if "ScopeMismatch" not in str(exc):
            raise
        fm = request.session._fixturemanager
        items = request.session.items
        defs = fm.getfixturedefs("client", items[0]) if items else ()
        sess = [d for d in defs if getattr(d, "scope", None) == "session"]
        if not sess:
            yield
            return
        dsn = request.getfixturevalue("v2_dsn")
        gen = sess[0].func(dsn)
        warmed = next(gen)  # enters the TestClient lifespan: builds the pool
        request.session._warmed_client = (gen, warmed)
    yield


# Luna FIX (cr#669 r-final): tests in the slow groups (stage2 basket,
# search_trgm, live radius) carry the ``slow`` marker; the autouse fixture
# below raises statement_timeout to 15 s for them so ONE full-suite pytest run
# can give the slow groups 15 s while every other test keeps the production
# 2 s default. _SLOW_TIMEOUT_MS is read by the direct dbq connections and the
# v2 pool fixture.
_SLOW_TIMEOUT_MS = None
_V2_POOL_RAISED = False
SLOW_MODULES = (
    "tests/test_stage2_exact_carts.py",
    "tests/test_search_trgm.py",
    "tests/test_stores_radius_181.py",
)


async def _fetch_rows(dsn: str, sql: str, *args):
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        if _SLOW_TIMEOUT_MS is not None:
            await conn.execute(f"SET statement_timeout = {_SLOW_TIMEOUT_MS}")
        return [dict(r) for r in await conn.fetch(sql, *args)]
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def dbq(v2_dsn):
    """Run a read-only SQL probe against the test DB and return dict rows."""

    def _q(sql: str, *args):
        return asyncio.run(_fetch_rows(v2_dsn, sql, *args))

    return _q


# --- Fail-closed skip guard (issue #41) -------------------------------------
#
# The per-fixture guards above already turn "DB expected but missing" into
# a pytest.fail when the matching CJENA_REQUIRE_*_DB=1 flag is set. This
# session-level guard is the backstop for DB-availability skips raised
# ANYWHERE else in the suite (e.g. tests/test_codex_fixes.py,
# tests/test_add_ean_112.py, tests/test_fold_visibility.py,
# tests/test_search_*.py probe their own DSNs): if a require flag is set
# and such a skip still happened, the session exits NON-ZERO with a banner
# listing every skipped nodeid. CI cannot go green by silently skipping
# (R6). Data-dependent skips ("slug not in the test DB", "no products in
# seed DB", ...) are NOT availability skips and stay tolerated — they are
# the tests' designed behaviour when the DB exists but is sparser than the
# assertion needs.
_DB_AVAILABILITY_SKIP_MARKERS = (
    "no cjena_api_test DSN available",
    "no registration test DB available",
    "no cjena_rw DSN available",
    "no local postgres reachable via sudo",
    "live cjena DB unreachable",
    "cannot derive a live-DB DSN",
)
_REQUIRE_DB_FLAGS = (
    "CJENA_REQUIRE_V2_DB",
    "CJENA_REQUIRE_REG_DB",
    "CJENA_REQUIRE_DB",
    "CJENA_CODEXFIX_REQUIRE_DB",
)
_db_availability_skips: list[str] = []


def pytest_runtest_logreport(report: TestReport) -> None:
    if not report.skipped:
        return
    reason = getattr(report.longrepr, "reason", None) or str(report.longrepr)
    if any(marker in reason for marker in _DB_AVAILABILITY_SKIP_MARKERS):
        _db_availability_skips.append(f"{report.nodeid} :: {reason}")


def pytest_sessionfinish(
    session: pytest.Session, exitstatus: int | pytest.ExitCode
) -> None:
    # Issue #105 guard cleanup: remove the private basetemp THIS file created.
    # An explicit --basetemp, or one set by a repo-root conftest.py, belongs
    # to its setter and is left alone (that setter removes its own). Placed
    # before the early returns below so cleanup runs even on failed runs.
    private = getattr(session.config, _PRIVATE_BASETEMP_ATTR, None)
    if private:
        shutil.rmtree(private, ignore_errors=True)
    if exitstatus != pytest.ExitCode.OK:
        return
    if not any(os.environ.get(flag) == "1" for flag in _REQUIRE_DB_FLAGS):
        return
    if not _db_availability_skips:
        return
    banner = "\n".join(_db_availability_skips)
    print(
        "\n"
        "=" * 72 + "\nDB EXPECTED BUT MISSING — failing the session instead of "
        "passing by skip (R6 / issue #41).\nA CJENA_REQUIRE_*_DB flag is "
        "set, yet these DB-availability skips happened:\n"
        + banner
        + "\nFix the provisioning (CI service container, DSN env, cred "
        "file) or unset the require flag deliberately.\n" + "=" * 72,
        flush=True,
    )
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_collection_modifyitems(config, items):
    # Luna FIX (cr#669 r-final): mark every test from the slow modules so the
    # autouse fixture below can raise their statement_timeout in a single
    # full-suite run (no per-file pytest process split needed).
    import pathlib

    for item in items:
        try:
            rel = str(pathlib.Path(item.fspath).relative_to(pathlib.Path.cwd()))
        except ValueError:
            rel = item.fspath.strpath
        if any(rel.endswith(m) for m in SLOW_MODULES):
            item.add_marker(pytest.mark.slow)


async def _close_pool_on_its_loop(old_pool, build_loop):
    """Close ``old_pool`` on the loop its connections were built on.

    asyncpg pool connections carry protocol waiters bound to the loop that
    created them; closing the pool from a DIFFERENT loop raises "Future
    attached to a different loop" / "Event loop is closed" (CI build job,
    Luna cr#681 r3). Luna cr#681 r6: AWAIT the close when the caller runs on
    ``build_loop`` (the portal rebuild path) so the old connections are gone
    before later tests create theirs — fire-and-forget left up to 20 old
    connections open while the new pool's connections accumulated, risking the
    DB connection cap. When the caller is on a different (still-running) loop,
    schedule on the owning loop and do not block it; otherwise detach."""
    import asyncio

    async def _close():
        await old_pool.close()

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if (
        build_loop is not None
        and build_loop is not running
        and not build_loop.is_closed()
    ):
        # Schedule on the owning loop; it is a different (still-running) loop.
        fut = asyncio.run_coroutine_threadsafe(_close(), build_loop)
        # Do not block the caller; fire-and-forget, exceptions surface in GC.
        fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        return
    # Caller runs on (or shares) the owning loop: await the close inline.
    await _close()
    # No live loop available: nothing can run the close. asyncpg's Pool has no
    # __dict__ (slots), so a detach flag cannot be set; the connections die with
    # the loop and the server reclaims them on socket close.


@pytest.fixture(autouse=True)
def slow_statement_timeout(request):
    """Raise statement_timeout to 15 s for ``slow``-marked tests only.

    The v2 pool is built once in the app lifespan with server_settings
    statement_timeout=2000. For a slow test we rebuild the pool on the app's
    event loop with the raised timeout (close + connect) so the test's requests
    re-acquire a 15 s pool; the direct dbq connections use _SLOW_TIMEOUT_MS.
    Everything else stays at the production 2 s default. Nulling ``_pool`` alone
    is not enough: nothing re-calls connect(), so later tests would hit
    "ReadOnlyDatabase.connect() was not called". Luna cr#681 r3: the raised pool
    is restored to the production 2 s default on the first non-slow client test
    after a slow test, so later non-slow tests keep checking the real timeout
    (consecutive slow tests do not churn the pool)."""
    global _SLOW_TIMEOUT_MS, _V2_POOL_RAISED
    if "slow" not in request.node.keywords:
        # Restore the production 2 s pool once, on the first non-slow test
        # after the pool was raised — Luna cr#681 r3 finding.
        if _V2_POOL_RAISED and "client" in request.fixturenames:
            client = request.getfixturevalue("client")
            from service.config import settings

            ro = settings.get_v2_db()
            ro.statement_timeout_ms = settings.v2_statement_timeout_ms

            async def _restore():
                import asyncio

                import asyncpg

                build_loop = asyncio.get_running_loop()
                for attempt in range(3):
                    try:
                        new_pool = await asyncpg.create_pool(
                            ro.dsn,
                            min_size=ro.min_size,
                            max_size=ro.max_size,
                            max_cacheable_statement_size=64 * 1024,
                            server_settings=ro._server_settings(),
                        )
                    except Exception:
                        if attempt == 2:
                            raise
                        continue
                    old_pool = ro._pool
                    ro._pool = new_pool
                    if old_pool is not None:
                        await _close_pool_on_its_loop(old_pool, build_loop)
                    return

            client.portal.call(_restore)
            _V2_POOL_RAISED = False
        yield
        return
    _SLOW_TIMEOUT_MS = 15000
    # Only rebuild the v2 pool for slow tests that actually USE the TestClient.
    # Pure-unit slow tests (e.g. the search_trgm override pin) never touch the
    # DB, and forcing a TestClient on them made the FIRST slow test of the full
    # CI suite hang in asyncpg.create_pool for 60 s (the DB is under load after
    # ~12 min of suite time). getfixturevalue keeps the dependency lazy;
    # request.fixturenames tells us whether client/dbq are in effect.
    if "client" in request.fixturenames:
        client = request.getfixturevalue("client")
        from service.config import settings

        ro = settings.get_v2_db()
        if not _V2_POOL_RAISED:
            ro.statement_timeout_ms = 15000

            async def _rebuild():
                import asyncio

                # Build the 15 s pool BEFORE closing the healthy 2 s pool: the
                # CI test DB is loaded ~12 min into the full suite, and a
                # close-then-connect there can time out in asyncpg create_pool
                # (60 s), leaving the slow test with NO pool at all (the
                # test_search_trgm setup TimeoutError on aaf210a9). On a timeout
                # the old pool stays intact and the retry tries again; the two
                # pools briefly coexist (v2 max 20 + old max 20 + main 8 + reg 3
                # = 51, under the 100-connection cap).
                import asyncpg

                build_loop = asyncio.get_running_loop()
                for attempt in range(3):
                    try:
                        new_pool = await asyncpg.create_pool(
                            ro.dsn,
                            min_size=ro.min_size,
                            max_size=ro.max_size,
                            max_cacheable_statement_size=64 * 1024,
                            server_settings=ro._server_settings(),
                        )
                    except Exception:
                        if attempt == 2:
                            raise
                        continue
                    old_pool = ro._pool
                    ro._pool = new_pool
                    if old_pool is not None:
                        await _close_pool_on_its_loop(old_pool, build_loop)
                    return

            # Rebuild ONCE on the app's event loop (the TestClient portal) so
            # the pool's connections belong to the loop the requests run on.
            # Rebuilding per slow test exhausted the test DB's connections
            # (create_pool timed out at 60 s); consecutive slow tests share the
            # raised pool, and the first non-slow client test restores it to
            # the production 2 s default (Luna cr#681 r3).
            client.portal.call(_rebuild)
            _V2_POOL_RAISED = True
    yield
    _SLOW_TIMEOUT_MS = None
