"""AI0-ENRICH#9 (cjena-crawler#337, epic #305): readers for the reviewed
enrichment tables.

Red-first discipline: these tests are written BEFORE
``service/ai_enrichment.py`` exists; every test fails on import
(ModuleNotFoundError) and goes green with the loader. They pin the
behaviours the ticket mandates:

* the cached loader reads ``cjena.ai_product_enrichment`` /
  ``cjena.ai_synonyms`` WHEN PRESENT, falls back to the #296
  comma-separated ``products.csv`` (names only), then to nothing — never
  an exception, never a guess;
* precedence manual (source=human) > reviewed > raw;
* only approved content is visible: names with review_status reviewed /
  auto_validated; synonyms additionally restricted to the #333 kind
  allowlist (synonym, colloquial, brand_alias). proposed / quarantined /
  rejected / rolled_back never surface;
* deterministic ties (conflicting batches), NULL display names skipped,
  unglobal EAN keys skipped, leading zeros keyed stripped / value
  preserved, Croatian diacritics preserved UTF-8;
* rollback by review_status leaves no stale batch after cache
  invalidation;
* the hot lookup path (``lookup_reviewed_name`` / ``lookup_synonym``)
  performs no DB, filesystem or network work after preload.

DB tests run against a throwaway postgres container (the exception-safe
``_ScratchPg`` pattern from ``tests/ai0/test_migration_336.py`` and
``tests/ai0/test_publish.py`` on lane/ai0-publish-333 / PR #558: 90 s
readiness window with a unix-socket poll BEFORE every psql call,
fresh-container retry on startup/seed failure, container cleanup on
startup failure). When docker is unavailable they skip with a reason;
the pure-python caching / precedence tests still run.
"""

import csv
import io
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

import service.ai_enrichment as ai_enrichment
import service.enrichment_names

