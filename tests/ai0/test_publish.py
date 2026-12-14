"""Tests for scripts/ai0/publish.py — cjena-crawler#333 (AI0-ENRICH#5).

The publisher sits AFTER the #332 gate: it verifies the batch approval
(the trusted review artifact digest, both evaluation sets, the RC1/2/3/7
scoreboard, protected-field equality and the #338 rollback proof), then
transactionally upserts the allowlisted projection into the #551 tables
(``cjena.ai_product_enrichment``, ``cjena.ai_synonyms``,
``cjena.ai_store_names``) and atomically replaces the #296 fallback
(``products.csv``) and the RC3 report (``pack_conflicts.csv``) beside
their destinations.

Binding contracts pinned here (issue #333 + the two parent DECISIONs):

* ``products.csv`` is the #296 comma-delimited format
  ``barcode,brand,name,unit,quantity`` — RAW name/brand/unit/quantity,
  EAN bytes preserved, Croatian diacritics kept UTF-8 (never stripped);
* the DB rows carry ``source='ai_proposal'`` + ``review_status='reviewed'``
  with the full #8 provenance (batch_id, model_id, prompt_version,
  validator_version, reviewed_by, reviewed_at, product_kind_class,
  search_exclusions);
* manual (``human``) and earlier-reviewed rows win: an AI0 row for the
  same natural identity is skipped, and a same-batch replay creates zero
  duplicates (check + writes serialized in one transaction);
* two approved entries with the SAME EAN in one batch collapse to ONE
  reviewed row per barcode (the first approved occurrence wins) in both
  the DB transaction and ``products.csv`` — no duplicate barcode rows,
  no unique-EAN duplicate-key failure (Luna finding on #333, head
  802f3de2);
* a second-table DB failure rolls the WHOLE transaction back;
* a file-replacement failure leaves the destination at its exact prior
  bytes (staged file beside the destination, atomic replace);
* a changed artifact byte (one appended newline) or missing holdout
  evidence voids the batch: zero writes;
* ``quarantined`` writes nothing; ``rc3_report`` writes ONLY
  ``pack_conflicts.csv`` (batch_id,work_key,ean,reason — no notes);
* ``ambiguous`` product kind never publishes; a Cyrillic-``а`` branch
  slug fails slug validation and never reaches ``ai_store_names``.

DB tests run against a throwaway postgres container (mirrors
``tests/ai0/test_migration_336.py``'s ``_ScratchPg``, readiness window
90 s with a socket poll before every psql call, fresh-container retry on
startup/seed failure, exception-safe cleanup); they skip with a reason when docker is
unavailable, and the pure-python parts (file output, evidence gate,
fake-conn rollback) always run.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from scripts.ai0.publish import publish
from scripts.ai0.sample_review import (
    _derive_leaf_parent,
    _derive_pack_family,
    _stratum_key,
    make_packet,
)
from scripts.ai0.validate import batch_sha256
from service.enrichment_names import (
    enrichment_names_table,
    reset_enrichment_names_cache,
)

# The ticket fixture values (tests/ai0/test_validate.py:41-102).
from test_validate import GOOD_PROVENANCE, VALID_EAN, make_proposal, make_row

IMAGE = "postgres:16-alpine"
REVIEWED_AT = "2026-12-10T12:00:00Z"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def reviewed_provenance() -> dict[str, Any]:
    provenance = dict(GOOD_PROVENANCE)
    provenance.update(
        {
            "review_status": "reviewed",
            "reviewed_by": "reviewer-1",
            "reviewed_at": REVIEWED_AT,
        }
    )
    return provenance


def make_entry(**over: Any) -> dict[str, Any]:
    """One validated entry in the shape ``validate()`` + the #329 row
    produce: the raw row fields, the reviewed proposal and the routing
    verdict. Provenance is ``reviewed`` with a reviewer and timestamp."""
    row = make_row()
    proposal = over.pop("proposal", None)
    if proposal is None:
        proposal = make_proposal()
    proposal = dict(proposal)
    proposal["provenance"] = reviewed_provenance()
    entry: dict[str, Any] = {
        "chain": row["chain"],
        "category": row["category"],
        "confidence": proposal.get("confidence", 0.95),
        "route": "publish_candidate",
        "work_key": row["work_key"],
        "raw_name": row["raw_name"],
        "proposal": proposal,
        "ean": row["ean"],
        "unit": row["unit"],
        "quantity": row["quantity"],
        "brand": row["brand"],
    }
    entry.update(over)
    return entry


def stratum_of(entry: dict[str, Any]) -> str:
    # cr#589: the four-axis stratum key, derived the same way
    # ``make_packet`` derives it for an entry carrying no explicit axis
    # fields (leaf_parent from the category, source "unknown", pack
    # family from the pack evidence).
    proposal = entry.get("proposal")
    return _stratum_key(
        entry["chain"],
        entry["category"],
        _derive_leaf_parent(entry.get("category")),
        "unknown",
        _derive_pack_family(entry, proposal),
    )


def make_decisions(entries: list[dict[str, Any]], digest: str) -> list[dict[str, Any]]:
    return [
        {
            "stratum": stratum_of(entry),
            "identity": entry["work_key"],
            "accepted": True,
            "bound_sha256": digest,
        }
        for entry in entries
    ]


def make_evidence(
    packet: Any,
    batch_id: str = GOOD_PROVENANCE["batch_id"],
    **eval_over: Any,
) -> dict[str, Any]:
    """The batch-evidence record: the exact reviewed artifact bytes plus
    the synthetic evaluation evidence (both sets, scoreboard, protected
    fields, rollback proof) and the verified batch identifier."""
    evaluation: dict[str, Any] = {
        "reference": {"sha256": "r" * 64, "n": 120},
        "holdout": {"sha256": "h" * 64, "n": 80},
        "scoreboard": {
            "rc1": {"before": 0.90, "after": 0.91},
            "rc2": {"before": 0.88, "after": 0.89},
            "rc3": {"before": 0.95, "after": 0.95},
            "rc7": {"before": 0.92, "after": 0.93},
        },
        "protected_equal": True,
        "rollback_proven": True,
    }
    evaluation.update(eval_over)
    return {
        "batch_evidence": {
            "packet_jsonl": packet.jsonl,
            "packet_sha256": packet.sha256,
            "batch_id": batch_id,
            "evaluation": evaluation,
        }
    }


def run_publish(entries, decisions, out_dir, **kw):
    return asyncio.run(publish(entries, decisions, out_dir, **kw))


# ---------------------------------------------------------------------------
# Scratch postgres (mirrors tests/ai0/test_migration_336.py::_ScratchPg)
# ---------------------------------------------------------------------------


class _ScratchPg:
    """Throwaway postgres container with a host port for asyncpg; postgres
    is superuser inside, host untouched. Exception-safe cleanup mirrors
    the #336 fixture (a failed startup never leaks a running container)."""

    def __init__(self, name, image=IMAGE, attempts=180, delay=0.5):
        self.name = name
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                self.port = sock.getsockname()[1]
            subprocess.check_call(
                [
                    "docker",
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    name,
                    "-p",
                    f"127.0.0.1:{self.port}:5432",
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
                    # directory' (the CI readiness race on PR #558).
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
            # failed startup never leaks a running (--rm) container (the
            # #336 no-leak contract).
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


def _start_pg(name_prefix: str, prepare, attempts: int = 3):
    """Start a scratch postgres and run ``prepare(scratch)``; on any
    startup/seed failure (including a container whose postgres dies under
    host load after readiness) retry with a FRESH container. The last
    failure re-raises directly (port of tests/test_ai_enrichment.py on
    lane/ai0-readers-337 @ 92294a2d)."""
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
def pg():
    if not _docker_available():
        pytest.skip("docker unavailable — scratch postgres not available")

    def prepare(scratch):
        migration = (
            Path(__file__).resolve().parents[2]
            / "service/db/migrations/2026-12-11_ai_enrichment.sql"
        )
        scratch.sql("CREATE SCHEMA cjena")
        scratch.apply(migration)

    scratch = _start_pg("ai0-333", prepare)
    yield scratch
    scratch.stop()


@pytest.fixture(scope="module")
def applied(pg):
    return pg


def dsn_of(pg: _ScratchPg) -> str:
    return f"postgresql://postgres@127.0.0.1:{pg.port}/postgres"


# ---------------------------------------------------------------------------
# The required first test: loader round-trip
# ---------------------------------------------------------------------------


def test_reviewed_products_round_trip(tmp_path: Path) -> None:
    """The ticket fixture: one gate-passed, reviewed entry round-trips
    through the #296 CSV loader with RAW name/brand and preserved EAN."""
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]

    result = run_publish([entry], decisions, tmp_path)

    assert result.published == 1
    csv_path = tmp_path / "products.csv"
    assert csv_path.exists()
    rows = list(csv.reader(csv_path.read_text(encoding="utf-8").splitlines()))
    assert rows[0] == ["barcode", "brand", "name", "unit", "quantity"]
    assert rows[1] == ["3850171710119", "Dalekovo", "MLIJ.TRAJ.2,8% 1L", "l", "1"]

    reset_enrichment_names_cache()
    table = enrichment_names_table(csv_path)
    assert table == {"3850171710119": ("Dalekovo", "MLIJ.TRAJ.2,8% 1L")}


# ---------------------------------------------------------------------------
# PostgreSQL: precedence, provenance, idempotency, rollback
# ---------------------------------------------------------------------------


def test_db_manual_row_precedence(applied, tmp_path: Path) -> None:
    """A pre-existing human row for the same EAN wins: the AI0 row is
    skipped and 'Manual Milk' survives."""
    pg = applied
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(pg))
        try:
            await conn.execute(
                "INSERT INTO cjena.ai_product_enrichment "
                "(batch_id, ean, display_name, brand, category, source, "
                "review_status, reviewed_by, reviewed_at) "
                "VALUES ('manual-b', $1, 'Manual Milk', 'Manual', "
                "'mliječni proizvodi', 'human', 'reviewed', 'owner', "
                "'2026-12-01T00:00:00Z')",
                entry["ean"],
            )
            result = await publish([entry], decisions, tmp_path, conn=conn)
            row = await conn.fetchrow(
                "SELECT display_name, source FROM cjena.ai_product_enrichment "
                "WHERE ean = $1 ORDER BY id",
                entry["ean"],
            )
            count = await conn.fetchval(
                "SELECT count(*) FROM cjena.ai_product_enrichment WHERE ean = $1",
                entry["ean"],
            )
            return result, row, count
        finally:
            await conn.close()

    result, row, count = asyncio.run(run())
    assert result.published == 0  # human row wins, AI0 row skipped
    assert row["display_name"] == "Manual Milk"
    assert row["source"] == "human"
    assert count == 1  # no AI0 row appended


