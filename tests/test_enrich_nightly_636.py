"""cr#636 (ENRICH-WEB 7): nightly arrival outcomes + coverage scoreboard.

Proving command: .venv/bin/python -B -m pytest -s -p no:cacheprovider
--basetemp=.pytest-636 -q tests/test_enrich_nightly_636.py
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import uuid
from datetime import UTC, date, datetime, timedelta

from scripts.enrich.nightly import (
    _psql,
    build_scoreboard,
    classify_arrivals,
    load_catalogue_rows,
    load_outcomes,
    scan_off_matched,
    write_outcomes,
    write_scoreboard,
)

# The test asserts decided_at (now()) is within 24 h of run_date, so the run
# date must track the wall clock — a fixed date breaks after midnight UTC.
RUN_DATE = datetime.now(UTC).date()


def _admin_dsn() -> str:
    """First reachable postgres maintenance DSN (same order as
    tests/test_off_import.py): CI service container, then local peer auth."""
    for dsn in (
        os.environ.get("CJENA_CI_DSN"),
        "postgresql://postgres:postgres@localhost:5432/postgres",
        "postgresql:///postgres",
    ):
        if not dsn:
            continue
        r = subprocess.run(
            ["psql", dsn, "-tAc", "SELECT 1"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip() == "1":
            return dsn
    raise RuntimeError("no postgres reachable for live-DB tests")


def _db_dsn(admin: str, database: str) -> str:
    prefix, _, _ = admin.rpartition("/")
    return f"{prefix}/{database}"


def _fresh_db(name: str) -> str:
    import subprocess

    admin = _admin_dsn()
    r = subprocess.run(
        [
            "psql",
            admin,
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
            "-c",
            f"CREATE DATABASE {name};",
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    return _db_dsn(admin, name)


def _drop_db(name: str) -> None:
    subprocess.run(
        ["psql", _admin_dsn(), "-q", "-c", f"DROP DATABASE IF EXISTS {name};"],
        capture_output=True,
    )


def test_arrival_gets_terminal_outcome_within_24h():
    """Guide test 1: arrivals get ONE terminal outcome each; decided_at
    within 24 h of the run date; reruns are idempotent and never
    overwrite an existing outcome."""
    db = f"off_test_arrival_{uuid.uuid4().hex}"
    dsn = _fresh_db(db)
    try:
        # decided_at uses PostgreSQL now(), independent of the OFF snapshot.
        run_date = date.fromisoformat(_psql(dsn, "SELECT CURRENT_DATE").strip())
        rows = [
            ("7613287379306", "matched_off"),
            ("4006381333931", "no_source"),
        ]
        inserted = write_outcomes(dsn, rows, run_date)
        assert inserted == 2

        r = subprocess.run(
            [
                "psql",
                dsn,
                "-tA",
                "-c",
                "SELECT ean || '|' || outcome || '|' || (decided_at >= run_date::timestamptz)"
                " || '|' || (decided_at < run_date::timestamptz + interval '24 hours')"
                " FROM enrich_outcome ORDER BY ean",
            ],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr
        lines = r.stdout.strip().splitlines()
        assert len(lines) == 2
        # ORDER BY ean: 4006... before 7613...; booleans render as true.
        assert lines[0] == "4006381333931|no_source|true|true"
        assert lines[1] == "7613287379306|matched_off|true|true"

        # Rerun: idempotent, zero new rows, outcome never overwritten.
        again = write_outcomes(dsn, rows + [("7613287379306", "no_source")], run_date)
        assert again == 0
        assert load_outcomes(dsn) == {"7613287379306", "4006381333931"}
        r = subprocess.run(
            [
                "psql",
                dsn,
                "-tA",
                "-c",
                "SELECT outcome FROM enrich_outcome WHERE ean='7613287379306'",
            ],
            capture_output=True,
            text=True,
        )
        assert r.stdout.strip() == "matched_off"
    finally:
        _drop_db(db)


def test_catalogue_query_groups_per_chain(tmp_path):
    """The per-chain catalogue SQL runs against a real (minimal) schema:
    one row per (chain, ean) with distinct listing counts."""
    # Relative to RUN_DATE (today): fixed dates leave the listing window.
    yesterday, two_days_ago = RUN_DATE - timedelta(days=1), RUN_DATE - timedelta(days=2)
    db = f"off_test_catalogue_{uuid.uuid4().hex}"
    dsn = _fresh_db(db)
    try:
        subprocess.run(
            [
                "psql",
                dsn,
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
                "-c",
                f"""
CREATE TABLE chains (id SERIAL PRIMARY KEY, code TEXT UNIQUE);
CREATE TABLE products (id SERIAL PRIMARY KEY, ean TEXT);
CREATE TABLE chain_products (id SERIAL PRIMARY KEY, product_id INT, chain_id INT);
CREATE TABLE chain_prices (id SERIAL PRIMARY KEY, chain_product_id INT, price_date DATE);
INSERT INTO chains (code) VALUES ('boso'), ('ntl');
INSERT INTO products (ean) VALUES ('7613287379306'), ('4006381333931');
INSERT INTO chain_products (product_id, chain_id) VALUES
  (1, 1), (1, 2), (2, 1);