REPO_ROOT = __file__.rsplit("/tests/", 1)[0]
MIGRATION = f"{REPO_ROOT}/service/db/migrations/2026-12-11_ai_enrichment.sql"
IMAGE = "postgres:16-alpine"


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return (
            subprocess.run(
                ["docker", "info"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


needs_docker = pytest.mark.skipif(
    not _docker_available(), reason="docker unavailable for scratch postgres"
)


class _ScratchPg:
    """Throwaway postgres container; postgres is superuser inside, host
    untouched. Mirrors the guide's pg_virtualenv semantics and the
    exception-safe pattern of tests/ai0/test_migration_336.py."""

    def __init__(self, name, image=IMAGE, attempts=180, delay=0.5):
        self.name = name
        try:
            subprocess.check_call(
                [
                    "docker",
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    name,
                    "-e",
                    "POSTGRES_HOST_AUTH_METHOD=trust",
                    image,
                ],
                stdout=subprocess.DEVNULL,
            )
            for _ in range(attempts):
                try:
                    # Poll the container's postgres socket BEFORE psql: the
                    # entrypoint only binds it once the server accepts
                    # connections, and a psql call before that fails with
                    # 'connection to server on socket ... No such file or
                    # directory' / 'FATAL: the database system is shutting
                    # down' (the CI readiness race at e3602f35, proven fix
                    # on PR #558 tests/ai0/test_publish.py::_ScratchPg).
                    self._wait_socket()
                    self.sql("SELECT 1")
                    break
                except (subprocess.CalledProcessError, OSError):
                    time.sleep(delay)
            else:
                raise RuntimeError(f"container {name} never became ready")
        except BaseException:
            # Startup failed before the fixture could ever yield, so the
            # fixture teardown never runs: remove the container here so a
            # failed startup never leaks a running (--rm) container.
            self._remove()
            raise

    def _wait_socket(self):
        """Block until the container's postgres unix socket exists; raises
        ``subprocess.CalledProcessError`` while it does not, which the
        readiness loop above retries."""
        subprocess.check_call(
            [
                "docker",
                "exec",
                self.name,
                "test",
                "-S",
                "/run/postgresql/.s.PGSQL.5432",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _remove(self):
        subprocess.call(
            ["docker", "rm", "-f", self.name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def sql(self, statement):
        return subprocess.check_output(
            [
                "docker",
                "exec",
                "-i",
                self.name,
                "psql",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-c",
                statement,
            ],
            text=True,
        ).strip()

    def sql_csv(self, statement):
        """Run a SELECT and return proper CSV (header row + quoted rows)."""
        return subprocess.check_output(
            [
                "docker",
                "exec",
                "-i",
                self.name,
                "psql",
                "-X",
                "--csv",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-c",
                statement,
            ],
            text=True,
        )

    def apply(self, path):
        with open(path, "rb") as fh:
            subprocess.check_call(
                [
                    "docker",
                    "exec",
                    "-i",
                    self.name,
                    "psql",
                    "-X",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-U",
                    "postgres",
                    "-d",
                    "postgres",
                    "-f",
                    "-",
                ],
                stdin=fh,
                stdout=subprocess.DEVNULL,
            )

    def stop(self):
        subprocess.call(["docker", "stop", self.name], stdout=subprocess.DEVNULL)


def _pg_fetch(pg):
    """Build the loader's ``fetch(sql) -> list[dict]`` contract on psql CSV.

    A missing table makes psql exit non-zero (ON_ERROR_STOP=1), which is
    exactly the 'table absent / loader unavailable' degradation the loader
    must survive.
    """

    def fetch(sql):
        out = pg.sql_csv(sql)
        return list(csv.DictReader(io.StringIO(out)))

    return fetch


def test_scratch_pg_readiness_loop_polls_socket_before_psql(monkeypatch):
    """Proof for the e3602f35 CI readiness race (the #558 pattern): the
    ``_ScratchPg`` readiness loop must poll the container's postgres unix
    socket (``docker exec ... test -S``) BEFORE any psql call, and retry
    the poll while the socket is not up yet. Fake docker, no container:
    the FIRST socket probe fails (socket absent — the CI race window),
    the loop retries, the SECOND probe succeeds, and psql ``SELECT 1``
    runs only after that. Pure python — runs without docker."""
    calls: list[list[str]] = []
    probes = {"n": 0}

    def fake_check_call(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "exec"] and "test" in cmd:
            probes["n"] += 1
            if probes["n"] == 1:
                # The CI race: the socket is not bound yet.
                raise subprocess.CalledProcessError(1, cmd)
        return 0

    def fake_check_output(cmd, **kwargs):
        calls.append(list(cmd))
        return "1\n"

    def fake_call(cmd, **kwargs):
        calls.append(list(cmd))
        return 0

    monkeypatch.setattr(subprocess, "check_call", fake_check_call)
    monkeypatch.setattr(subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(subprocess, "call", fake_call)

    pg = _ScratchPg("ai0-337-readiness-probe", delay=0)

    # docker run started the container ...
    assert calls[0][:2] == ["docker", "run"]
    # ... then the socket probe: the FIRST probe failed (socket absent),
    # the loop retried and the SECOND probe succeeded ...
    probe_indices = [
        i for i, c in enumerate(calls) if c[:2] == ["docker", "exec"] and "test" in c
    ]
    assert len(probe_indices) == 2
    # ... and psql ran only AFTER a successful probe, never before.
    psql_index = next(i for i, c in enumerate(calls) if "psql" in c)
    assert probe_indices[0] < psql_index
    assert probe_indices[1] < psql_index
    # The probe checks the container's postgres socket path.
    assert "-S" in calls[probe_indices[1]]
    assert "/run/postgresql/.s.PGSQL.5432" in calls[probe_indices[1]]
    assert pg.name == "ai0-337-readiness-probe"


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_cache():
    """Isolate every test from the process-level cache."""
    ai_enrichment.invalidate_cache()
    yield
    ai_enrichment.invalidate_cache()


def _start_pg(name_prefix: str, prepare, attempts: int = 3):
    """Start a scratch postgres and run ``prepare(scratch)``; on any
    startup/seed failure (including a container whose postgres dies under
    host load after readiness) retry with a FRESH container. The last
    failure re-raises."""
    for attempt in range(attempts):
        scratch = _ScratchPg(f"{name_prefix}-{uuid.uuid4().hex[:8]}")
        try:
            prepare(scratch)
            return scratch
        except BaseException:  # noqa: BLE001 - retry with fresh pg
            scratch._remove()
            if attempt == attempts - 1:
                raise


@pytest.fixture(scope="module")
def pg_applied():
    def prepare(scratch):
        scratch.apply(MIGRATION)
        _seed_names(scratch)
        _seed_synonyms(scratch)

    scratch = _start_pg("ai0-337-applied", prepare)
    yield scratch
    scratch.stop()


@pytest.fixture(scope="module")
def pg_bare():
    """A scratch postgres WITHOUT the migration: cjena.ai_* tables absent."""
    scratch = _start_pg("ai0-337-bare", lambda s: None)
    yield scratch
    scratch.stop()


# --------------------------------------------------------------------------
# Seed data (shared by the pure-python and the docker DB tests)
# --------------------------------------------------------------------------

#: The #296 fallback file shape (comma-separated, per the ENRICHED guide:
#: products.csv, NOT a TSV). Row 1 shares the EAN of the DB human row (the
#: DB must win); row 2 is a raw-only key.
FALLBACK_CSV = """barcode,brand,name,unit,quantity
3850002950337,CSVBrand,CSV Nektar Jabuka,L,1.00
3850111000001,CSV Only,CSV Raw Artikal,L,1.00
"""

MALFORMED_CSV = "barcode,name\n3850002950337,No Brand Column\n"


def name_row(ean, display, brand, source, status, batch, row_id):
    """One enrichment row in the psql-CSV shape the fetch contract yields
    (NULLs arrive as empty strings)."""
    return {
        "ean": ean,
        "display_name": display,
        "brand": brand or "",
        "source": source,
        "review_status": status,
        "batch_id": batch,
        "id": str(row_id),
    }


def synonym_row(term, kind, target, source, status, batch, row_id):
    return {
        "term": term,
        "kind": kind,
        "target": target,
        "source": source,
        "review_status": status,
        "batch_id": batch,
        "id": str(row_id),
    }


#: Manual row: source=human outranks every other tier.
ROW_MANUAL = name_row(
    "3850002950337",
    "Dječja hrana Čokolino 500 g",
    "Podravka",
    "human",
    "reviewed",
    "b1",
    1,
)
#: Conflicting batches, same key, same tier: the later batch wins, and the
#: winner must not depend on row order.
ROW_CONFLICT_OLD = name_row(
    "3859999000001", "Stari naziv", "Tisak", "rule", "reviewed", "b1", 2
)
ROW_CONFLICT_NEW = name_row(
    "3859999000001", "Novi naziv", "Tisak", "rule", "reviewed", "b2", 3
)
ROW_AUTO = name_row(
    "3850002950338",
    "Auto Validated Artikal",
    "",
    "ai_proposal",
    "auto_validated",
    "b1",
    4,
)
ROW_ROLLED_BACK = name_row(
    "3850002950339", "Rollback Artikal", "", "rule", "rolled_back", "b1", 5
)
ROW_QUARANTINED = name_row(
    "3850002950340",
    "Quarantine Artikal",
    "",
    "ai_proposal",
    "quarantined",
    "b1",
    6,
)
ROW_PROPOSED = name_row(
    "3850002950341",
    "Proposed Artikal",
    "",
    "ai_proposal",
    "proposed",
    "b1",
    7,
)
ROW_REJECTED = name_row(
    "3850002950342", "Rejected Artikal", "", "rule", "rejected", "b1", 8
)
ROW_NULL_NAME = name_row(
    "3850002950343", "", "Null Brand", "human", "reviewed", "b1", 9
)
ROW_LEADING_ZERO = name_row(
    "03850002950344",
    "Nulta Nulta Artikal",
    "Zlic",
    "human",
    "reviewed",
    "b1",
    10,
)
ROW_NO_GLOBAL_KEY = name_row(
    "chain:999", "Chain Internal Artikal", "", "rule", "reviewed", "b1", 11
)
#: Target of the docker rollback-drill test (dedicated EAN, never asserted
#: elsewhere).
ROW_ROLLBACK_DRILL = name_row(
    "3850002950999",
    "Rollback Drill Artikal",
    "Drill",
    "human",
    "reviewed",
    "b1",
    12,
)

NAME_ROWS = [
    ROW_MANUAL,
    ROW_CONFLICT_OLD,
    ROW_CONFLICT_NEW,
    ROW_AUTO,
    ROW_ROLLED_BACK,
    ROW_QUARANTINED,
    ROW_PROPOSED,
    ROW_REJECTED,
    ROW_NULL_NAME,
    ROW_LEADING_ZERO,
    ROW_NO_GLOBAL_KEY,
    ROW_ROLLBACK_DRILL,
]

SYN_ROW_MLIJEKO = synonym_row(
    "mlijeko", "synonym", "mlijeko", "human", "reviewed", "b1", 1
)
SYN_ROW_COKOLINO = synonym_row(
    "ćokolino", "colloquial", "čokolino", "human", "reviewed", "b1", 2
)
SYN_ROW_PODRAVKA = synonym_row(
    "podravka", "brand_alias", "podravka", "rule", "auto_validated", "b1", 3
)
SYN_ROW_BAD_KIND = synonym_row("junkkind", "other", "x", "human", "reviewed", "b1", 4)
SYN_ROW_QUARANTINED = synonym_row(
    "quarterm", "synonym", "q", "ai_proposal", "quarantined", "b1", 5
)
SYN_ROW_PROPOSED = synonym_row(
    "propterm", "synonym", "p", "ai_proposal", "proposed", "b1", 6
)
SYN_ROW_ROLLED_BACK = synonym_row(
    "rbterm", "synonym", "r", "rule", "rolled_back", "b1", 7
)
SYN_ROW_REJECTED = synonym_row("rejterm", "synonym", "j", "rule", "rejected", "b1", 8)

SYN_ROWS = [
    SYN_ROW_MLIJEKO,
    SYN_ROW_COKOLINO,
    SYN_ROW_PODRAVKA,
    SYN_ROW_BAD_KIND,
    SYN_ROW_QUARANTINED,
    SYN_ROW_PROPOSED,
    SYN_ROW_ROLLED_BACK,
    SYN_ROW_REJECTED,
]


def _seed_names(pg):
    values = []
    for row in NAME_ROWS:
        display = "NULL" if not row["display_name"] else f"'{row['display_name']}'"
        brand = "NULL" if not row["brand"] else f"'{row['brand']}'"
        values.append(
            f"('{row['batch_id']}','{row['ean']}',{display},{brand},"
            f"'{row['source']}','{row['review_status']}')"
        )
    pg.sql(
        "INSERT INTO cjena.ai_product_enrichment "
        "(batch_id, ean, display_name, brand, source, review_status) VALUES "
        + ",".join(values)
    )


def _seed_synonyms(pg):
    values = ",".join(
        f"('{r['batch_id']}','{r['term']}','{r['kind']}','{r['target']}',"
        f"'{r['source']}','{r['review_status']}')"
        for r in SYN_ROWS
    )
    pg.sql(
        "INSERT INTO cjena.ai_synonyms "
        "(batch_id, term, kind, target, source, review_status) VALUES " + values
    )


class _FakeFetch:
    """Pure-python fetch double: dispatches on the table named in the SQL
    and counts every call (the no-I/O-after-preload proof)."""

    def __init__(self, names: list[dict], synonyms: list[dict]) -> None:
        self.names = names
        self.synonyms = synonyms
        self.calls: list[str] = []

    def __call__(self, sql: str) -> list[dict]:
        self.calls.append(sql)
        if "ai_synonyms" in sql:
            return list(self.synonyms)
        return list(self.names)


def fake_fetch(names=None, synonyms=None) -> _FakeFetch:
    return _FakeFetch(
        NAME_ROWS if names is None else names,
        SYN_ROWS if synonyms is None else synonyms,
    )


def write_csv(tmp_path, content=FALLBACK_CSV, name="products.csv"):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# Pure-python: precedence, visibility, caching, hot path (no docker)
# --------------------------------------------------------------------------


def test_precedence_manual_beats_reviewed_beats_raw(tmp_path):
    """manual (source=human) > reviewed > raw CSV fallback, per key."""
    fetch = fake_fetch()
    table = ai_enrichment.load_reviewed_names(fetch, csv_path=write_csv(tmp_path))
    # Manual row wins over the CSV row sharing the same EAN.
    assert table["3850002950337"].display_name == "Dječja hrana Čokolino 500 g"
    assert table["3850002950337"].tier == "manual"
    assert table["3850002950337"].brand == "Podravka"
    # Conflicting reviewed batches: the later batch wins deterministically.
    assert table["3859999000001"].display_name == "Novi naziv"
    assert table["3859999000001"].batch_id == "b2"
    # auto_validated is visible, ranked below reviewed.
    assert table["3850002950338"].tier == "auto_validated"
    # Raw-only key comes from the #296 CSV fallback.
    assert table["3850111000001"].tier == "raw"
    assert table["3850111000001"].display_name == "CSV Raw Artikal"
    # No record anywhere: the key is simply absent.
    assert "3850002950341" not in table


def test_invisible_statuses_never_surface(tmp_path):
    """proposed / quarantined / rejected / rolled_back rows are invisible."""
    table = ai_enrichment.load_reviewed_names(
        fake_fetch(), csv_path=write_csv(tmp_path, "")
    )
    for ean in (
        "3850002950339",  # rolled_back
        "3850002950340",  # quarantined
        "3850002950341",  # proposed
        "3850002950342",  # rejected
    ):
        assert ean not in table, f"{ean} surfaced an invisible row"
    # The visible ones do surface.
    assert "3850002950337" in table
    assert "3859999000001" in table


def test_conflicting_batches_are_order_independent(tmp_path):
    """Same key in conflicting batches: deterministic winner, never the
    input order."""
    first = ai_enrichment.load_reviewed_names(
        fake_fetch(names=[ROW_CONFLICT_NEW, ROW_CONFLICT_OLD]),
        csv_path=write_csv(tmp_path),
    )
    ai_enrichment.invalidate_cache()
    second = ai_enrichment.load_reviewed_names(
        fake_fetch(names=[ROW_CONFLICT_OLD, ROW_CONFLICT_NEW]),
        csv_path=write_csv(tmp_path),
    )
    assert first["3859999000001"] == second["3859999000001"]
    assert first["3859999000001"].display_name == "Novi naziv"


def test_null_display_name_is_skipped_not_guessed(tmp_path):
    """A row with NULL/empty display_name surfaces nothing for its key."""
    table = ai_enrichment.load_reviewed_names(
        fake_fetch(names=[ROW_NULL_NAME]), csv_path=write_csv(tmp_path, "")
    )
    assert "3850002950343" not in table


def test_leading_zero_ean_keyed_stripped_value_preserved(tmp_path):
    """Leading zeros are stripped in the KEY (global_ean_key), preserved in
    the published value."""
    table = ai_enrichment.load_reviewed_names(
        fake_fetch(names=[ROW_LEADING_ZERO]), csv_path=write_csv(tmp_path, "")
    )
    assert "3850002950344" in table
    assert "03850002950344" not in table
    assert table["3850002950344"].display_name == "Nulta Nulta Artikal"


def test_unglobal_ean_key_rows_skipped(tmp_path):
    """'chain:999'-style codes carry no global key and never enter."""
    table = ai_enrichment.load_reviewed_names(
        fake_fetch(names=[ROW_NO_GLOBAL_KEY]), csv_path=write_csv(tmp_path, "")
    )
    assert table == {}


def test_diacritics_preserved_utf8(tmp_path):
    """Croatian diacritics survive the read path byte-for-byte."""
    table = ai_enrichment.load_reviewed_names(
        fake_fetch(), csv_path=write_csv(tmp_path)
    )
    syns = ai_enrichment.load_synonyms(fake_fetch())
    assert table["3850002950337"].display_name == "Dječja hrana Čokolino 500 g"
    assert syns["ćokolino"].target == "čokolino"


def test_malformed_fallback_yields_empty_not_guesses(tmp_path):
    """A malformed CSV (missing required column) yields no raw rows."""
    table = ai_enrichment.load_reviewed_names(
        fake_fetch(names=[]), csv_path=write_csv(tmp_path, MALFORMED_CSV)
    )
    assert table == {}


def test_unavailable_loader_and_absent_table_yield_empty(tmp_path):
    """fetch=None (loader unavailable) + absent CSV -> empty, never an
    exception."""
    table = ai_enrichment.load_reviewed_names(
        None, csv_path=tmp_path / "no-such-products.csv"
    )
    assert table == {}
    assert ai_enrichment.load_synonyms(None) == {}


def test_cache_same_object_until_invalidate_or_refresh(tmp_path):
    """Cached: one read per process; invalidate/refresh replaces the whole
    snapshot (atomic replacement, never an in-place mutation)."""
    csv_path = write_csv(tmp_path)
    fetch = fake_fetch()
    first = ai_enrichment.load_reviewed_names(fetch, csv_path=csv_path)
    second = ai_enrichment.load_reviewed_names(fetch, csv_path=csv_path)
    assert first is second
    assert len(fetch.calls) == 1
    ai_enrichment.invalidate_cache()
    third = ai_enrichment.load_reviewed_names(fetch, csv_path=csv_path)
    assert third is not first
    assert len(fetch.calls) == 2
    fourth = ai_enrichment.load_reviewed_names(fetch, refresh=True, csv_path=csv_path)
    assert fourth is not third
    assert len(fetch.calls) == 3


def test_lookup_path_does_no_db_fs_or_network_work_after_preload(tmp_path, monkeypatch):
    """The hot path is pure dict lookups: after preload, no fetch (DB), no
    file open (filesystem), no socket (network)."""
    csv_path = write_csv(tmp_path)
    fetch = fake_fetch()
    ai_enrichment.load_reviewed_names(fetch, csv_path=csv_path)
    ai_enrichment.load_synonyms(fetch)
    calls_after_preload = len(fetch.calls)

    def _boom(*args, **kwargs):
        raise AssertionError("I/O touched after preload")

    monkeypatch.setattr(Path, "open", _boom)
    monkeypatch.setattr(service.enrichment_names, "_read_table", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)

    for _ in range(50):
        hit = ai_enrichment.lookup_reviewed_name("3850002950337")
        assert hit is not None and hit.display_name.startswith("Dječja")
        syn = ai_enrichment.lookup_synonym("ćokolino")
        assert syn is not None and syn.target == "čokolino"
    assert len(fetch.calls) == calls_after_preload  # zero new DB work
    # Unknown keys and unglobal codes degrade to None, never raise.
    assert ai_enrichment.lookup_reviewed_name("9999999999999") is None
    assert ai_enrichment.lookup_reviewed_name("chain:1") is None
    assert ai_enrichment.lookup_synonym("nepostoji") is None


def test_synonym_kind_allowlist_and_visibility(tmp_path):
    """Only the #333 kinds (synonym, colloquial, brand_alias) and approved
    statuses (reviewed, auto_validated) are visible."""
    syns = ai_enrichment.load_synonyms(fake_fetch())
    assert set(syns) == {"mlijeko", "ćokolino", "podravka"}
    assert syns["mlijeko"].target == "mlijeko"
    assert syns["ćokolino"].kind == "colloquial"
    assert syns["podravka"].review_status == "auto_validated"
    # kind='other' and the invisible statuses never surface.
    for term in ("junkkind", "quarterm", "propterm", "rbterm", "rejterm"):
        assert term not in syns


def test_to_enrichment_matches_296_tuple_shape(tmp_path):
    """The RC7 display_name hook consumes the #296 (brand, name) shape."""
    table = ai_enrichment.load_reviewed_names(
        fake_fetch(names=[ROW_MANUAL]), csv_path=write_csv(tmp_path, "")
    )
    assert table["3850002950337"].to_enrichment() == (
        "Podravka",
        "Dječja hrana Čokolino 500 g",
    )


# --------------------------------------------------------------------------
# Docker DB tests: table present / absent, rollback, real schema
# --------------------------------------------------------------------------


@needs_docker
def test_db_precedence_and_visibility(pg_applied, tmp_path):
    """End-to-end against the real migrated schema: manual > reviewed >
    raw, invisible statuses hidden, NULL skipped, leading zeros keyed."""
    fetch = _pg_fetch(pg_applied)
    table = ai_enrichment.load_reviewed_names(fetch, csv_path=write_csv(tmp_path))
    # Manual DB row beats the CSV row sharing the EAN.
    assert table["3850002950337"].display_name == "Dječja hrana Čokolino 500 g"
    assert table["3850002950337"].tier == "manual"
    # Conflicting batches: later batch wins.
    assert table["3859999000001"].display_name == "Novi naziv"
    # auto_validated visible below reviewed.
    assert table["3850002950338"].tier == "auto_validated"
    # Invisible statuses never surface.
    for ean in (
        "3850002950339",
        "3850002950340",
        "3850002950341",
        "3850002950342",
    ):
        assert ean not in table
    # NULL display_name skipped; leading-zero EAN keyed stripped.
    assert "3850002950343" not in table
    assert "3850002950344" in table
    # Raw-only key from the CSV fallback.
    assert table["3850111000001"].tier == "raw"


@needs_docker
def test_db_absent_falls_back_to_csv(pg_bare, tmp_path):
    """Table absent (no migration applied): the loader degrades to the
    #296 CSV, never an exception."""
    fetch = _pg_fetch(pg_bare)
    table = ai_enrichment.load_reviewed_names(fetch, csv_path=write_csv(tmp_path))
    # No table: every CSV key surfaces at the raw tier (nothing outranks it).
    assert set(table) == {"3850002950337", "3850111000001"}
    assert table["3850111000001"].tier == "raw"
    assert table["3850111000001"].display_name == "CSV Raw Artikal"
    assert table["3850002950337"].tier == "raw"
    assert table["3850002950337"].display_name == "CSV Nektar Jabuka"


@needs_docker
def test_db_rollback_leaves_no_stale_batch(pg_applied, tmp_path):
    """Rollback drill (#338 contract): after review_status='rolled_back'
    and cache invalidation, the stale batch never resurfaces."""
    csv_path = write_csv(tmp_path, "")
    fetch = _pg_fetch(pg_applied)
    first = ai_enrichment.load_reviewed_names(fetch, csv_path=csv_path)
    assert "3850002950999" in first
    pg_applied.sql(
        "UPDATE cjena.ai_product_enrichment SET review_status='rolled_back' "
        "WHERE ean='3850002950999'"
    )
    ai_enrichment.invalidate_cache()
    second = ai_enrichment.load_reviewed_names(fetch, csv_path=csv_path)
    assert "3850002950999" not in second
    # The rest of the table survived the rollback untouched.
    assert "3850002950337" in second


@needs_docker
def test_db_synonyms_from_real_schema(pg_applied):
    """Synonyms read the real cjena.ai_synonyms: kind allowlist + approved
    statuses only; diacritics preserved."""
    syns = ai_enrichment.load_synonyms(_pg_fetch(pg_applied))
    assert set(syns) == {"mlijeko", "ćokolino", "podravka"}
    assert syns["ćokolino"].target == "čokolino"
    assert syns["podravka"].kind == "brand_alias"


@needs_docker
def test_db_synonyms_absent_yields_empty(pg_bare):
    """No synonym file fallback exists: an absent table yields {}."""
    assert ai_enrichment.load_synonyms(_pg_fetch(pg_bare)) == {}
