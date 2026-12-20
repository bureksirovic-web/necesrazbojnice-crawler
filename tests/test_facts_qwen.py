"""#625. Real facts runner and refresh, with a synthetic clock, model and DB."""

import asyncio
import json
import shlex
import shutil
import subprocess
import sys
from configparser import ConfigParser
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scripts.ai0 import enrich_batch
from scripts.facts import merge, qwen, refresh
from tests.test_facts_refresh import FakeDB, _seed


def overlay(directory, name, *rows):
    (directory / f"kind_qwen{name}.tsv").write_text(
        "product_id\tleaf\tconfidence\treview_status\tsource\n"
        + "".join(
            f"{pid}\t{leaf}\t{conf}\t{status}\tqwen\n"
            for pid, leaf, conf, status in rows
        )
    )


def listing(pid, **fields):
    return (
        dict(
            product_id=pid,
            chain="konzum",
            chain_product_id=pid + 100,
            name="Artikl",
            ean=str(pid),
            price_dependent=True,
            price_basis_date=date(2026, 12, 14),
            first_seen=date(2026, 12, 14),
        )
        | fields
    )


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(qwen, "local_now", lambda: datetime(2026, 12, 15, 13))
    monkeypatch.setattr(qwen, "admit", lambda: True)
    calls = []

    async def reply(payload, mode, base_url, timeout):
        assert mode == "facts" and base_url == "http://127.0.0.1:8001"
        calls.append([r["product_id"] for r in payload["names"]])
        return json.dumps(
            [{"leaf_id": "voce.banane", "confidence": 0.95}] * len(calls[-1])
        )

    monkeypatch.setattr(enrich_batch, "_post_completion", reply)
    return calls


def test_latest_dated_overlay_and_legacy(tmp_path):
    overlay(
        tmp_path,
        "",
        (1, "voce.banane", 1, "published"),
        (2, "voce.banane", 0.93, "published"),
    )
    overlay(tmp_path, "_v3", (2, "meso.piletina", 0.9, "published"))
    overlay(tmp_path, "_20261216", (1, "meso.piletina", 0.81, "published"))
    overlay(
        tmp_path,
        "_20261215",
        (1, "voce.banane", 0.99, "published"),
        (3, "", 0, "quarantined"),
    )
    overlay(tmp_path, "_combined", (4, "voce.banane", 1, "published"))
    state = merge.read_overlays(tmp_path)
    assert state.terminal == {1, 2, 3}
    assert {pid: r["leaf"] for pid, r in state.rows.items()} == {
        1: "meso.piletina",
        2: "voce.banane",
    }


def test_newest_dated_overlay_wins_over_older_higher_confidence(tmp_path):
    # Luna #626: dated overlays apply newest first; an older dated answer
    # with higher confidence must not overwrite the newest dated answer.
    overlay(tmp_path, "_20261210", (1, "voce.kruska", 0.99, "published"))
    overlay(tmp_path, "_20261216", (1, "meso.piletina", 0.55, "published"))
    state = merge.read_overlays(tmp_path)
    assert state.rows[1]["leaf"] == "meso.piletina"
    assert state.rows[1]["confidence"] == 0.55


def test_verified_promotes_quarantine_even_at_lower_confidence(tmp_path):
    overlay(tmp_path, "_20261215", (1, "voce.banane", 0.75, "quarantined"))
    overlay(tmp_path, "_verified", (1, "voce.banane", 0.7, "published"))
    state = merge.read_overlays(tmp_path)
    assert state.rows[1]["review_status"] == "published"
    assert state.rows[1]["leaf"] == "voce.banane"


@pytest.mark.parametrize("source", ["jsonl", "tsv"])
def test_pass2_no_removes_leaf_and_stays_terminal(tmp_path, source):
    overlay(tmp_path, "", (1, "voce.banane", 0.7, "quarantined"))
    if source == "jsonl":
        (tmp_path / "verify-pass2.jsonl").write_text(
            '{"product_id": 1, "match": false}\n'
        )
    else:
        (tmp_path / "kind_qwen_verified.tsv").write_text(
            "product_id\tleaf\tconfidence\treview_status\tmatch\n"
            "1\t\t\trejected\tfalse\n"
        )
    state = merge.read_overlays(tmp_path)
    assert 1 not in state.rows
    assert 1 in state.terminal


def test_missing_verified_logs_and_keeps_pass1(tmp_path, capsys):
    overlay(tmp_path, "", (1, "voce.banane", 0.7, "quarantined"))
    state = merge.read_overlays(tmp_path)
    assert state.rows[1]["review_status"] == "quarantined"
    assert "kind_qwen_verified.tsv" in capsys.readouterr().err