def test_db_upsert_provenance_and_idempotent_replay(applied, tmp_path: Path) -> None:
    """Fresh EAN: the AI0 row lands with full #8 provenance; replaying the
    same batch creates zero duplicates."""
    pg = applied
    # Distinct EAN: the precedence test's container already holds a human
    # row for the ticket fixture EAN, which would (correctly) win here.
    entry = make_entry(ean="3850171710133")
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(pg))
        try:
            first = await publish([entry], decisions, tmp_path, conn=conn)
            row = await conn.fetchrow(
                "SELECT * FROM cjena.ai_product_enrichment WHERE ean = $1",
                entry["ean"],
            )
            syn = await conn.fetch(
                "SELECT term, kind, target FROM cjena.ai_synonyms "
                "WHERE batch_id = $1 AND (target = $2 OR kind = 'brand_alias') "
                "ORDER BY term",
                GOOD_PROVENANCE["batch_id"],
                entry["ean"],
            )
            second = await publish([entry], decisions, tmp_path, conn=conn)
            count = await conn.fetchval(
                "SELECT count(*) FROM cjena.ai_product_enrichment WHERE ean = $1",
                entry["ean"],
            )
            return first, row, syn, second, count
        finally:
            await conn.close()

    first, row, syn, second, count = asyncio.run(run())
    assert first.published == 1
    assert row["source"] == "ai_proposal"
    assert row["review_status"] == "reviewed"
    assert row["display_name"] == "MLIJ.TRAJ.2,8% 1L"
    assert row["brand"] == "Dalekovo"
    assert row["product_kind_class"] == "other"  # dairy -> closed 5-vocab
    assert json.loads(row["search_exclusions"]) == []
    assert json.loads(row["pack"]) == {"qty": 1.0, "unit": "l", "multipack": None}
    assert row["reviewed_by"] == "reviewer-1"
    assert str(row["reviewed_at"]).startswith("2026-12-10 12:00:00")
    assert [(r["term"], r["kind"], r["target"]) for r in syn] == [
        ("dalekovo", "brand_alias", "Dalekovo"),
        ("trajno", "synonym", "3850171710133"),
    ]
    assert second.published == 0  # idempotent replay
    assert count == 1


def test_db_same_batch_duplicate_ean_unique_constraint(applied, tmp_path: Path) -> None:
    """Rollback/DB-boundary proof with a unique-EAN constraint enforced on
    the scratch postgres: two approved entries with the SAME EAN in one
    batch publish cleanly — dedup keeps ONE reviewed row per barcode, the
    transaction never hits a duplicate-key failure, and products.csv
    carries exactly one row for the EAN (the first)."""
    pg = applied
    pg.sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ai_product_enrichment_ean_uniq "
        "ON cjena.ai_product_enrichment (ean)"
    )
    first = make_entry(ean="3850171710140")
    second = make_entry(
        ean="3850171710140",
        work_key="e" * 64,
        raw_name="MLIJ.TRAJ.2,8% 1L DRUGA",
    )
    packet = make_packet([first, second], rate=1.0, seed=29)
    decisions = make_decisions([first, second], packet.sha256) + [make_evidence(packet)]

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(pg))
        try:
            result = await publish([first, second], decisions, tmp_path, conn=conn)
            count = await conn.fetchval(
                "SELECT count(*) FROM cjena.ai_product_enrichment WHERE ean = $1",
                first["ean"],
            )
            return result, count
        finally:
            await conn.close()

    result, count = asyncio.run(run())
    # No duplicate-key failure: the batch committed with one row.
    assert result.published == 1
    assert count == 1
    rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    assert [row for row in rows[1:] if row[0] == first["ean"]] == [
        [first["ean"], "Dalekovo", "MLIJ.TRAJ.2,8% 1L", "l", "1"]
    ]


def test_db_second_table_failure_rolls_back_all(applied, tmp_path: Path) -> None:
    """A failure on the SECOND table (ai_synonyms dropped) rolls the whole
    transaction back: the enrichment rows never survive."""
    pg = applied
    pg.sql("DROP TABLE cjena.ai_synonyms")
    entry = make_entry(ean="3850171710126")  # distinct EAN, no human row
    packet = make_packet([entry], rate=1.0, seed=11)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(pg))
        try:
            with pytest.raises(Exception):
                await publish([entry], decisions, tmp_path, conn=conn)
            count = await conn.fetchval(
                "SELECT count(*) FROM cjena.ai_product_enrichment WHERE ean = $1",
                entry["ean"],
            )
            return count
        finally:
            await conn.close()

    assert asyncio.run(run()) == 0  # rolled back with the failed transaction


def test_db_store_names_and_cyrillic_slug(applied, tmp_path: Path) -> None:
    """A valid branch slug reaches ai_store_names; a Cyrillic-``а`` slug
    fails slug validation and never lands."""
    pg = applied
    good = make_entry(
        work_key="b" * 64,
        proposal={
            "branch_names": ["ilica-10"],
            "provenance": dict(
                GOOD_PROVENANCE,
                review_status="reviewed",
                reviewed_by="reviewer-1",
                reviewed_at=REVIEWED_AT,
            ),
        },
        store="ilica-10",
        category=None,
    )
    bad = make_entry(
        work_key="c" * 64,
        proposal={
            "branch_names": ["ilicа-10"],  # Cyrillic а
            "provenance": dict(
                GOOD_PROVENANCE,
                review_status="reviewed",
                reviewed_by="reviewer-1",
                reviewed_at=REVIEWED_AT,
            ),
        },
        store="ilicа-10",
        category=None,
    )
    packet = make_packet([good, bad], rate=1.0, seed=13)
    decisions = make_decisions([good, bad], packet.sha256) + [make_evidence(packet)]

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(pg))
        try:
            result = await publish([good, bad], decisions, tmp_path, conn=conn)
            rows = await conn.fetch(
                "SELECT store_key, clean_name FROM cjena.ai_store_names "
                "ORDER BY store_key"
            )
            return result, rows
        finally:
            await conn.close()

    result, rows = asyncio.run(run())
    assert result.store_names == 1
    assert [(r["store_key"], r["clean_name"]) for r in rows] == [
        ("konzum:ilica-10", "ilica-10")
    ]