-- two price rows for the same listing in the window: counted once.
INSERT INTO chain_prices (chain_product_id, price_date) VALUES
  (1, '{two_days_ago}'), (1, '{yesterday}'), (2, '{yesterday}'), (3, '{yesterday}');
""",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        rows = load_catalogue_rows(dsn, RUN_DATE)
        by_pair = {(c, e): lst for c, e, lst in rows}
        assert by_pair[("boso", "7613287379306")] == 1
        assert by_pair[("ntl", "7613287379306")] == 1
        assert by_pair[("boso", "4006381333931")] == 1
        assert len(rows) == 3
    finally:
        _drop_db(db)


def _fixture_dump(tmp_path) -> str:
    """OFF dump fixture: one fresh label-facts+photo row, one fresh
    photo-only row via the image_url fallback, one nutrition-only row
    (NOT label_facts), one quarantined recent-edit row, one
    missing-timestamp row."""
    dump = tmp_path / "off.csv.gz"
    # Relative to RUN_DATE: a fixed stamp is one day old enough to qualify.
    recent = datetime.combine(RUN_DATE - timedelta(days=1), datetime.min.time(), UTC)
    recent_edit = str(int(recent.timestamp()))
    rows = [
        # code, last_modified_t, ingredients_text, nutrition, image_front_url, image_url
        (
            "07613287379306",
            "1794787200",
            "Milk, salt",
            '{"energy_kcal":64}',
            "https://images.openfoodfacts.org/a.jpg",
            "",
        ),
        (
            "04006381333931",
            "1794787200",
            "",
            "",
            "",
            "https://images.openfoodfacts.org/b.jpg",
        ),
        ("0000000000003", "1794787200", "", '{"energy_kcal":10}', "", ""),
        ("0000000000001", recent_edit, "Recent edit", "", "", ""),
        ("0000000000002", "", "No timestamp", "", "", ""),
    ]
    body = "code\tlast_modified_t\tingredients_text\tnutrition\timage_front_url\timage_url\n"
    body += "".join("\t".join(r) + "\n" for r in rows)
    with gzip.open(dump, "wt", encoding="utf-8") as fh:
        fh.write(body)
    return str(dump)


def test_scan_off_matched_quarantine_and_fields(tmp_path):
    """Guide edge case: quarantined rows (recent edit, missing timestamp)
    never match; fresh rows classify into label_facts / photo."""
    dump = _fixture_dump(tmp_path)
    fields = scan_off_matched(__import__("pathlib").Path(dump), RUN_DATE)
    # 1794787200 = 2026-11-16 ~30d before 2026-12-16 -> qualifies.
    # label_facts == ingredients_text (ceiling definition); the
    # nutrition-only row does NOT count.
    assert fields["label_facts"] == {"7613287379306"}
    # photo counts the image_url fallback too.
    assert fields["photo"] == {"7613287379306", "4006381333931"}


def test_classify_arrivals_only_new_eans():
    catalogue = {"7613287379306", "4006381333931", "0000000000009"}
    existing = {"4006381333931"}
    off_matched = {"7613287379306"}
    rows = classify_arrivals(existing, catalogue, off_matched)
    assert ("7613287379306", "matched_off") in rows
    assert ("0000000000009", "no_source") in rows
    # The existing EAN gets no new outcome row.
    assert all(e != "4006381333931" for e, _o in rows)


def test_scoreboard_written_per_field_and_chain(tmp_path):
    """Guide test 2: scoreboard md + json exist, json parses, carries
    per-field and per-chain counts + listing weights, target flags."""
    catalogue_rows = [
        ("boso", "7613287379306", 3),
        ("ntl", "7613287379306", 2),
        ("boso", "4006381333931", 5),
    ]
    off_fields = {
        "label_facts": {"7613287379306"},
        "photo": {"7613287379306", "4006381333931"},
    }
    report = build_scoreboard(catalogue_rows, off_fields, RUN_DATE)
    assert report["label_facts"] == {"products": 1, "listings": 5}
    assert report["photo_url_coverage"] == {"products": 2, "listings": 10}
    assert report["catalogue_products"] == 2
    assert report["per_chain"]["boso"]["label_facts"] == {"products": 1, "listings": 3}
    assert report["per_chain"]["ntl"]["photo"] == {"products": 1, "listings": 2}
    assert report["targets"] == {"label_facts": 10_000, "photo": 20_900}
    assert report["met"]["label_facts"] is False  # 1 < 10,000
    assert report["met"]["photo"] is False  # decode count not supplied

    # Luna r1: a leading-zero catalogue EAN matches the normalized OFF set
    # per chain as well.
    lz_rows = [("boso", "07613287379306", 4)]
    lz_report = build_scoreboard(
        lz_rows, {"label_facts": {"7613287379306"}, "photo": set()}, RUN_DATE
    )
    assert lz_report["per_chain"]["boso"]["label_facts"] == {
        "products": 1,
        "listings": 4,
    }
    assert lz_report["label_facts"] == {"products": 1, "listings": 4}

    md_path, json_path = write_scoreboard(tmp_path, report)
    assert md_path.exists() and json_path.exists()
    parsed = json.loads(json_path.read_text())
    assert parsed["snapshot_date"] == RUN_DATE.isoformat()
    md = md_path.read_text()
    assert "| boso |" in md and "| ntl |" in md
    assert "label_facts" in md and "photo" in md