def test_custom_verified_path_respects_explicit_no(tmp_path):
    overlay(
        tmp_path,
        "_custom",
        (1, "voce.banane", 1, "published"),
        (2, "voce.banane", 1, "published"),
    )
    (tmp_path / "verify-pass2.jsonl").write_text('{"product_id": 1, "match": false}\n')
    state = merge.read_overlays(tmp_path, verified=tmp_path / "kind_qwen_custom.tsv")
    assert set(state.rows) == {2}
    assert state.terminal == {1, 2}


def test_qwen_new_and_rejected_then_unchanged_refresh(tmp_path, model):
    overlay(tmp_path, "", (1, "", 0, "rejected"), (2, "", 0, "quarantined"))
    rows = [
        listing(1, first_seen=date(2026, 12, 13)),
        listing(2),
        listing(3),
        listing(3, chain_product_id=888),
        listing(4, name="Banane", category="voce"),
    ]
    db = FakeDB(listings=rows)
    assert refresh.refresh(db, qwen_dir=tmp_path) == 0
    assert db.head_batch() == 8
    asyncio.run(qwen.fill(rows, tmp_path, {}))
    assert model == [[1, 3]]
    assert (tmp_path / "kind_qwen_20261215.tsv").is_file()
    assert refresh.refresh(db, qwen_dir=tmp_path) == 0
    assert db.head_batch() == 9
    report = db.batch_report(9)
    assert report["qwen_applied"] == 2
    assert report["qwen_applied_after_20261213"] == 1
    assert report["coverage_pct"] == 75
    assert report["priced_products"] == 4
    asyncio.run(qwen.fill(rows, tmp_path, {}))
    assert model == [[1, 3]]
    assert refresh.refresh(db, qwen_dir=tmp_path) == 0
    assert db.head_batch() == 9


def test_per_attempt_yield_and_same_day_resume(tmp_path, model, monkeypatch):
    # The first five drain before a lane arrives. No queued HTTP backlog.
    rows = [listing(pid) for pid in range(1, 13)]
    decisions = iter((True, False))
    monkeypatch.setattr(qwen, "admit", lambda: next(decisions))
    asyncio.run(qwen.fill(rows, tmp_path, {}))
    assert model == [[1, 2, 3, 4, 5]]
    assert merge.read_overlays(tmp_path).terminal == set(range(1, 6))

    monkeypatch.setattr(qwen, "admit", lambda: True)
    asyncio.run(qwen.fill(rows, tmp_path, {}))
    assert model[1:] == [[6, 7, 8, 9, 10], [11, 12]]
    assert merge.read_overlays(tmp_path).terminal == set(range(1, 13))
    asyncio.run(qwen.fill(rows, tmp_path, {}))
    assert len(model) == 3


def test_transport_retries_regated_and_not_terminal(tmp_path, model, monkeypatch):
    rows = [listing(1)]
    success = enrich_batch._post_completion
    attempts = []

    async def empty(*args):
        attempts.append(1)
        return "[]"

    monkeypatch.setattr(enrich_batch, "_post_completion", empty)
    decisions = iter((True, False))
    monkeypatch.setattr(qwen, "admit", lambda: next(decisions))
    asyncio.run(qwen.fill(rows, tmp_path, {}))
    assert len(attempts) == 1
    assert not list(tmp_path.glob("kind_qwen*"))
    monkeypatch.setattr(qwen, "admit", lambda: True)
    asyncio.run(qwen.fill(rows, tmp_path, {}))
    assert len(attempts) == 4
    assert not merge.read_overlays(tmp_path).terminal
    monkeypatch.setattr(enrich_batch, "_post_completion", success)
    asyncio.run(qwen.fill(rows, tmp_path, {}))
    assert model == [[1]]
    assert merge.read_overlays(tmp_path).terminal == {1}


def test_gate_idle_only_and_hold(tmp_path, monkeypatch):
    import subprocess

    hold = tmp_path / "ENGINE-HOLD"
    monkeypatch.setattr(qwen, "ENGINE_HOLD", hold)
    gauges: dict = dict(
        dispatch_ok=True,
        running=0,
        http_inflight=0,
        queue=0,
        retracted=0,
        paused=0,
        token_usage=0.1,
        clauses=dict(
            c1_queue=True, c2_token=True, c3_decode=True, c4_running_minus_http=True
        ),
    )

    def engine(cmd, **kwargs):
        assert cmd == ["engine-load", "--json", "--floor", "55"]
        assert kwargs["check"] is True
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(gauges))

    monkeypatch.setattr(subprocess, "run", engine)
    assert qwen.admit()
    for key in (
        "running",
        "http_inflight",
        "queue",
        "paused",
        "retracted",
        "token_usage",
    ):
        with monkeypatch.context() as patch:
            patch.setitem(gauges, key, 1)
            assert not qwen.admit()
    gauges["clauses"]["c3_decode"] = False
    assert not qwen.admit()
    gauges.clear()
    assert not qwen.admit()

    def refused(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "engine-load")

    monkeypatch.setattr(subprocess, "run", refused)
    assert not qwen.admit()
    hold.touch()
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("held"))
    assert not qwen.admit()