# ---------------------------------------------------------------------------
# Pure-python: evidence gate, routing, file replacement, fake-conn rollback
# ---------------------------------------------------------------------------


def test_changed_artifact_bytes_void_approval(tmp_path: Path) -> None:
    """One appended newline AFTER approval changes the artifact digest:
    zero writes."""
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256)
    evidence = make_evidence(packet)
    evidence["batch_evidence"]["packet_jsonl"] += "\n"

    result = run_publish([entry], decisions + [evidence], tmp_path)

    assert result.published == 0
    assert not (tmp_path / "products.csv").exists()
    assert result.reasons


def test_missing_holdout_evidence_zero_writes(tmp_path: Path) -> None:
    """Omitting the holdout evaluation set voids the batch."""
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256)
    evidence = make_evidence(packet)
    del evidence["batch_evidence"]["evaluation"]["holdout"]

    result = run_publish([entry], decisions + [evidence], tmp_path)

    assert result.published == 0
    assert not (tmp_path / "products.csv").exists()


def test_scoreboard_regression_and_missing_proof_zero_writes(tmp_path: Path) -> None:
    """RC regression, protected-field inequality and a missing rollback
    proof each void the batch."""
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256)

    regress = make_evidence(
        packet,
        scoreboard={
            "rc1": {"before": 0.90, "after": 0.80},
            "rc2": {"before": 0.88, "after": 0.89},
            "rc3": {"before": 0.95, "after": 0.95},
            "rc7": {"before": 0.92, "after": 0.93},
        },
    )
    assert run_publish([entry], decisions + [regress], tmp_path / "a").published == 0

    unprotected = make_evidence(packet, protected_equal=False)
    assert (
        run_publish([entry], decisions + [unprotected], tmp_path / "b").published == 0
    )

    no_rollback = make_evidence(packet, rollback_proven=False)
    assert (
        run_publish([entry], decisions + [no_rollback], tmp_path / "c").published == 0
    )


def test_quarantined_and_rc3_routing(tmp_path: Path) -> None:
    """quarantined writes nothing; rc3_report writes ONLY
    pack_conflicts.csv (batch_id,work_key,ean,reason — no notes)."""
    quar = make_entry(work_key="q" * 64, route="quarantined")
    rc3 = make_entry(
        work_key="r" * 64,
        route="rc3_report",
        raw_name="MLIJEKO 6X1L",
        proposal=make_proposal(
            normalised_name="mlijeko 6x1 l",
            pack={"qty": 6.0, "unit": "l", "multipack": 6},
        ),
    )
    packet = make_packet([quar, rc3], rate=1.0, seed=3)
    decisions = make_decisions([quar, rc3], packet.sha256) + [make_evidence(packet)]

    result = run_publish([quar, rc3], decisions, tmp_path)

    assert result.published == 0
    assert result.pack_conflicts == 1
    # Luna FIX round 9 on #333: the batch has NO product rows, so
    # products.csv is not written at all (not even a header-only file) —
    # an rc3-only batch must leave the fallback destination untouched.
    assert not (tmp_path / "products.csv").exists()
    conflicts = list(
        csv.reader(
            (tmp_path / "pack_conflicts.csv").read_text(encoding="utf-8").splitlines()
        )
    )
    assert conflicts[0] == ["batch_id", "work_key", "ean", "reason"]
    assert conflicts[1] == [
        GOOD_PROVENANCE["batch_id"],
        "r" * 64,
        VALID_EAN,
        "pack_conflict",
    ]


def test_ambiguous_product_kind_never_publishes(tmp_path: Path) -> None:
    """product_kind 'ambiguous' never publishes even if it reaches the
    publisher."""
    entry = make_entry(
        proposal=make_proposal(product_kind="ambiguous"),
    )
    packet = make_packet([entry], rate=1.0, seed=5)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]

    result = run_publish([entry], decisions, tmp_path)

    assert result.published == 0
    # Luna FIX round 9 on #333: the batch emits ZERO rows (ambiguous never
    # publishes) → products.csv is not written at all.
    assert not (tmp_path / "products.csv").exists()


def test_croatian_diacritics_preserved_utf8(tmp_path: Path) -> None:
    """Diacritics survive the CSV byte-for-byte (never stripped)."""
    entry = make_entry(
        raw_name="ĆEVAPI 1KG",
        brand="Ćevapdždžina",
        unit="kg",
        quantity="1",
    )
    packet = make_packet([entry], rate=1.0, seed=17)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]

    result = run_publish([entry], decisions, tmp_path)

    assert result.published == 1
    raw = (tmp_path / "products.csv").read_bytes()
    text = raw.decode("utf-8")
    assert "ĆEVAPI 1KG" in text
    assert "Ćevapdždžina" in text
    reset_enrichment_names_cache()
    table = enrichment_names_table(tmp_path / "products.csv")
    assert table["3850171710119"] == ("Ćevapdždžina", "ĆEVAPI 1KG")


def test_fallback_preserves_existing_manual_row(tmp_path: Path) -> None:
    """An existing (manual) row for the same EAN survives the atomic
    replacement; the AI0 row is appended only for unseen EANs."""
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]
    dest = tmp_path / "products.csv"
    dest.write_text(
        "barcode,brand,name,unit,quantity\n"
        "3850171710119,Manual,Manual Milk,l,1\n"
        "4000000000000,Other,STARI ARTIKL,kg,2\n",
        encoding="utf-8",
    )

    result = run_publish([entry], decisions, tmp_path)

    rows = list(csv.reader(dest.read_text(encoding="utf-8").splitlines()))
    assert rows[0] == ["barcode", "brand", "name", "unit", "quantity"]
    # The manual row for the batch EAN survives; the unrelated row too.
    assert rows[1] == ["3850171710119", "Manual", "Manual Milk", "l", "1"]
    assert rows[2] == ["4000000000000", "Other", "STARI ARTIKL", "kg", "2"]
    # No duplicate AI0 row for the same EAN.
    assert result.fallback_rows == 0


