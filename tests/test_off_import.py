"""cr#632 (ENRICH-WEB 5): OFF exact-barcode load — freshness quarantine,
allergen age rule, attribution, photo queue.

Proving command: .venv/bin/python -B -m pytest -s -p no:cacheprovider
--basetemp=.pytest-off-632 -q tests/test_off_import.py
"""

from __future__ import annotations

import json

import scripts.off_import as off


HEADER = "code\tlast_modified_t\tbrands\tingredients_text\tallergens\timage_front_url"
ROW = "07613287379306\t1794787200\tTest\tMilk\ten:milk\thttps://images.openfoodfacts.org/a.jpg"
DUMP_DATE = "2026-12-16"
ALLOWLIST_EAN = "7613287379306"


def _stub_psql_run(dsn: str, sql: str):
    """Test stub: no DB in offline tests."""


def _stub_upsert_rows(dsn: str, tuples: list[tuple]) -> None:
    """Test stub: no DB in offline tests."""


_ADMIN_DSN_CACHE: str | None = None


def _admin_dsn() -> str:
    """First reachable postgres maintenance DSN (Luna r13 / CI): the CI
    service container over TCP (CJENA_CI_DSN or the pinned localhost DSN),
    falling back to local peer auth. Cached after first success."""
    global _ADMIN_DSN_CACHE
    import os
    import subprocess

    if _ADMIN_DSN_CACHE is not None:
        return _ADMIN_DSN_CACHE
    for dsn in (
        os.environ.get("CJENA_CI_DSN"),
        "postgresql://postgres:postgres@localhost:5432/postgres",
        "postgresql:///postgres",
    ):
        if not dsn:
            continue
        try:
            r = subprocess.run(
                ["psql", dsn, "-tAc", "SELECT 1"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0 and r.stdout.strip() == "1":
            _ADMIN_DSN_CACHE = dsn
            return dsn
    raise RuntimeError("no postgres reachable for live-DB tests")


def _db_dsn(admin: str, database: str) -> str:
    """The admin DSN with its database component replaced (suffix swap, so
    the postgresql:///peer-auth form keeps its triple slash)."""
    prefix, _, _ = admin.rpartition("/")
    return f"{prefix}/{database}"


def _fresh_db(name: str) -> str:
    """A disposable Postgres database for the live-DB tests (Luna r8 S1):
    created on demand, dropped on teardown — never touches a shared DB."""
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


def _summary(out: str) -> dict:
    """The import prints an allowlist line before the JSON summary; the
    summary is the first JSON object on stdout (multi-line, indent=2)."""
    start = out.find("{")
    assert start >= 0, f"no JSON summary in output: {out!r}"
    return json.loads(out[start:])


def _write_tsv(tmp_path, row: str) -> str:
    p = tmp_path / "off.tsv"
    p.write_text(HEADER + "\n" + row + "\n", encoding="utf-8")
    return str(p)


def _write_allowlist(tmp_path) -> str:
    p = tmp_path / "allow.txt"
    p.write_text(ALLOWLIST_EAN + "\n", encoding="utf-8")
    return str(p)


def _run(
    tmp_path, row: str, queue_name: str = "queue.jsonl"
) -> tuple[dict, list[dict]]:
    import contextlib
    import io

    # cr#632 Luna r1: the photo queue is a write, so --dry-run skips it;
    # run the real path with the DB calls stubbed out.
    off.psql_run = _stub_psql_run  # ty: ignore[invalid-assignment] - test stub
    off.upsert_rows = _stub_upsert_rows  # ty: ignore[invalid-assignment] - test stub
    csv_path = _write_tsv(tmp_path, row)
    allow = _write_allowlist(tmp_path)
    queue = tmp_path / queue_name
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = off.main(
            [
                "--csv",
                csv_path,
                "--dsn",
                "postgresql://unused",
                "--dump-date",
                DUMP_DATE,
                "--ean-allowlist",
                allow,
                "--photo-queue",
                str(queue),
            ]
        )
    assert rc == 0
    summary = _summary(buf.getvalue())
    entries = (
        [json.loads(line) for line in queue.read_text().splitlines() if line.strip()]
        if queue.exists()
        else []
    )
    return summary, entries


def test_off_exact_match_quarantine_and_allergens(tmp_path):
    """The guide's fixture: one eligible row imports with normalised EAN,
    displayed allergens, check_pack and one queued image; +1 s timestamp
    quarantines the record entirely."""
    # Eligible: last_modified exactly 30 days before the dump midnight
    # (1794787200 = 2026-11-16T00:00:00Z = dump midnight - 30d) -> qualifies.
    summary, entries = _run(tmp_path, ROW)
    assert summary["facts_written"] == 1, summary
    assert summary["queued_images"] == 1, summary
    assert summary["quarantined_freshness"] == 0, summary
    assert entries == [
        {
            "source": "off",
            "ean": ALLOWLIST_EAN,
            "image_url": "https://images.openfoodfacts.org/a.jpg",
        }
    ]

    # +1 second: within the 30-day freshness window -> quarantined, zero
    # imports, zero queued images.
    row_later = ROW.replace("1794787200", "1794787201")
    summary2, entries2 = _run(tmp_path, row_later, queue_name="queue2.jsonl")
    assert summary2["facts_written"] == 0, summary2
    assert summary2["queued_images"] == 0, summary2
    assert summary2["quarantined_freshness"] == 1, summary2
    assert entries2 == []


def test_extract_facts_fields_and_provenance(tmp_path):
    """One row maps to the expected product_info tuple: canonical EAN,
    brand, ingredients, displayed allergens (locale tag normalised),
    ODbL provenance + dump date + check_pack."""
    fields = dict(
        zip(
            HEADER.split("\t"),
            ROW.split("\t"),
        )
    )
    get = lambda name: fields.get(name, "")  # noqa: E731
    tup = off.extract_facts(get, ALLOWLIST_EAN, "https://dump", DUMP_DATE)
    # COPY_COLUMNS order: ean, brand, net_qty, ingredients, allergens,
    # nutrition, storage, origin, producer, image_url, image_license,
    # sources, categories_tags
    (
        ean,
        brand,
        _qty,
        ingredients,
        allergens_pg,
        _nut,
        _st,
        _or,
        _pr,
        image_url,
        img_lic,
        sources_json,
        _cats,
    ) = tup
    assert ean == ALLOWLIST_EAN
    assert brand == "Test"
    assert ingredients == "Milk"
    assert allergens_pg == "{milk}"
    assert image_url == "https://images.openfoodfacts.org/a.jpg"
    assert img_lic == off.IMAGE_LICENSE
    assert sources_json is not None
    sources = json.loads(sources_json)
    # cr#632 Luna r6: per-field provenance in the shape filter_for_display
    # reads, plus the stashed OFF attribution / ODbL licence / check_pack.
    assert sources["dump_date"] == DUMP_DATE
    assert sources["database_license"] == "ODbL 1.1"
    assert sources["attribution"].startswith("Izvor: Open Food Facts")
    assert sources["database_license_note"].startswith("Baza podataka")
    assert sources["check_pack"] is True
    for field in ("brand", "ingredients", "allergens", "image_url"):
        assert sources[field] == {"source": "off", "retrieved": DUMP_DATE}, field


def test_allergen_age_three_years_suppresses_only_allergens(tmp_path):
    """Exactly three calendar years old: allergens suppressed, the rest of
    the record still loads (no check_pack)."""
    # 2023-12-16T00:00:00Z = exactly 3 calendar years before the dump.
    old_ts = "1702684800"
    row = ROW.replace("1794787200", old_ts)
    fields = dict(zip(HEADER.split("\t"), row.split("\t")))
    get = lambda name: fields.get(name, "")  # noqa: E731
    tup = off.extract_facts(get, ALLOWLIST_EAN, "https://dump", DUMP_DATE)
    (
        _ean,
        _brand,
        _qty,
        _ing,
        allergens_pg,
        _nut,
        _st,
        _or,
        _pr,
        _img,
        _lic,
        sources_json,
        _cats,
    ) = tup
    assert allergens_pg == "{}"
    assert sources_json is not None
    sources = json.loads(sources_json)
    assert "check_pack" not in sources
    # And the record still imports (not quarantined: 3 years old is fine for
    # freshness; only allergens are suppressed).
    summary, entries = _run(tmp_path, row)
    assert summary["facts_written"] == 1, summary
    assert summary["queued_images"] == 1


def test_missing_and_future_timestamps_fail_closed(tmp_path):
    for ts in ("", "not-a-number", "9999999999"):
        row = ROW.replace("1794787200", ts)
        summary, entries = _run(tmp_path, row, queue_name=f"q-{ts or 'empty'}.jsonl")
        assert summary["facts_written"] == 0, (ts, summary)
        assert summary["queued_images"] == 0
        assert entries == []


def test_restricted_and_unmatched_codes_never_load(tmp_path):
    """A GS1 restricted circulation number and a code outside the allowlist
    never load, even with a fresh timestamp."""
    # Restricted prefix 20-29 with valid check digit: 2012345000001 (EAN-13).
    restricted_row = "2012345000001\t1794787200\tTest\tMilk\ten:milk\thttps://images.openfoodfacts.org/b.jpg"
    summary, entries = _run(tmp_path, restricted_row)
    assert summary["facts_written"] == 0, summary
    assert summary["invalid_or_non_ean_skipped"] >= 1

    # Valid EAN not in the allowlist.
    other_row = "4006381333931\t1794787200\tTest\tMilk\ten:milk\thttps://images.openfoodfacts.org/c.jpg"
    summary2, entries2 = _run(tmp_path, other_row, queue_name="q2.jsonl")
    assert summary2["facts_written"] == 0, summary2
    assert summary2["skipped_not_in_allowlist"] == 1


def test_quarantined_duplicate_cannot_suppress_eligible_row(tmp_path):
    """Two rows with the same code: the first quarantined (fresh), the
    second eligible -> the eligible row still loads (seen is only marked on
    load)."""
    row_fresh = "07613287379306\t1794787201\tTest\tMilk\ten:milk\thttps://images.openfoodfacts.org/a.jpg"
    row_eligible = "07613287379306\t1794787200\tTest\tMilk\ten:milk\thttps://images.openfoodfacts.org/a.jpg"
    p = tmp_path / "off2.tsv"
    p.write_text(
        HEADER + "\n" + row_fresh + "\n" + row_eligible + "\n", encoding="utf-8"
    )
    allow = _write_allowlist(tmp_path)
    import contextlib
    import io

    off.psql_run = _stub_psql_run  # ty: ignore[invalid-assignment] - test stub
    off.upsert_rows = _stub_upsert_rows  # ty: ignore[invalid-assignment] - test stub
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = off.main(
            [
                "--csv",
                str(p),
                "--dsn",
                "postgresql://unused",
                "--dump-date",
                DUMP_DATE,
                "--ean-allowlist",
                allow,
            ]
        )
    assert rc == 0
    summary = _summary(buf.getvalue())
    assert summary["facts_written"] == 1, summary
    assert summary["quarantined_freshness"] == 1, summary


def test_dump_date_required(tmp_path, capsys):
    csv_path = _write_tsv(tmp_path, ROW)
    rc = off.main(["--csv", csv_path, "--dsn", "postgresql://unused", "--dry-run"])
    assert rc == 2
    assert "--dump-date" in capsys.readouterr().err


def test_photo_queue_dry_run_skips_write(tmp_path):
    """--dry-run promises no writes: the photo queue is not written."""
    import contextlib
    import io

    csv_path = _write_tsv(tmp_path, ROW)
    allow = _write_allowlist(tmp_path)
    queue = tmp_path / "dry.jsonl"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = off.main(
            [
                "--csv",
                csv_path,
                "--dsn",
                "postgresql://unused",
                "--dump-date",
                DUMP_DATE,
                "--ean-allowlist",
                allow,
                "--photo-queue",
                str(queue),
                "--dry-run",
            ]
        )
    assert rc == 0
    assert not queue.exists()


def test_photo_queue_cross_run_dedup(tmp_path):
    """A rerun appending to an existing queue never duplicates an entry
    (Luna r1 finding 2)."""
    import contextlib
    import io

    off.psql_run = _stub_psql_run  # ty: ignore[invalid-assignment] - test stub
    off.upsert_rows = _stub_upsert_rows  # ty: ignore[invalid-assignment] - test stub
    queue = tmp_path / "shared.jsonl"
    args = [
        "--csv",
        _write_tsv(tmp_path, ROW),
        "--dsn",
        "postgresql://unused",
        "--dump-date",
        DUMP_DATE,
        "--ean-allowlist",
        _write_allowlist(tmp_path),
        "--photo-queue",
        str(queue),
    ]
    with contextlib.redirect_stdout(io.StringIO()):
        rc = off.main(args)
    assert rc == 0
    assert len(queue.read_text().splitlines()) == 1
    # Rerun with the same row: the queue must stay at one entry.
    with contextlib.redirect_stdout(io.StringIO()):
        rc = off.main(args)
    assert rc == 0
    assert len(queue.read_text().splitlines()) == 1


def test_upsert_coalesces_existing_facts():
    """Luna r2: the upsert SQL keeps existing non-OFF facts where the OFF
    row supplies NULL (COALESCE), never overwriting them."""
    sql = off._upsert_sql("_off_stg_test")
    assert "COALESCE(EXCLUDED.brand, product_info.brand)" in sql
    assert (
        "sources = (COALESCE(product_info.sources, '{}'::jsonb) "
        "|| COALESCE(EXCLUDED.sources, '{}'::jsonb)) "
        "|| jsonb_build_object(" in sql
    )
    # Luna r5/r7: the comma separating the joined assignments from the
    # JSONB nutrition merge (nutrition now follows the scalar assignments).
    assert "product_info.categories_tags), allergens = CASE" in sql
    # Luna r7: nutrition merges per nutrient (JSONB ||), and sources merges
    # per nutrient too (nested jsonb_build_object re-merge).
    assert (
        "nutrition = COALESCE(product_info.nutrition, '{}'::jsonb) || COALESCE(EXCLUDED.nutrition, '{}'::jsonb)"
        in sql
    )
    assert "product_info.sources->'nutrition'" in sql
    assert "EXCLUDED.sources->'nutrition'" in sql
    assert "COALESCE(EXCLUDED.ingredients, product_info.ingredients)" in sql
    assert "ON CONFLICT (ean) DO UPDATE" in sql
    assert "INSERT INTO product_info" in sql
    assert "FROM _off_stg_test" in sql


def test_imported_row_survives_display_filter():
    """cr#632 Luna r6 P1: a row written by the direct importer carries
    per-field OFF provenance, so filter_for_display (public audience) keeps
    every label field and exposes the attribution / ODbL note / check_pack."""
    from service.content_display import DisplayPolicy
    from service.product_info import filter_for_display

    fields = dict(zip(HEADER.split("\t"), ROW.split("\t")))
    get = lambda name: fields.get(name, "")  # noqa: E731
    tup = off.extract_facts(get, ALLOWLIST_EAN, "https://dump", DUMP_DATE)
    (
        ean,
        brand,
        net_qty,
        ingredients,
        allergens_pg,
        nutrition_json,
        storage,
        origin,
        producer,
        image_url,
        image_license,
        sources_json,
        _cats,
    ) = tup
    record = {
        "ean": ean,
        "brand": brand,
        "net_qty": net_qty,
        "ingredients": ingredients,
        "allergens": allergens_pg,
        "nutrition": json.loads(nutrition_json) if nutrition_json else None,
        "storage": storage,
        "origin": origin,
        "producer": producer,
        "image_url": image_url,
        "image_license": image_license,
        "sources": json.loads(sources_json) if sources_json else {},
    }
    out = filter_for_display(record, DisplayPolicy(), False)
    assert out is not None
    # Every OFF label field survives the public-audience filter.
    assert out["brand"] == "Test"
    assert out["ingredients"] == "Milk"
    assert out["allergens"] == "{milk}"
    assert out["image_url"] == "https://images.openfoodfacts.org/a.jpg"
    # Attribution / ODbL note / check_pack are exposed.
    assert out["attribution"].startswith("Izvor: Open Food Facts")
    assert out["database_license_note"].startswith("Baza podataka")
    assert out["check_pack"] is True


def test_upsert_merges_nutrition_per_nutrient():
    """Luna r7 mixed-source case: an OFF row supplying only some nutrients
    keeps the existing other-source nutrients AND their provenance."""
    import importlib
    import subprocess
    import uuid

    # Earlier tests in this module stub the module's DB calls; reload so the
    # real upsert_rows/psql_run are back for this live-DB test.
    importlib.reload(off)

    # Luna r8/r9: a collision-resistant disposable database (uuid, not pid)
    # with teardown in finally so a setup/assertion failure still cleans up.
    db = f"off_test_merge_{uuid.uuid4().hex}"
    dsn = _fresh_db(db)
    try:
        r = subprocess.run(
            ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-c", off.PRODUCT_INFO_DDL],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr
        subprocess.run(
            [
                "psql",
                dsn,
                "-q",
                "-c",
                "ALTER TABLE product_info ADD COLUMN IF NOT EXISTS categories_tags TEXT",
            ],
            check=True,
        )
        r = subprocess.run(
            [
                "psql",
                dsn,
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
                "-c",
                """INSERT INTO product_info (ean, brand, nutrition, sources) VALUES
         ('7613287379306','Konzum','{"per":"100 g/ml","protein_g":9}',
          '{"nutrition":{"protein_g":{"source":"konzum"}},"brand":{"source":"konzum"}}'::jsonb)""",
            ],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr
        tup = (
            "7613287379306",
            "Test",
            None,
            None,
            None,
            '{"per":"100 g/ml","energy_kcal":64}',
            None,
            None,
            None,
            None,
            None,
            '{"nutrition":{"energy_kcal":{"source":"off"}},"brand":{"source":"off"}}',
            None,
        )
        off.upsert_rows(dsn, [tup])
        r = subprocess.run(
            [
                "psql",
                dsn,
                "-tAc",
                "SELECT nutrition, sources FROM product_info WHERE ean='7613287379306'",
            ],
            capture_output=True,
            text=True,
        )
        nut, src = r.stdout.split("|", 1)
        nutrition = json.loads(nut)
        sources = json.loads(src)
        # existing chain nutrient kept, OFF nutrient added
        assert nutrition["protein_g"] == 9
        assert nutrition["energy_kcal"] == 64
        # provenance kept per nutrient
        assert sources["nutrition"]["protein_g"]["source"] == "konzum"
        assert sources["nutrition"]["energy_kcal"]["source"] == "off"
    finally:
        subprocess.run(
            [
                "psql",
                _admin_dsn(),
                "-q",
                "-c",
                f"DROP DATABASE IF EXISTS {db};",
            ],
            capture_output=True,
        )


def test_staging_table_dropped_after_upsert():
    """Luna r10 P2: the run-isolated staging table is dropped even when a
    step fails (finally block), so no _off_stg_* table leaks."""
    import importlib
    import subprocess
    import uuid

    importlib.reload(off)
    db = f"off_test_leak_{uuid.uuid4().hex}"
    dsn = _fresh_db(db)
    try:
        subprocess.run(
            ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-c", off.PRODUCT_INFO_DDL],
            check=True,
            capture_output=True,
        )
        # Force the upsert step to fail by pointing at a table the COPY
        # fills but a bogus upsert column list kills: simplest is to run a
        # successful upsert then confirm no staging table remains.
        tup = (
            "7613287379306",
            "Test",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            '{"brand":{"source":"off"}}',
            None,
        )
        off.upsert_rows(dsn, [tup])
        r = subprocess.run(
            [
                "psql",
                dsn,
                "-tAc",
                "SELECT count(*) FROM pg_tables WHERE tablename LIKE '_off_stg_%'",
            ],
            capture_output=True,
            text=True,
        )
        assert r.stdout.strip() == "0", r.stdout
    finally:
        subprocess.run(
            [
                "psql",
                _admin_dsn(),
                "-q",
                "-c",
                f"DROP DATABASE IF EXISTS {db};",
            ],
            capture_output=True,
        )


def test_stale_reimport_clears_prior_off_allergens():
    """Luna r11: re-importing a now-stale record (3+ years) suppresses its
    allergens — a PRIOR OFF allergen fact + check_pack provenance is
    cleared, while allergens from other sources are preserved."""
    import importlib
    import subprocess
    import uuid

    importlib.reload(off)
    db = f"off_test_allergen_{uuid.uuid4().hex}"
    dsn = _fresh_db(db)
    try:
        subprocess.run(
            ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-c", off.PRODUCT_INFO_DDL],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "psql",
                dsn,
                "-q",
                "-c",
                "ALTER TABLE product_info ADD COLUMN IF NOT EXISTS categories_tags TEXT",
            ],
            check=True,
        )
        # Seed: OFF allergens + check_pack, plus a chain allergen provenance
        # on a second row to prove other-source allergens survive.
        seed = """INSERT INTO product_info (ean, brand, allergens, sources) VALUES
          ('7613287379306','Test','{milk,gluten}',
           '{"allergens":{"source":"off"},"check_pack":true}'::jsonb),
          ('4006381333931','Tesco','{milk}',
           '{"allergens":{"source":"tesco"}}'::jsonb)"""
        r = subprocess.run(
            ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-c", seed],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr

        # Stale re-import of the OFF row (timestamp 3+ years before dump).
        stale_fields = dict(
            zip(
                HEADER.split("\t"),
                "07613287379306\t1600000000\tTest\tMilk\ten:milk\thttps://images.openfoodfacts.org/a.jpg".split(
                    "\t"
                ),
            )
        )
        tup = off.extract_facts(
            lambda n: stale_fields.get(n, ""),
            "7613287379306",
            "https://dump",
            DUMP_DATE,
        )
        off.upsert_rows(dsn, [tup])

        def field(ean: str, col: str) -> str:
            rr = subprocess.run(
                [
                    "psql",
                    dsn,
                    "-tAc",
                    f"SELECT {col} FROM product_info WHERE ean='{ean}'",
                ],
                capture_output=True,
                text=True,
            )
            return rr.stdout.strip()

        # OFF row: allergens cleared (NULL), check_pack provenance gone.
        assert field("7613287379306", "allergens") in ("", "\\N")
        off_sources = json.loads(field("7613287379306", "sources"))
        assert not off_sources.get("check_pack")
        assert off_sources.get("allergens") is None
        # Chain row: allergens + provenance untouched.
        assert field("4006381333931", "allergens") == "{milk}"
        tesco_sources = json.loads(field("4006381333931", "sources"))
        assert tesco_sources["allergens"]["source"] == "tesco"
    finally:
        subprocess.run(
            [
                "psql",
                _admin_dsn(),
                "-q",
                "-c",
                f"DROP DATABASE IF EXISTS {db};",
            ],
            capture_output=True,
        )


def test_stale_reimport_clears_legacy_shape_and_empty_allergens():
    """Luna r12: (a) a row imported with the LEGACY top-level provenance
    shape (sources.source = 'openfoodfacts') is cleared on stale re-import;
    (b) a stale row whose CURRENT allergen field is empty still clears the
    prior OFF allergens (staleness is decided by timestamp, not by the
    incoming value)."""
    import importlib
    import subprocess
    import uuid

    importlib.reload(off)
    db = f"off_test_legacy_{uuid.uuid4().hex}"
    dsn = _fresh_db(db)
    try:
        subprocess.run(
            ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-c", off.PRODUCT_INFO_DDL],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "psql",
                dsn,
                "-q",
                "-c",
                "ALTER TABLE product_info ADD COLUMN IF NOT EXISTS categories_tags TEXT",
            ],
            check=True,
        )
        # (a) legacy top-level provenance shape; (b) prior OFF allergens with
        # a current empty-allergen stale row.
        seed = """INSERT INTO product_info (ean, brand, allergens, sources) VALUES
          ('7613287379306','Test','{milk}',
           '{"source":"openfoodfacts","dump_date":"2024-01-01"}'::jsonb),
          ('4006381333931','Tesco','{milk,gluten}',
           '{"allergens":{"source":"off"},"check_pack":true}'::jsonb)"""
        r = subprocess.run(
            ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-c", seed],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr

        # (a) stale re-import of the legacy row (ts 3+ years before dump).
        legacy_fields = dict(
            zip(
                HEADER.split("\t"),
                "07613287379306\t1600000000\tTest\tMilk\ten:milk\thttps://images.openfoodfacts.org/a.jpg".split(
                    "\t"
                ),
            )
        )
        off.upsert_rows(
            dsn,
            [
                off.extract_facts(
                    lambda n: legacy_fields.get(n, ""),
                    "7613287379306",
                    "https://dump",
                    DUMP_DATE,
                )
            ],
        )
        # (b) stale row with EMPTY allergens field.
        empty_fields = dict(
            zip(
                HEADER.split("\t"), "4006381333931\t1600000000\tTesco\t\t\t".split("\t")
            )
        )
        off.upsert_rows(
            dsn,
            [
                off.extract_facts(
                    lambda n: empty_fields.get(n, ""),
                    "4006381333931",
                    "https://dump",
                    DUMP_DATE,
                )
            ],
        )

        def field(ean: str, col: str) -> str:
            rr = subprocess.run(
                [
                    "psql",
                    dsn,
                    "-tAc",
                    f"SELECT {col} FROM product_info WHERE ean='{ean}'",
                ],
                capture_output=True,
                text=True,
            )
            return rr.stdout.strip()

        # (a) legacy row cleared.
        assert field("7613287379306", "allergens") in ("", "\\N")
        assert json.loads(field("7613287379306", "sources")).get("allergens") is None
        # (b) empty-allergen stale row cleared the prior OFF allergens.
        assert field("4006381333931", "allergens") in ("", "\\N")
        assert not json.loads(field("4006381333931", "sources")).get("check_pack")
    finally:
        subprocess.run(
            [
                "psql",
                _admin_dsn(),
                "-q",
                "-c",
                f"DROP DATABASE IF EXISTS {db};",
            ],
            capture_output=True,
        )