@pytest.mark.parametrize("suffix", ["_20261214", "_verified"])
def test_preserve_override_and_sibling_rule(tmp_path, model, suffix):
    rows = [
        listing(9584),
        listing(11),
        listing(11, name="Banane", category="voce"),
        listing(10, name="Banane"),
        listing(12, name="Banane", category="voce"),
    ]
    overrides = merge._read_overrides(merge.OVERRIDES)
    asyncio.run(qwen.fill(rows, tmp_path, overrides))
    assert not model
    overlay(
        tmp_path,
        suffix,
        *((pid, "meso.piletina", 1, "published") for pid in (9584, 10, 11, 12)),
    )
    assert set(merge.read_overlays(tmp_path).rows) == {9584, 10, 11, 12}
    db = FakeDB(listings=rows)
    assert refresh.refresh(db, qwen_dir=tmp_path) == 0
    facts = {r["product_id"]: r for r in db.active_facts()}
    assert facts[9584]["source"] == "review"
    assert facts[9584]["leaf_id"] == "voce.banane"
    assert facts[10]["leaf_id"] is None
    assert facts[11]["leaf_id"] is None
    assert facts[12]["source"] == "rule"
    assert facts[12]["leaf_id"] == "voce.banane"
    assert db.batch_report(8)["qwen_applied"] == 0


def test_fold_checks_unfolded_grocery_siblings(tmp_path):
    rows = [
        listing(1),
        listing(1, chain="lidl", chain_product_id=201, name="Banane", category="voce"),
        listing(2, chain="lidl"),
    ]
    db = FakeDB(listings=rows, folds=_seed()._folds)
    overlay(tmp_path, "_verified", (1, "meso.piletina", 1, "published"))
    assert refresh.refresh(db, qwen_dir=tmp_path) == 0
    (fact,) = db.active_facts()
    assert fact["product_id"] == 1 and fact["leaf_id"] is None
    assert db.batch_report(8)["qwen_applied"] == 0
    assert [r["chain_product_id"] for r in db.active_packs()] == [101]


def test_new_fold_and_overlay_only_rollback(tmp_path):
    db = FakeDB(
        listings=[listing(1)],
        folds=[
            dict(
                chain="konzum",
                price_date=date(2026, 12, 14),
                folded_at=datetime(2026, 12, 14, 14),
                verdict="folded",
            )
        ],
    )
    overlay(tmp_path, "_20261214", (1, "voce.banane", 0.99, "published"))
    assert refresh.refresh(db, qwen_dir=tmp_path) == 0
    first = db.batch_report(8)
    assert first["qwen_applied_after_20261213"] == 1
    assert first["coverage_pct"] == 100
    overlay(tmp_path, "_20261215", (1, "meso.piletina", 0.81, "published"))
    db._fail_on_packs = RuntimeError("interrupted publication")
    assert refresh.refresh(db, qwen_dir=tmp_path) == 1
    assert db.rolled_back and db.head_batch() == 8
    assert db.active_facts()[0]["leaf_id"] == "voce.banane"
    db._fail_on_packs = None
    assert refresh.refresh(db, qwen_dir=tmp_path) == 0
    assert db.active_facts()[0]["leaf_id"] == "meso.piletina"
    assert db.batch_report(9)["fold_keys"] == first["fold_keys"]


@pytest.mark.parametrize("entry", [refresh.main, merge.main])
@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql:///other",
        "postgresql:///cjena_stage_test?%64bname=other",
        "dbname=other",
    ],
)
def test_nonstage_rejected_before_io(entry, dsn, monkeypatch):
    import asyncpg

    monkeypatch.setattr(
        asyncpg, "connect", lambda *a, **k: pytest.fail("unsafe connect")
    )
    with pytest.raises(SystemExit) as exc:
        entry(["--dsn", dsn])
    assert exc.value.code == 2