def test_replacement_failure_preserves_prior_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed os.replace leaves the destination at its exact prior bytes."""
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]
    dest = tmp_path / "products.csv"
    prior = b"barcode,brand,name,unit,quantity\n999,Old,STARA ROBA,kg,2\n"
    dest.write_bytes(prior)

    def boom(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        run_publish([entry], decisions, tmp_path)
    assert dest.read_bytes() == prior


class _FakeConn:
    """Minimal async-conn stand-in for the pure-python rollback test:
    records executes, fails on a chosen table, tracks rollback."""

    def __init__(self, fail_on: str | None = None):
        self.fail_on = fail_on
        self.executes: list[str] = []
        self.rolled_back = False

    def transaction(self):
        outer = self

        class _Txn:
            async def __aenter__(self):
                return outer

            async def __aexit__(self, exc_type, exc, tb):
                if exc_type is not None:
                    outer.rolled_back = True
                return False

        return _Txn()

    async def fetch(self, sql, *args):
        return []

    async def execute(self, sql, *args):
        self.executes.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError(f"simulated failure on {self.fail_on}")
        return "INSERT 0 1"


def test_rollback_with_fake_conn_second_table_failure(tmp_path: Path) -> None:
    """Pure-python proof (no docker): a second-table failure rolls the
    whole transaction back — the enrichment insert is discarded."""
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]
    conn = _FakeConn(fail_on="ai_synonyms")

    with pytest.raises(RuntimeError):
        run_publish([entry], decisions, tmp_path, conn=conn)

    assert conn.rolled_back is True
    assert any("ai_product_enrichment" in sql for sql in conn.executes)
    assert any("ai_synonyms" in sql for sql in conn.executes)


# ---------------------------------------------------------------------------
# Same-batch duplicate EAN (Luna finding on #333, head 802f3de2)
# ---------------------------------------------------------------------------


def test_same_batch_duplicate_ean_single_csv_row(tmp_path: Path) -> None:
    """Two approved entries with the SAME EAN in one batch: products.csv
    carries exactly ONE row for that barcode — the first approved
    occurrence wins; the second is a same-batch duplicate, not a second
    row (the writer's seen-key set is updated as it appends)."""
    first = make_entry()
    second = make_entry(
        work_key="e" * 64,
        raw_name="MLIJ.TRAJ.2,8% 1L DRUGA",
        brand="DrugaMarka",
    )
    packet = make_packet([first, second], rate=1.0, seed=19)
    decisions = make_decisions([first, second], packet.sha256) + [make_evidence(packet)]

    result = run_publish([first, second], decisions, tmp_path)

    rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    data_rows = rows[1:]
    assert [row[0] for row in data_rows].count(VALID_EAN) == 1
    # The FIRST approved occurrence wins.
    assert data_rows[0] == [VALID_EAN, "Dalekovo", "MLIJ.TRAJ.2,8% 1L", "l", "1"]
    assert result.published == 1
    assert result.fallback_rows == 1


def test_same_batch_duplicate_ean_db_single_insert(tmp_path: Path) -> None:
    """DB boundary (fake conn, no docker): the same-batch duplicate EAN is
    deduped BEFORE the upsert — exactly ONE enrichment insert reaches the
    transaction, so a unique-EAN constraint can never be hit and no
    duplicate-key rollback is needed."""
    first = make_entry()
    second = make_entry(work_key="e" * 64, raw_name="MLIJ.TRAJ.2,8% 1L DRUGA")
    packet = make_packet([first, second], rate=1.0, seed=23)
    decisions = make_decisions([first, second], packet.sha256) + [make_evidence(packet)]
    conn = _FakeConn()

    result = run_publish([first, second], decisions, tmp_path, conn=conn)

    inserts = [
        sql for sql in conn.executes if "INSERT INTO cjena.ai_product_enrichment" in sql
    ]
    assert len(inserts) == 1
    assert result.published == 1


# ---------------------------------------------------------------------------
# Same-EAN duplicate: first UNAPPROVED, later APPROVED (Luna FIX round 2,
# finding at head 20275968: dedup ran after the approval gate, so the
# unapproved first occurrence sank the stratum's ≥98 % rate and the later
# APPROVED entry was dropped entirely). Round 4 (head 05043d40): the
# ORIGINAL gate is the sole publication authority — the stratum must
# genuinely pass review (≥98 % accepted), so these scenarios carry 48
# approved filler items to keep the stratum at 49/50 = 98 %.
# ---------------------------------------------------------------------------


def filler_entries(count: int, first_index: int = 0) -> list[dict[str, Any]]:
    """Approved filler entries with distinct work keys and EANs — they
    keep a stratum's accepted rate at ≥98 % without touching the EAN
    slot under test."""
    return [
        make_entry(
            work_key=f"{first_index + i:064x}",
            ean=f"3850171710{200 + i:03d}",
            raw_name=f"STAVKA {first_index + i}",
            brand="FillerMarka",
        )
        for i in range(count)
    ]


def test_same_ean_first_unapproved_later_approved_publishes(
    tmp_path: Path,
) -> None:
    """Two validated entries with the SAME EAN: the FIRST is unapproved
    (rejected decision), a LATER one is approved. The approved occurrence
    must publish — products.csv carries its raw name/brand, not nothing
    and not the unapproved first entry's data. The stratum passes review
    at 49/50 = 98 % (the unapproved first occurrence is a real review
    rejection the gate counts)."""
    first = make_entry(
        work_key="a" * 64,
        raw_name="PRVI SIROVI Naziv",
        brand="PrviMarka",
    )
    second = make_entry(
        work_key="b" * 64,
        raw_name="DRUGI ODOBREN Naziv",
        brand="DrugaMarka",
    )
    fillers = filler_entries(48)
    entries = [first, second, *fillers]
    packet = make_packet(entries, rate=1.0, seed=31)
    decisions = [
        {
            "stratum": stratum_of(first),
            "identity": first["work_key"],
            "accepted": False,
            "bound_sha256": packet.sha256,
        },
        *make_decisions([second, *fillers], packet.sha256),
        make_evidence(packet),
    ]

    result = run_publish(entries, decisions, tmp_path)

    rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    ean_rows = [row for row in rows[1:] if row[0] == VALID_EAN]
    # The approved later occurrence is published with ITS raw fields.
    assert ean_rows == [[VALID_EAN, "DrugaMarka", "DRUGI ODOBREN Naziv", "l", "1"]]
    assert result.published == 49  # the EAN under test + 48 fillers
    assert result.fallback_rows == 49


def test_same_ean_first_unapproved_later_approved_db_insert(
    tmp_path: Path,
) -> None:
    """DB boundary (fake conn, no docker): the unapproved first same-EAN
    entry does not block the approved later occurrence — exactly ONE
    enrichment insert carries the EAN under test, carrying the approved
    entry's values (the 48 filler EANs insert alongside)."""
    first = make_entry(
        work_key="a" * 64,
        raw_name="PRVI SIROVI Naziv",
        brand="PrviMarka",
    )
    second = make_entry(
        work_key="b" * 64,
        raw_name="DRUGI ODOBREN Naziv",
        brand="DrugaMarka",
    )
    fillers = filler_entries(48)
    entries = [first, second, *fillers]
    packet = make_packet(entries, rate=1.0, seed=37)
    decisions = [
        {
            "stratum": stratum_of(first),
            "identity": first["work_key"],
            "accepted": False,
            "bound_sha256": packet.sha256,
        },
        *make_decisions([second, *fillers], packet.sha256),
        make_evidence(packet),
    ]
    conn = _FakeConn()

    result = run_publish(entries, decisions, tmp_path, conn=conn)

    inserts = [
        sql for sql in conn.executes if "INSERT INTO cjena.ai_product_enrichment" in sql
    ]
    # One row per distinct EAN: the EAN under test appears exactly once
    # (the approved second occurrence), never the unapproved first.
    assert len(inserts) == 49  # the EAN under test + 48 fillers
    assert result.published == 49


def test_same_ean_approved_first_unapproved_later_approved_wins(
    tmp_path: Path,
) -> None:
    """REVERSED order (parent directive): the APPROVED entry comes FIRST,
    an UNAPPROVED duplicate later — the approved name must win; the
    unapproved row must never preempt it. The stratum passes at
    49/50 = 98 %."""
    first = make_entry(
        work_key="a" * 64,
        raw_name="PRVI ODOBREN Naziv",
        brand="PrviMarka",
    )
    second = make_entry(
        work_key="b" * 64,
        raw_name="DRUGI SIROVI Naziv",
        brand="DrugaMarka",
    )
    fillers = filler_entries(48)
    entries = [first, second, *fillers]
    packet = make_packet(entries, rate=1.0, seed=41)
    decisions = [
        *make_decisions([first, *fillers], packet.sha256),
        {
            "stratum": stratum_of(second),
            "identity": second["work_key"],
            "accepted": False,
            "bound_sha256": packet.sha256,
        },
        make_evidence(packet),
    ]

    result = run_publish(entries, decisions, tmp_path)

    rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    ean_rows = [row for row in rows[1:] if row[0] == VALID_EAN]
    assert ean_rows == [[VALID_EAN, "PrviMarka", "PRVI ODOBREN Naziv", "l", "1"]]
    assert result.published == 49  # the EAN under test + 48 fillers
    assert result.fallback_rows == 49


# ---------------------------------------------------------------------------
# Luna FIX round 3 on #333 (finding at head bacccb8d: the publisher rebuilt
# the reviewed artifact and REBOUND the approved decisions to its NEW
# digest, so the identity set could change AFTER approval and the gate
# passed on the publisher's own rebinding — no proof the revised batch
# was reviewed)
# ---------------------------------------------------------------------------


def test_post_approval_rebind_voided_by_original_digest_gate(tmp_path: Path) -> None:
    """RED at bacccb8d: two same-EAN approved entries bound to the
    APPROVED artifact digest D; the collapse changes the artifact digest
    (D → D'). The current code rebinds the decisions to D' and the gate
    passes on the rebinding. Here the decisions are bound ONLY to the
    collapsed batch's digest D' — never to the approved D — so the
    original-digest gate must void the batch: zero writes."""
    first = make_entry(
        work_key="a" * 64,
        raw_name="PRVI ODOBREN Naziv",
        brand="PrviMarka",
    )
    second = make_entry(
        work_key="b" * 64,
        raw_name="DRUGI ODOBREN Naziv",
        brand="DrugaMarka",
    )
    packet = make_packet([first, second], rate=1.0, seed=43)
    # The collapsed batch's own artifact: ONE identity (the survivor of
    # the same-EAN collapse) — its digest differs from the approved D.
    collapsed_jsonl = (
        json.dumps(
            {"stratum": stratum_of(first), "identity": first["work_key"]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
    )
    collapsed_digest = batch_sha256(collapsed_jsonl)
    assert collapsed_digest != packet.sha256  # the collapse changes the digest
    decisions = [
        {
            "stratum": stratum_of(first),
            "identity": first["work_key"],
            "accepted": True,
            "bound_sha256": collapsed_digest,
        },
        {
            "stratum": stratum_of(second),
            "identity": second["work_key"],
            "accepted": True,
            "bound_sha256": collapsed_digest,
        },
        make_evidence(packet),
    ]

    result = run_publish([first, second], decisions, tmp_path)

    # The decisions were never bound to the approved artifact digest:
    # the original-digest gate voids the batch, zero writes.
    assert result.wrote is False
    assert not (tmp_path / "products.csv").exists()
    assert result.reasons


def test_collapse_downstream_of_gate_carries_approved_name(tmp_path: Path) -> None:
    """The approval gate verifies the ORIGINAL artifact + decisions;
    the same-EAN dedup happens DOWNSTREAM of the gate on the approved
    publish rows only — the CSV still carries the first APPROVED
    occurrence's raw name/brand (round 4: one gate, no rebuild, no
    rebinding)."""
    first = make_entry(
        work_key="a" * 64,
        raw_name="PRVI ODOBREN Naziv",
        brand="PrviMarka",
    )
    second = make_entry(
        work_key="b" * 64,
        raw_name="DRUGI ODOBREN Naziv",
        brand="DrugaMarka",
    )
    packet = make_packet([first, second], rate=1.0, seed=47)
    decisions = make_decisions([first, second], packet.sha256) + [make_evidence(packet)]

    result = run_publish([first, second], decisions, tmp_path)

    rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    ean_rows = [row for row in rows[1:] if row[0] == VALID_EAN]
    assert ean_rows == [[VALID_EAN, "PrviMarka", "PRVI ODOBREN Naziv", "l", "1"]]
    assert result.published == 1
    assert result.fallback_rows == 1


def test_same_identity_conflicting_data_records_conflict(
    tmp_path: Path,
) -> None:
    """NEGATIVE duplicate (parent directive, round 3): the SAME identity
    (same work_key, same EAN) with CONFLICTING item data (different
    raw name/brand) in two strata. Deterministic handling: the first
    APPROVED occurrence wins the barcode row, and the conflict is
    RECORDED in pack_conflicts.csv (reason 'same_ean_conflict') — not
    silently dropped."""
    first = make_entry(
        work_key="k" * 64,
        raw_name="PRVI KONFLIKT Naziv",
        brand="PrviMarka",
    )
    second = make_entry(
        work_key="k" * 64,  # SAME identity/work_key ...
        chain="lidl",  # ... in a DIFFERENT stratum (gate allows it)
        category="kava",
        raw_name="DRUGI KONFLIKT Naziv",
        brand="DrugaMarka",
    )
    packet = make_packet([first, second], rate=1.0, seed=53)
    decisions = make_decisions([first, second], packet.sha256) + [make_evidence(packet)]

    result = run_publish([first, second], decisions, tmp_path)

    # The first APPROVED occurrence wins the single barcode row.
    rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    ean_rows = [row for row in rows[1:] if row[0] == VALID_EAN]
    assert ean_rows == [[VALID_EAN, "PrviMarka", "PRVI KONFLIKT Naziv", "l", "1"]]
    assert result.published == 1
    # The conflicting occurrence is RECORDED, not silently dropped.
    assert result.pack_conflicts == 1
    conflicts = list(
        csv.reader(
            (tmp_path / "pack_conflicts.csv").read_text(encoding="utf-8").splitlines()
        )
    )
    assert conflicts[0] == ["batch_id", "work_key", "ean", "reason"]
    assert conflicts[1] == [
        GOOD_PROVENANCE["batch_id"],
        "k" * 64,
        VALID_EAN,
        "same_ean_conflict",
    ]


# ---------------------------------------------------------------------------
# Luna FIX round 4 on #333 (findings at head 05043d40)
# ---------------------------------------------------------------------------


def test_second_gate_rebind_publishes_stratum_that_failed_original_gate(
    tmp_path: Path,
) -> None:
    """RED at 05043d40: the second gate runs over the COLLAPSED artifact
    with the decisions REBOUND to its new digest — a stratum that failed
    the original approval gate (1/2 = 50 % < 98 %) publishes anyway at
    1/1 = 100 % on the publisher's own rebinding. Round 4: the ORIGINAL
    gate is the sole publication authority — one gate over the original
    artifact and the original decisions, no rebinding; a failed stratum
    publishes NOTHING."""
    first = make_entry(
        work_key="a" * 64,
        raw_name="PRVI ODOBREN Naziv",
        brand="PrviMarka",
    )
    second = make_entry(
        work_key="b" * 64,
        raw_name="DRUGI ODBIJEN Naziv",
        brand="DrugaMarka",
    )
    packet = make_packet([first, second], rate=1.0, seed=59)
    decisions = [
        {
            "stratum": stratum_of(first),
            "identity": first["work_key"],
            "accepted": True,
            "bound_sha256": packet.sha256,
        },
        {
            "stratum": stratum_of(second),
            "identity": second["work_key"],
            "accepted": False,
            "bound_sha256": packet.sha256,
        },
        make_evidence(packet),
    ]

    result = run_publish([first, second], decisions, tmp_path)

    # The original gate voids the stratum (50 % < 98 %): zero rows for
    # the EAN under test — the rebound second-gate publish is gone.
    assert result.published == 0
    # Luna FIX round 9 on #333: zero rows emitted → products.csv is not
    # written at all; had it been, no row for the EAN under test.
    assert result.fallback_rows == 0
    dest = tmp_path / "products.csv"
    if dest.exists():
        rows = list(csv.reader(dest.read_text(encoding="utf-8").splitlines()))
        assert [row for row in rows[1:] if row[0] == VALID_EAN] == []


def test_store_only_batch_writes_rows_under_verified_batch_id(
    applied, tmp_path
) -> None:
    """RED at 05043d40: a batch of ONLY reviewed store names — no
    products — derived batch_id "" (batch_id came from the products
    list alone): the store rows landed under the empty batch_id,
    breaking provenance and batch-based rollback. Round 4: the batch_id
    comes from the verified batch evidence; the rows carry it and
    rollback by batch_id removes them."""
    pg = applied
    batch = "storeonly-1"
    entry = make_entry(
        work_key="s" * 64,
        proposal={"branch_names": ["ilica-77"]},
        store="ilica-77",
        category=None,
    )
    # make_entry stamps the fixture provenance; the batch identifier
    # under test is the synthetic one.
    entry["proposal"]["provenance"]["batch_id"] = batch
    packet = make_packet([entry], rate=1.0, seed=61)
    decisions = make_decisions([entry], packet.sha256) + [
        make_evidence(packet, batch_id=batch)
    ]

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(pg))
        try:
            result = await publish([entry], decisions, tmp_path, conn=conn)
            rows = await conn.fetch(
                "SELECT store_key, clean_name, batch_id FROM cjena.ai_store_names "
                "WHERE store_key = 'konzum:ilica-77'"
            )
            deleted = await conn.execute(
                "DELETE FROM cjena.ai_store_names WHERE batch_id = $1", batch
            )
            remaining = await conn.fetchval(
                "SELECT count(*) FROM cjena.ai_store_names "
                "WHERE store_key = 'konzum:ilica-77'"
            )
            return result, rows, deleted, remaining
        finally:
            await conn.close()

    result, rows, deleted, remaining = asyncio.run(run())
    assert result.store_names == 1
    assert [(r["store_key"], r["clean_name"], r["batch_id"]) for r in rows] == [
        ("konzum:ilica-77", "ilica-77", batch)
    ]
    # Rollback by batch_id works: the delete removes the row.
    assert deleted == "DELETE 1"
    assert remaining == 0


def test_synonym_only_batch_writes_rows_under_verified_batch_id(
    applied, tmp_path
) -> None:
    """RED at 05043d40: a batch whose only surviving rows are SYNONYMS
    (a human row already owns the EAN, so the enrichment insert is
    skipped) with an empty row-provenance batch_id: the batch_id was
    derived from the products list alone — here the synonym rows landed
    under NULL/"", breaking provenance and batch-based rollback. Round
    4: the verified batch evidence carries the batch_id; the synonym
    rows carry it and rollback by batch_id removes them."""
    pg = applied
    batch = "synonly-1"
    # An earlier rollback test drops ai_synonyms on the module-scoped
    # scratch pg; the migration is CREATE TABLE IF NOT EXISTS — reapply
    # it so this test is order-independent.
    migration = (
        Path(__file__).resolve().parents[2]
        / "service/db/migrations/2026-12-11_ai_enrichment.sql"
    )
    pg.apply(migration)
    entry = make_entry(ean="3850171710158")  # distinct from every prior test EAN
    # Empty row-provenance batch_id: the evidence is the identifier.
    entry["proposal"]["provenance"]["batch_id"] = ""
    packet = make_packet([entry], rate=1.0, seed=67)
    decisions = make_decisions([entry], packet.sha256) + [
        make_evidence(packet, batch_id=batch)
    ]

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(pg))
        try:
            # A human row for the EAN: the AI0 enrichment insert is
            # skipped, leaving the synonyms as the only batch rows.
            await conn.execute(
                "INSERT INTO cjena.ai_product_enrichment "
                "(batch_id, ean, display_name, brand, category, source, "
                "review_status, reviewed_by, reviewed_at) "
                "VALUES ('human-syn', $1, 'Manual Milk', 'Manual', "
                "'mliječni proizvodi', 'human', 'reviewed', 'owner', "
                "'2026-12-01T00:00:00Z')",
                entry["ean"],
            )
            result = await publish([entry], decisions, tmp_path, conn=conn)
            rows = await conn.fetch(
                "SELECT term, kind, target, batch_id FROM cjena.ai_synonyms "
                "WHERE target = $1 AND term = 'trajno'",
                entry["ean"],
            )
            deleted = await conn.execute(
                "DELETE FROM cjena.ai_synonyms WHERE batch_id = $1 AND term = 'trajno'",
                batch,
            )
            remaining = await conn.fetchval(
                "SELECT count(*) FROM cjena.ai_synonyms "
                "WHERE target = $1 AND term = 'trajno'",
                entry["ean"],
            )
            return result, rows, deleted, remaining
        finally:
            await conn.close()

    result, rows, deleted, remaining = asyncio.run(run())
    assert result.published == 0  # the human row owns the EAN
    syn_rows = [(r["term"], r["kind"], r["batch_id"]) for r in rows]
    assert ("trajno", "synonym", batch) in syn_rows
    # Rollback by batch_id works: the delete removes the synonym row.
    assert deleted == "DELETE 1"
    assert remaining == 0


# ---------------------------------------------------------------------------
# Luna FIX round 5 on #333 (parent repro, hr#1611 comment 7662433785): a
# REVISED COPY of a validated entry published against the UNTOUCHED original
# evidence — the gate checks identity coverage and digest bindings, never the
# entry's SOURCE-ONLY fields (raw_name, barcode/ean, quantity), so the copy's
# altered data published with published=1. The source-only fields and the
# reviewed projection must be bound to the approved artifact's record for
# that identity BEFORE deduplication; any discrepancy voids the batch with
# zero writes.
# ---------------------------------------------------------------------------


def _round5_fixture():
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]
    return entry, decisions


def test_revised_copy_raw_name_voids_batch(tmp_path: Path) -> None:
    """RED at de7ba900 (parent repro): change raw_name on a COPY of the
    validated entry, run_publish ONLY on the copy with the untouched
    original decisions + evidence — a regenerated packet would have a
    different digest, yet the current code reported published=1 and wrote
    the changed name. The source-only binding must void the batch."""
    entry, decisions = _round5_fixture()
    revised = {**entry, "raw_name": "TEST-REVISED"}

    result = run_publish([revised], decisions, tmp_path)

    assert result.published == 0
    assert result.wrote is False
    assert not (tmp_path / "products.csv").exists()
    assert result.reasons


def test_revised_copy_barcode_voids_batch(tmp_path: Path) -> None:
    """RED at de7ba900: altered barcode (ean) on the copy — the field is
    ABSENT from review_context entirely, so nothing bound it to the
    reviewed source: published=1 with the changed barcode."""
    entry, decisions = _round5_fixture()
    revised = {**entry, "ean": "4000000000019"}

    result = run_publish([revised], decisions, tmp_path)

    assert result.published == 0
    assert result.wrote is False
    assert not (tmp_path / "products.csv").exists()
    assert result.reasons


def test_revised_copy_quantity_voids_batch(tmp_path: Path) -> None:
    """RED at de7ba900: altered quantity on the copy — also absent from
    review_context: published=1 with the changed quantity."""
    entry, decisions = _round5_fixture()
    revised = {**entry, "quantity": "99"}

    result = run_publish([revised], decisions, tmp_path)

    assert result.published == 0
    assert result.wrote is False
    assert not (tmp_path / "products.csv").exists()
    assert result.reasons