@pytest.mark.parametrize("timer", [False, True])
def test_overlay_only_preserves_other_facts_and_every_pack(tmp_path, timer):
    rows = [listing(1, quantity="500", unit="g"), listing(2), listing(3)]
    off = dict(
        product_id=1,
        source="OFF",
        review_status="published",
        leaf_id="voce.banane",
        input_hash="off",
        brand="original",
    )
    unrelated = dict(off, product_id=3, source="qwen", confidence=0.9)
    packs = [
        dict(
            chain_product_id=cp,
            family="mass",
            size=500,
            inner_qty=500,
            pack_count=1,
            input_hash="pack",
        )
        for cp in (101, 102)
    ]
    report = {
        "fold_keys": ["previous"],
        "listing_fingerprints": sorted(map(refresh.listing_fingerprint, rows)),
    }
    pending = dict(
        chain="konzum",
        verdict="folded",
        price_date=date(2026, 12, 14),
        folded_at=datetime(2026, 12, 14, 14),
    )
    db = FakeDB(
        listings=rows,
        active_facts=[off, unrelated],
        active_packs=packs,
        report=report,
        folds=[pending] if timer else [],
    )
    overlay(tmp_path, "_verified", (2, "meso.piletina", 1, "published"))

    def run():
        return asyncio.run(refresh._arefresh(db, qwen_dir=tmp_path, overlay_only=timer))

    assert run() == 0
    assert db.active_facts()[0] == off
    assert db.active_facts()[1]["leaf_id"] == "meso.piletina"
    assert db.active_facts()[2] == unrelated
    assert db.active_packs() == packs
    assert db.batch_report(8)["fold_keys"] == report["fold_keys"]
    assert db.batch_report(8)["recomputed"] == 1
    # A pass-2 reversal must retract only the previously applied answer.
    (tmp_path / "verify-pass2.jsonl").write_text('{"product_id":2,"match":false}\n')
    assert run() == 0
    assert db.active_facts()[1]["leaf_id"] is None
    assert db.active_facts()[0] == off and db.active_packs() == packs
    assert run() == 0 and db.head_batch() == 9


def _credential_dir(tmp_path, password="s3cret-Value/42"):
    """A stand-in for $CREDENTIALS_DIRECTORY holding the writer credential."""
    cred = tmp_path / "creds"
    cred.mkdir()
    (cred / merge.CREDENTIAL_NAME).write_text(password + "\n")
    return cred


@pytest.mark.parametrize("name", ["cjena-facts", "cjena-facts-qwen"])
def test_unit_entry_point(name, tmp_path):
    unit = Path("ops/systemd", name + ".service").resolve()
    config = ConfigParser(interpolation=None, strict=False)
    config.read(unit)
    service = config["Service"]
    cwd = Path(service["WorkingDirectory"].replace("%Y", str(unit.parent)))
    cmd = shlex.split(service["ExecStart"])
    # CI installs uv on PATH outside the rig's /usr/bin.
    assert cmd[0] == "/usr/bin/uv"
    if not Path(cmd[0]).exists():
        cmd[0] = shutil.which("uv") or cmd[0]
    env = {}
    if name == "cjena-facts":
        # No credential delivered: the unit's command must fail closed.
        cmd[cmd.index("--qwen-dir") + 1] = str(tmp_path)
    else:
        cmd.append("--help")
    result = subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "UV_NO_SYNC": "1",
            "UV_OFFLINE": "1",
            "UV_NO_CACHE": "1",
            "UV_PROJECT_ENVIRONMENT": sys.prefix,
            "TMPDIR": str(tmp_path),
            **env,
        },
    )
    if name == "cjena-facts":
        assert result.returncode == 2, result.stderr
        assert "missing systemd credential importer-db-password.cred" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    assert "scripts.facts.refresh" in result.stdout and "--qwen" in result.stdout