def test_revised_copy_unit_voids_batch(tmp_path: Path) -> None:
    """RED at a29dc6b4 (Luna FIX round 6): change ONLY the unit on a COPY
    of the validated entry, run_publish with the untouched original
    evidence — ``unit`` is written to products.csv (and the DB pack) yet
    was ABSENT from the packet's review_context and the publisher's
    _SOURCE_ONLY_FIELDS binding, so the changed unit published with
    published=1 against the untouched original record. The unit binding
    must void the batch with zero writes."""
    entry, decisions = _round5_fixture()
    revised = {**entry, "unit": "kg"}

    result = run_publish([revised], decisions, tmp_path)

    assert result.published == 0
    assert result.wrote is False
    assert not (tmp_path / "products.csv").exists()
    assert result.reasons


def test_revised_copy_raw_name_and_barcode_together_voids_batch(
    tmp_path: Path,
) -> None:
    """The gap in one assertion: the copy shares work_key/stratum, so the
    gate's identity coverage and digest bindings all pass — only the
    source-field binding can catch it."""
    entry, decisions = _round5_fixture()
    revised = {**entry, "raw_name": "TEST-REVISED", "ean": "4000000000019"}

    result = run_publish([revised], decisions, tmp_path)

    assert result.published == 0
    assert result.wrote is False
    assert not (tmp_path / "products.csv").exists()


def test_unchanged_copy_positive_control_publishes_one_row(
    tmp_path: Path,
) -> None:
    """Control: the UNCHANGED entry publishes one row (the binding check
    must not reject an honest copy)."""
    entry, decisions = _round5_fixture()

    result = run_publish([dict(entry)], decisions, tmp_path)

    assert result.published == 1
    rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    assert rows[1] == [VALID_EAN, "Dalekovo", "MLIJ.TRAJ.2,8% 1L", "l", "1"]


# ---------------------------------------------------------------------------
# Luna FIX round 7 on #333 (finding at head a5e73ff6): conflict rows took
# batch_id from ENTRY PROVENANCE while the verified evidence batch ID was
# used only for projected DB rows — an empty or disagreeing provenance
# wrote the conflict under the wrong batch (unrollbackable). Every emitted
# conflict row (same_ean_conflict AND rc3_report pack_conflict) carries the
# VERIFIED batch ID, and the round-4 provenance verification covers every
# conflict-row emission path.
# ---------------------------------------------------------------------------


def _empty_prov(entry: dict[str, Any]) -> dict[str, Any]:
    entry["proposal"]["provenance"]["batch_id"] = ""
    return entry


def test_conflict_rows_carry_verified_batch_id_with_empty_provenance(
    tmp_path: Path,
) -> None:
    """RED at a5e73ff6: entries with an EMPTY provenance batch_id and a
    valid verified evidence batch — the same_ean_conflict row and the
    rc3_report pack_conflict row were both written under "" (the entry
    provenance), not the verified batch. After the fix every emitted
    conflict row carries the VERIFIED evidence batch_id."""
    verified = "verified-empty-prov-7"
    first = _empty_prov(
        make_entry(
            work_key="k" * 64,
            raw_name="PRVI KONFLIKT Naziv",
            brand="PrviMarka",
        )
    )
    second = _empty_prov(
        make_entry(
            work_key="k" * 64,  # SAME identity ...
            chain="lidl",  # ... different stratum, conflicting data
            category="kava",
            raw_name="DRUGI KONFLIKT Naziv",
            brand="DrugaMarka",
        )
    )
    rc3 = _empty_prov(
        make_entry(
            work_key="r" * 64,
            route="rc3_report",
            raw_name="MLIJEKO 6X1L",
            proposal=make_proposal(
                normalised_name="mlijeko 6x1 l",
                pack={"qty": 6.0, "unit": "l", "multipack": 6},
            ),
        )
    )
    packet = make_packet([first, second, rc3], rate=1.0, seed=71)
    decisions = make_decisions([first, second, rc3], packet.sha256) + [
        make_evidence(packet, batch_id=verified)
    ]

    result = run_publish([first, second, rc3], decisions, tmp_path)

    assert result.pack_conflicts == 2
    conflicts = list(
        csv.reader(
            (tmp_path / "pack_conflicts.csv").read_text(encoding="utf-8").splitlines()
        )
    )
    assert conflicts[0] == ["batch_id", "work_key", "ean", "reason"]
    by_key = {(row[1], row[3]): row[0] for row in conflicts[1:]}
    # Every conflict row carries the VERIFIED batch ID, not the empty
    # entry provenance.
    assert by_key[("k" * 64, "same_ean_conflict")] == verified
    assert by_key[("r" * 64, "pack_conflict")] == verified


def test_inconsistent_conflict_provenance_rejected_before_write(
    tmp_path: Path,
) -> None:
    """RED at a5e73ff6: entry provenance DISAGREES with the verified
    evidence batch_id on a conflict-row path the round-4 check never saw
    (the DB-row paths only): an rc3_report entry and a same-EAN loser
    each carried a disagreeing provenance batch_id and wrote their
    conflict rows under the WRONG batch while the DB rows used the
    evidence batch. Round 7: the same verification covers every
    conflict-row emission path — disagreement voids the batch BEFORE any
    write (zero rows)."""
    verified = "verified-batch-x"
    other = "other-batch-y"

    # (a) rc3_report entry provenance disagrees with the evidence.
    rc3 = make_entry(work_key="r" * 64, route="rc3_report", raw_name="MLIJEKO 6X1L")
    rc3["proposal"]["provenance"]["batch_id"] = other
    packet = make_packet([rc3], rate=1.0, seed=73)
    decisions = make_decisions([rc3], packet.sha256) + [
        make_evidence(packet, batch_id=verified)
    ]

    result = run_publish([rc3], decisions, tmp_path / "a")

    assert result.wrote is False
    assert result.published == 0
    assert result.pack_conflicts == 0
    assert not (tmp_path / "a" / "products.csv").exists()
    assert not (tmp_path / "a" / "pack_conflicts.csv").exists()
    assert result.reasons

    # (b) same-EAN loser provenance disagrees with the evidence (the
    # winner's provenance is consistent, so the round-4 DB-row check
    # alone could not catch it).
    first = make_entry(
        work_key="k" * 64,
        raw_name="PRVI KONFLIKT Naziv",
        brand="PrviMarka",
    )
    second = make_entry(
        work_key="k" * 64,  # SAME identity, conflicting data
        chain="lidl",
        category="kava",
        raw_name="DRUGI KONFLIKT Naziv",
        brand="DrugaMarka",
    )
    first["proposal"]["provenance"]["batch_id"] = verified
    second["proposal"]["provenance"]["batch_id"] = other
    packet = make_packet([first, second], rate=1.0, seed=79)
    decisions = make_decisions([first, second], packet.sha256) + [
        make_evidence(packet, batch_id=verified)
    ]

    result = run_publish([first, second], decisions, tmp_path / "b")

    assert result.wrote is False
    assert result.published == 0
    assert not (tmp_path / "b" / "products.csv").exists()
    assert not (tmp_path / "b" / "pack_conflicts.csv").exists()
    assert result.reasons


# ---------------------------------------------------------------------------
# Luna FIX round 8 on #333 (finding at head ea6b4132): a revised entry can
# change ``store`` while keeping the approved identity and proposal — the
# publisher wrote the branch name under a DIFFERENT store_key because
# ``store`` was absent from the packet's review_context and from the
# publisher's _SOURCE_ONLY_FIELDS binding. The store must be bound to the
# approved artifact and compared before publishing; a changed store on a
# validated copy voids the batch with zero writes.
# ---------------------------------------------------------------------------


def test_revised_copy_store_voids_batch(applied, tmp_path) -> None:
    """RED at ea6b4132: change ONLY the store on a COPY of the validated
    entry (untouched original evidence, same identity/proposal), run
    publish against the scratch pg — the branch row landed under the
    changed store_key (``konzum:ilica-99``) with store_names=1. The store
    binding must void the batch with zero writes."""
    pg = applied
    batch = "storebind-8"
    entry = make_entry(
        work_key="e" * 64,
        store="ilica-77",
        proposal={"branch_names": ["ilica-77"]},
    )
    entry["proposal"]["provenance"]["batch_id"] = batch
    packet = make_packet([entry], rate=1.0, seed=71)
    decisions = make_decisions([entry], packet.sha256) + [
        make_evidence(packet, batch_id=batch)
    ]
    revised = {**entry, "store": "ilica-99"}

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(pg))
        try:
            result = await publish([revised], decisions, tmp_path, conn=conn)
            rows = await conn.fetch(
                "SELECT store_key, clean_name FROM cjena.ai_store_names "
                "WHERE batch_id = $1",
                batch,
            )
            return result, rows
        finally:
            await conn.close()

    result, rows = asyncio.run(run())
    assert result.wrote is False
    assert result.store_names == 0
    assert rows == []
    assert result.reasons
    assert any("store" in reason for reason in result.reasons)


def test_unchanged_store_copy_publishes_under_original_store_key(
    applied, tmp_path
) -> None:
    """Control: the UNCHANGED store copy still writes its branch row under
    the ORIGINAL store_key (the binding must not reject an honest copy)."""
    pg = applied
    batch = "storebind-8-control"
    entry = make_entry(
        work_key="c" * 64,
        store="ilica-77",
        proposal={"branch_names": ["ilica-77"]},
    )
    entry["proposal"]["provenance"]["batch_id"] = batch
    packet = make_packet([entry], rate=1.0, seed=73)
    decisions = make_decisions([entry], packet.sha256) + [
        make_evidence(packet, batch_id=batch)
    ]

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(pg))
        try:
            result = await publish([dict(entry)], decisions, tmp_path, conn=conn)
            rows = await conn.fetch(
                "SELECT store_key FROM cjena.ai_store_names WHERE batch_id = $1",
                batch,
            )
            return result, rows
        finally:
            await conn.close()

    result, rows = asyncio.run(run())
    assert result.store_names == 1
    assert [r["store_key"] for r in rows] == ["konzum:ilica-77"]


# ---------------------------------------------------------------------------
# Luna FIX round 9 on #333 (finding at head 489cb619): _write_files ALWAYS
# atomic-replaced BOTH destinations — an rc3-only or quarantined batch
# (zero product rows) rewrote products.csv (clobbering any existing
# fallback bytes with the merge of the untouched file), and a digest-valid
# but MALFORMED packet raised JSONDecodeError/KeyError out of
# _packet_items()/_packet_records() instead of failing closed. Each output
# file is now written ONLY when that batch has rows for it, and packet
# parse/schema errors void the batch before any write.
# ---------------------------------------------------------------------------


def test_rc3_only_batch_leaves_products_csv_bytes_untouched(tmp_path: Path) -> None:
    """RED at 489cb619: an rc3-only batch rewrote products.csv even with
    zero product rows. After the fix: products.csv keeps its EXACT prior
    bytes (fallback_rows=0), pack_conflicts.csv carries the row."""
    rc3 = make_entry(work_key="r" * 64, route="rc3_report", raw_name="MLIJEKO 6X1L")
    packet = make_packet([rc3], rate=1.0, seed=97)
    decisions = make_decisions([rc3], packet.sha256) + [make_evidence(packet)]
    dest = tmp_path / "products.csv"
    prior = b"barcode,brand,name,unit,quantity\n3850171710119,Manual,STARO MLJEKO,l,1\n"
    dest.write_bytes(prior)

    result = run_publish([rc3], decisions, tmp_path)

    assert result.published == 0
    assert result.fallback_rows == 0
    assert dest.read_bytes() == prior  # bytes untouched, not just merged-equal
    assert result.pack_conflicts == 1
    conflicts = list(
        csv.reader(
            (tmp_path / "pack_conflicts.csv").read_text(encoding="utf-8").splitlines()
        )
    )
    assert conflicts[1] == [
        GOOD_PROVENANCE["batch_id"],
        "r" * 64,
        VALID_EAN,
        "pack_conflict",
    ]