def test_production_unit_and_manual_default(monkeypatch, tmp_path):
    import asyncpg

    config = ConfigParser(interpolation=None)
    config.read("ops/systemd/cjena-facts.service")
    service = config["Service"]
    cmd = shlex.split(service["ExecStart"])
    args = cmd[cmd.index("scripts.facts.refresh") + 1 :]
    assert args[:2] == ["--prod", "--qwen-dir"]
    args[2] = str(tmp_path)
    # #713: the unit delivers the writer password as a systemd credential only.
    assert "EnvironmentFile" not in service
    assert service["LoadCredentialEncrypted"].startswith(merge.CREDENTIAL_NAME + ":")
    cred = _credential_dir(tmp_path)
    prod = "postgresql://cjena_rw:s3cret-Value%2F42@127.0.0.1:5432/cjena"
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred))
    monkeypatch.setenv("CJENA_DSN", "postgresql://env:ignored@example.invalid/cjena")
    monkeypatch.delenv("DB_DSN", raising=False)
    connect = AsyncMock(return_value=AsyncMock())
    monkeypatch.setattr(asyncpg, "connect", connect)
    (tmp_path / ".database").write_text("cjena\n")
    (tmp_path / "facts_overrides.tsv").write_text(
        "product_id\tleaf\tsource\n101\tvoce.banane\thuman\n"
    )
    db = _seed()
    db._active_facts[0]["source"] = "review"
    db._listings[0] = listing(101)
    run = refresh._arefresh
    monkeypatch.setattr(refresh, "_arefresh", lambda adapter, **kw: run(db, **kw))
    # With the writer credential delivered, even a bare manual run targets
    # production (and still demands the bound overlay dir); env DSNs are ignored.
    with pytest.raises(SystemExit, match="2"):
        refresh.main([])
    assert refresh.main(["--qwen-dir", str(tmp_path)]) == 0
    connect.assert_awaited_once_with(prod)
    assert db.head_batch() == 8
    (fact,) = db.active_facts()
    assert (fact["leaf_id"], fact["source"]) == ("voce.banane", "review")
    monkeypatch.delenv("CREDENTIALS_DIRECTORY")
    for extra in ([], ["--dsn", merge.STAGING_DSN]):
        with pytest.raises(SystemExit, match="2"):
            refresh.main(args + extra)
    assert connect.await_count == 1


@pytest.mark.parametrize("entry", [refresh.main, merge.main])
def test_production_refuses_unbound_or_staging_files(entry, tmp_path, monkeypatch):
    import asyncpg

    monkeypatch.setattr(asyncpg, "connect", lambda *a: pytest.fail("unsafe connect"))
    monkeypatch.setattr(merge, "_read_tsv", lambda *a: pytest.fail("unsafe read"))
    args = [
        "--prod",
        "--dsn",
        "postgresql://example.invalid/cjena",
        "--qwen-dir",
        str(tmp_path),
    ]
    for db in (None, "cjena_stage_grocery"):
        if db:
            (tmp_path / ".database").write_text(db)
        with pytest.raises(SystemExit, match="2"):
            entry(args)


def test_release_seed_matches_unit(tmp_path, monkeypatch):
    steps = (
        Path("docs/contracts/product-facts.md").read_text().split("## Release steps")[1]
    )
    config = ConfigParser(interpolation=None)
    config.read("ops/systemd/cjena-facts.service")
    service = config["Service"]
    assert service["LoadCredentialEncrypted"] in steps
    for banned in (
        "EnvironmentFile",
        "facts.env",
        "PGPASSWORD",
        "CJENA_DSN",
        "systemd-creds",
    ):
        assert banned not in steps
    assert r"printf 'cjena\n'" in steps and "$dir/.database" in steps
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential_dir(tmp_path)))
    seed = next(
        line for line in steps.splitlines() if " -m scripts.facts.merge " in line
    )
    args = shlex.split(seed.split(" -m scripts.facts.merge ")[1])
    assert "--dsn" not in args  # no DSN, hence no password, on argv
    i = args.index("--qwen-dir") + 1
    assert f"dir={args[i]}" in steps
    assert f"--qwen-dir {args[i]}" in service["ExecStart"]
    args[i] = str(tmp_path)
    (tmp_path / ".database").write_text("cjena\n")
    (tmp_path / "leaf.tsv").write_text(
        "product_id\tleaf\treview_status\n7\t\tunknown\n"
    )
    (tmp_path / "pack.tsv").write_text("chain_product_id\n")
    (tmp_path / "facts_overrides.tsv").write_text(
        "product_id\tleaf\tsource\n7\tvoce.banane\thuman\n"
    )
    load = AsyncMock(return_value=1)
    monkeypatch.setattr(merge, "load_staging", load)
    assert merge.main(args) == 0
    (call,) = load.await_args_list
    assert call.args[1][0]["source"] == "review"
    assert not call.kwargs["apply_migration"]


def test_merge_bound_verified_overlay(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential_dir(tmp_path)))
    (tmp_path / ".database").write_text("cjena\n")
    (tmp_path / "leaf.tsv").write_text(
        "product_id\tleaf\treview_status\n9584\t\tunknown\n"
    )
    overlay(tmp_path, "_verified", (9584, "meso.piletina", 1, "published"))
    load = AsyncMock(return_value=8)
    monkeypatch.setattr(merge, "load_staging", load)
    args = [
        "--prod",
        "--dsn",
        "postgresql://example.invalid/cjena",
        "--qwen-dir",
        str(tmp_path),
        "--no-pack",
    ]
    assert merge.main(args) == 0
    (fact,) = load.await_args_list[0].args[1]
    assert (fact["leaf_id"], fact["source"]) == ("meso.piletina", "qwen")
    with pytest.raises(SystemExit, match="2"):
        merge.main([*args, "--overrides", str(merge.OVERRIDES)])


def test_round_the_clock_timer():
    units = Path("ops/systemd")
    config = ConfigParser(strict=False, interpolation=None)
    config.read(
        [units / f"cjena-facts-qwen.{suffix}" for suffix in ("timer", "service")]
    )
    assert "OnCalendar" not in config["Timer"]
    assert config["Timer"]["OnUnitInactiveSec"]
    cmd = config["Service"]["ExecStart"]
    assert "scripts.facts.refresh --qwen" in cmd and merge.STAGING_DSN in cmd
    assert "--prod" not in cmd and config["Service"]["Nice"] == "19"


def test_staging_cli_with_simulated_database_and_model(tmp_path, model, monkeypatch):
    """Seed, publish via the timer, reseed, then test recovery and a fold."""
    import asyncpg

    monkeypatch.delenv("CJENA_DSN", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    conn = AsyncMock()
    connect = AsyncMock(return_value=conn)
    monkeypatch.setattr(asyncpg, "connect", connect)
    rank = AsyncMock(return_value={2: 3})
    monkeypatch.setattr(enrich_batch, "_facts_offer_counts", rank)
    reports = []
    locked = False

    async def fetchval(sql, *args):
        if "pg_try_advisory_lock" in sql:
            return True
        if "INSERT INTO cjena.facts_batch" in sql:
            assert locked and "RETURNING id" in sql and "(id," not in sql
            reports.append(json.loads(args[2]))
            return len(reports)
        assert "report->>'overlay_sha'" in sql
        return reports[-1].get("overlay_sha")

    conn.fetchval.side_effect = fetchval
    rows = [listing(1), listing(2), listing(3)]
    overlay(tmp_path, "", (1, "", 0, "rejected"), (3, "", 0, "quarantined"))

    async def fetch(sql, *args):
        if "NOT EXISTS" in sql:
            assert "f.review_status = 'published'" in sql
            assert "konzum" in args[0]
            return rows
        if "fold_runs" in sql:
            return [
                dict(
                    chain="konzum",
                    price_date=date(2026, 12, 14),
                    folded_at=datetime(2026, 12, 14, 14),
                    verdict="folded",
                )
            ]
        if "AS first_seen" in sql:
            assert "Europe/Zagreb" in sql
            assert all(isinstance(d, date) for d in args[2])
            return rows
        if "cp.product_id = ANY" in sql:
            assert "lidl" in args[1]
            return rows
        if "SELECT cp.id AS chain_product_id" in sql:
            return rows
        assert "_active" in sql
        return []

    async def fetchrow(sql, *args):
        if "SELECT report" in sql:
            return {"report": json.dumps(reports[-1])}
        return {"batch_id": len(reports)}

    async def execute(sql, *args):
        nonlocal locked
        if sql == "BEGIN" and reports:
            assert model == [[2, 1]]
            assert (tmp_path / "kind_qwen_20261215.tsv").exists()
        if "pg_advisory_xact_lock(hashtext('cjena.facts_head'))" in sql:
            assert conn.execute.await_args_list[-2].args == ("BEGIN",)
            locked = True
        if sql.startswith(("UPDATE cjena.facts_head", "INSERT INTO cjena.facts_head")):
            assert locked and args == (len(reports),)
        if sql == "COMMIT":
            assert locked
            locked = False

    facts = []

    async def executemany(sql, records):
        if "product_facts" in sql:
            facts.extend(records)

    conn.fetch.side_effect = fetch
    conn.fetchrow.side_effect = fetchrow
    conn.execute.side_effect = execute
    conn.executemany.side_effect = executemany
    seed = (merge.STAGING_DSN, [], "taxonomy", "rules")
    assert asyncio.run(merge.load_staging(*seed)) == 1
    assert not locked
    connect.reset_mock()
    # Luna #626 r10 f2: an explicit staging --qwen-dir must carry a matching
    # .database marker; seed it so the CLI binds to this dir.
    (tmp_path / ".database").write_text("cjena_stage_grocery\n")
    args = ["--qwen-dir", str(tmp_path)]
    assert refresh.main(["--qwen", *args]) == 0
    connect.assert_awaited_once_with(merge.STAGING_DSN)
    rank.assert_awaited_once_with([1, 2], merge.STAGING_DSN)
    assert [r[1] for r in facts if r[8] == "qwen"] == [1, 2]
    assert reports[-1]["coverage_pct"] == 66.6667
    assert reports[-1]["qwen_applied_after_20261213"] == 2
    assert conn.execute.await_args.args == ("COMMIT",)
    assert len(reports) == 2 and {r[0] for r in facts} == {2}
    assert asyncio.run(merge.load_staging(*seed)) == 3
    assert not locked
    # Simulate rollback between the atomic export and advancing the DB head.
    del reports[1:]
    assert refresh.main(["--qwen", *args]) == 0
    assert len(reports) == 2 and model == [[2, 1]]
    assert refresh.main(["--qwen", *args]) == 0
    assert len(reports) == 2
    overlay(tmp_path, "_20261216", (3, "voce.banane", 0.95, "published"))
    assert refresh.main(args) == 0
    assert reports[-1]["coverage_pct"] == 100
    assert model == [[2, 1]]
    assert refresh.main(args) == 0
    assert len(reports) == 3


def test_facts_request_constrains_length_and_leaf():
    request = enrich_batch._build_request(
        {"names": [{"product_id": 1, "name": "Artikl"}]}, "facts"
    )
    schema = request["response_format"]["json_schema"]["schema"]
    assert schema["minItems"] == schema["maxItems"] == 1
    leaves = schema["items"]["properties"]["leaf_id"]["enum"]
    assert "voce.banane" in leaves and "unknown" in leaves


def test_resume_preserves_export_if_cache_missing(tmp_path, model):
    overlay(tmp_path, "_20261215", (1, "meso.piletina", 1, "published"))
    asyncio.run(qwen.fill([listing(1), listing(2)], tmp_path, {}))
    assert model == [[2]]
    state = merge.read_overlays(tmp_path)
    assert state.rows[1]["leaf"] == "meso.piletina"
    assert state.rows[2]["leaf"] == "voce.banane"


def test_candidates_populates_off_tags(monkeypatch):
    # Luna #626 r9 f1: candidates() must select OFF tags so residue() has the
    # classification evidence; previously off_tags was never populated.
    ean = "3830048301008"  # valid GS1 check digit
    monkeypatch.setattr(qwen, "load_grocery_scope", lambda: ["kaufland"])
    monkeypatch.setattr(qwen.kind_rules, "_OFF_CACHE", {ean: "en:skyrs"})

    class FakeConn:
        async def fetch(self, sql, params):
            assert params == ["kaufland"]
            return [
                {
                    "product_id": 11,
                    "chain_product_id": 21,
                    "chain": "kaufland",
                    "name": "MLEKO CJELOVITO 1L",
                    "category": "",
                    "ean": ean,
                }
            ]

    rows = asyncio.run(qwen.candidates(FakeConn()))
    assert rows[0]["off_tags"] == "en:skyrs"


def test_off_tags_change_residue_eligibility():
    # A product whose EAN carries an OFF tag is classified (source=off) and is
    # NOT facts residue, so it never goes to Qwen; a product with no OFF
    # evidence stays residue. Pins the eligibility effect Luna #626 r9 f1.
    rows = [
        {
            "product_id": 1,
            "name": "MLEKO CJELOVITO 1L",
            "category": "",
            "ean": None,
            "off_tags": "en:skyrs",
        },
        {
            "product_id": 2,
            "name": "XYZ NEPOZNATI PROIZVOD",
            "category": "",
            "ean": None,
            "off_tags": "",
        },
    ]
    pids = {r["product_id"] for r in qwen.residue(rows, excluded=set())}
    assert 1 not in pids  # OFF tag -> classified, not residue
    assert 2 in pids  # no OFF evidence -> no_match -> residue


SECRET = "Zx9-sentinel/WRITER+pw=42"


def _tree(root):
    return [p for p in Path(root).rglob("*") if p.is_file()]


def test_secret_never_written_or_logged(tmp_path, monkeypatch, capsys, caplog):
    """#713: a secret-shaped writer password must reach only asyncpg.connect —
    never a file this code writes, argv, stdout/stderr, logs or the env."""
    import asyncpg

    work = tmp_path / "work"
    work.mkdir()
    cred = _credential_dir(tmp_path, SECRET)
    monkeypatch.chdir(work)
    monkeypatch.setenv("TMPDIR", str(work))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred))
    for key in ("CJENA_DSN", "DB_DSN", "PGPASSWORD"):
        monkeypatch.delenv(key, raising=False)
    env_before = dict(__import__("os").environ)
    databound = tmp_path / "bound"
    databound.mkdir()
    (databound / ".database").write_text("cjena\n")
    (databound / "facts_overrides.tsv").write_text("product_id\tleaf\tsource\n")
    (databound / "leaf.tsv").write_text("product_id\tleaf\treview_status\n")
    (databound / "pack.tsv").write_text("chain_product_id\n")
    seen = []

    async def connect(dsn, *a, **kw):
        seen.append(dsn)
        raise OSError("connection refused")

    monkeypatch.setattr(asyncpg, "connect", connect)
    argv = ["--prod", "--qwen-dir", str(databound)]
    with caplog.at_level("DEBUG"):
        with pytest.raises(OSError):
            refresh.main(argv)
        with pytest.raises(OSError):
            merge.main(argv)
    assert len(seen) == 2 and all(
        SECRET.replace("/", "%2F").replace("+", "%2B").replace("=", "%3D") in d
        for d in seen
    )
    out = capsys.readouterr()
    haystacks = [
        out.out,
        out.err,
        caplog.text,
        " ".join(argv),
        repr(dict(__import__("os").environ)),
    ]
    encoded = SECRET.replace("/", "%2F")
    assert not any(SECRET in h or encoded in h for h in haystacks)
    assert dict(__import__("os").environ) == env_before
    for path in _tree(work) + [p for p in _tree(databound)]:
        assert SECRET not in path.read_text(errors="ignore"), path
    assert not list(work.iterdir())