def test_quarantined_only_batch_writes_nothing(tmp_path: Path) -> None:
    """RED at 489cb619: a quarantined-only batch (zero rows of any kind)
    still atomic-replaced both destinations. After the fix: NEITHER file
    is created or touched, wrote=False."""
    quar = make_entry(work_key="q" * 64, route="quarantined")
    packet = make_packet([quar], rate=1.0, seed=101)
    decisions = make_decisions([quar], packet.sha256) + [make_evidence(packet)]

    result = run_publish([quar], decisions, tmp_path)

    assert result.published == 0
    assert result.fallback_rows == 0
    assert result.pack_conflicts == 0
    assert result.wrote is False
    assert not (tmp_path / "products.csv").exists()
    assert not (tmp_path / "pack_conflicts.csv").exists()


def _malformed_packet_evidence(packet, bad_jsonl: str) -> dict[str, Any]:
    """Digest-VALID evidence over a MALFORMED packet body: the digest is
    recomputed over the malformed bytes, so the batch-approval digest
    check passes and only the packet parse/schema can catch it."""
    evidence = make_evidence(packet)["batch_evidence"]
    evidence["packet_jsonl"] = bad_jsonl
    evidence["packet_sha256"] = batch_sha256(bad_jsonl)
    return {"batch_evidence": evidence}


def test_digest_valid_malformed_packet_voids_before_write(tmp_path: Path) -> None:
    """RED at 489cb619: a digest-valid but malformed packet raised
    JSONDecodeError (truncated body) / KeyError (missing required keys) /
    TypeError (non-object record) out of _packet_items()/_packet_records()
    instead of failing closed. After the fix each variant returns a void
    result with zero writes and no exception escaping."""
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256)

    # (a) truncated JSON body — JSONDecodeError at 489cb619.
    bad_truncated = '{"stratum": "[\\"konzum\\",\\"mlijeko\\"]", "identity"'
    result = run_publish(
        [entry],
        decisions + [_malformed_packet_evidence(packet, bad_truncated)],
        tmp_path / "a",
    )
    assert result.wrote is False
    assert result.published == 0
    assert not (tmp_path / "a" / "products.csv").exists()
    assert not (tmp_path / "a" / "pack_conflicts.csv").exists()
    assert result.reasons

    # (b) valid JSON line missing the required ``identity`` key —
    # KeyError at 489cb619.
    bad_missing_key = '{"stratum": "[\\"konzum\\",\\"mlijeko\\"]"}\n'
    result = run_publish(
        [entry],
        decisions + [_malformed_packet_evidence(packet, bad_missing_key)],
        tmp_path / "b",
    )
    assert result.wrote is False
    assert result.published == 0
    assert not (tmp_path / "b" / "products.csv").exists()
    assert not (tmp_path / "b" / "pack_conflicts.csv").exists()
    assert result.reasons

    # (c) non-object record line — TypeError at 489cb619.
    bad_non_object = "[1, 2, 3]\n"
    result = run_publish(
        [entry],
        decisions + [_malformed_packet_evidence(packet, bad_non_object)],
        tmp_path / "c",
    )
    assert result.wrote is False
    assert result.published == 0
    assert not (tmp_path / "c" / "products.csv").exists()
    assert not (tmp_path / "c" / "pack_conflicts.csv").exists()
    assert result.reasons


# ---------------------------------------------------------------------------
# Luna FIX round 10 on #333 (findings at head 2ab12bcb)
# ---------------------------------------------------------------------------


def test_db_manual_csv_row_precedence_without_human_db_row(
    applied, tmp_path: Path
) -> None:
    """RED at 2ab12bcb: a MANUALLY curated products.csv row for the EAN
    with NO human DB row — the AI DB insert still published the AI name,
    and readers prefer DB rows over the CSV fallback, so the preserved
    manual row was shadowed. After the fix: the manual CSV row keeps
    precedence — no AI enrichment row is inserted for that EAN."""
    entry = make_entry()
    packet = make_packet([entry], rate=1.0, seed=7)
    decisions = make_decisions([entry], packet.sha256) + [make_evidence(packet)]
    (tmp_path / "products.csv").write_text(
        f"barcode,brand,name,unit,quantity\n{VALID_EAN},Manual,Manual Milk,l,1\n",
        encoding="utf-8",
    )

    async def run():
        import asyncpg

        conn = await asyncpg.connect(dsn_of(applied))
        try:
            # Hermetic: clear any row earlier module tests leaked for the
            # EAN, so the ONLY precedence source under test is the manual
            # CSV row (no human DB row).
            await conn.execute(
                "DELETE FROM cjena.ai_product_enrichment WHERE ean = $1",
                entry["ean"],
            )
            result = await publish([entry], decisions, tmp_path, conn=conn)
            rows = await conn.fetch(
                "SELECT display_name, source FROM cjena.ai_product_enrichment "
                "WHERE ean = $1 AND source = 'ai_proposal'",
                entry["ean"],
            )
            return result, rows
        finally:
            await conn.close()

    result, rows = asyncio.run(run())
    assert result.published == 0  # manual CSV precedence: no AI DB row
    assert rows == []  # no AI DB row to shadow the manual CSV row
    csv_rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    assert csv_rows[1] == [VALID_EAN, "Manual", "Manual Milk", "l", "1"]


def test_same_ean_unit_only_difference_records_conflict(tmp_path: Path) -> None:
    """RED at 2ab12bcb: two same-EAN approved entries whose ONLY
    differences are unit/quantity (raw_name/brand identical) were
    SILENTLY collapsed to the first — the surviving row could show the
    wrong product size. After the fix they conflict: the first approved
    occurrence wins the row and the loser is recorded in
    pack_conflicts.csv (reason 'same_ean_conflict')."""
    first = make_entry(work_key="a" * 64)  # unit l, quantity 1 (fixture)
    second = make_entry(
        work_key="b" * 64,
        unit="kg",
        quantity="6",
    )
    packet = make_packet([first, second], rate=1.0, seed=103)
    decisions = make_decisions([first, second], packet.sha256) + [make_evidence(packet)]

    result = run_publish([first, second], decisions, tmp_path)

    rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    ean_rows = [row for row in rows[1:] if row[0] == VALID_EAN]
    # The first approved occurrence wins the single row (size 1 l).
    assert ean_rows == [[VALID_EAN, "Dalekovo", "MLIJ.TRAJ.2,8% 1L", "l", "1"]]
    assert result.published == 1
    assert result.fallback_rows == 1
    # The size-conflicting loser is RECORDED, not silently dropped.
    assert result.pack_conflicts == 1
    conflicts = list(
        csv.reader(
            (tmp_path / "pack_conflicts.csv").read_text(encoding="utf-8").splitlines()
        )
    )
    assert conflicts[0] == ["batch_id", "work_key", "ean", "reason"]
    assert conflicts[1] == [
        GOOD_PROVENANCE["batch_id"],
        "b" * 64,
        VALID_EAN,
        "same_ean_conflict",
    ]


def test_same_ean_pack_only_difference_records_conflict(tmp_path: Path) -> None:
    """RED at 2ab12bcb (pack-data variant): two same-EAN approved entries
    with identical raw fields but DIFFERENT reviewed pack data (qty 1 vs
    6) were silently collapsed. After the fix the pack difference is a
    conflict: the first occurrence wins, the loser is recorded."""
    first = make_entry(work_key="c" * 64)
    second = make_entry(
        work_key="d" * 64,
        proposal=make_proposal(pack={"qty": 6.0, "unit": "l", "multipack": None}),
    )
    packet = make_packet([first, second], rate=1.0, seed=107)
    decisions = make_decisions([first, second], packet.sha256) + [make_evidence(packet)]

    result = run_publish([first, second], decisions, tmp_path)

    rows = list(
        csv.reader((tmp_path / "products.csv").read_text(encoding="utf-8").splitlines())
    )
    ean_rows = [row for row in rows[1:] if row[0] == VALID_EAN]
    assert ean_rows == [[VALID_EAN, "Dalekovo", "MLIJ.TRAJ.2,8% 1L", "l", "1"]]
    assert result.published == 1
    assert result.pack_conflicts == 1
    conflicts = list(
        csv.reader(
            (tmp_path / "pack_conflicts.csv").read_text(encoding="utf-8").splitlines()
        )
    )
    assert conflicts[1] == [
        GOOD_PROVENANCE["batch_id"],
        "d" * 64,
        VALID_EAN,
        "same_ean_conflict",
    ]