def test_missing_credential_fails_closed(tmp_path, monkeypatch, capsys):
    import asyncpg

    monkeypatch.setattr(asyncpg, "connect", lambda *a: pytest.fail("connected"))
    monkeypatch.setenv("CJENA_DSN", "postgresql://w:envpw@127.0.0.1/cjena")
    for cred_dir in (None, str(tmp_path)):  # unset, and set but file absent
        if cred_dir is None:
            monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        else:
            monkeypatch.setenv("CREDENTIALS_DIRECTORY", cred_dir)
        for entry in (refresh.main, merge.main):
            with pytest.raises(SystemExit, match="2"):
                entry(["--prod", "--qwen-dir", str(tmp_path)])
            err = capsys.readouterr().err
            assert "missing systemd credential importer-db-password.cred" in err
            assert "envpw" not in err
    # a password-bearing DSN is refused, and never echoed back
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential_dir(tmp_path)))
    with pytest.raises(SystemExit, match="2"):
        refresh.main(["--prod", "--dsn", f"postgresql://w:{SECRET}@h/cjena"])
    assert SECRET not in capsys.readouterr().err


@pytest.mark.parametrize(
    "query",
    [
        "password=LEAKED",
        "passfile=/x",
        "sslpassword=x",
        "service=other",
        "PASSWORD=LEAKED",
        "sslmode=require&password=LEAKED",
        "application_name=x",
        "host=/tmp",
    ],
)
def test_prod_dsn_refuses_query_credentials_and_unknown_params(
    tmp_path, monkeypatch, capsys, query
):
    import argparse

    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential_dir(tmp_path)))
    dsn = f"postgresql://cjena_rw@127.0.0.1:5432/cjena?{query}"
    with pytest.raises(SystemExit, match="2"):
        merge.production_dsn(argparse.ArgumentParser(), dsn)
    assert "LEAKED" not in capsys.readouterr().err


def test_prod_dsn_allows_sslmode(tmp_path, monkeypatch):
    import argparse

    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential_dir(tmp_path)))
    out = merge.production_dsn(
        argparse.ArgumentParser(),
        "postgresql://cjena_rw@127.0.0.1:5432/cjena?sslmode=require",
    )
    assert out.endswith("@127.0.0.1:5432/cjena?sslmode=require")


def test_repo_never_persists_credentials():
    """Static guard: no unit, doc or code path writes a credential to an
    env file, argv or the environment."""
    root = Path(".")
    unit = (root / "ops/systemd/cjena-facts.service").read_text()
    assert "EnvironmentFile" not in unit and "facts.env" not in unit
    assert "LoadCredentialEncrypted=importer-db-password.cred:" in unit
    doc = (root / "docs/contracts/product-facts.md").read_text()
    code = "".join(
        (root / f"scripts/facts/{n}.py").read_text() for n in ("refresh", "merge")
    )
    for text in (unit, doc, code):
        for banned in ("facts.env", "PGPASSWORD=", "systemd-creds decrypt"):
            assert banned not in text, banned
    assert 'environ.get("CJENA_DSN")' not in code and "DB_DSN" not in code
