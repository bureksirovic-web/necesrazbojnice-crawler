"""Unit tests for scripts/enrich/ceiling.py (issue #628, step 0 of epic #627).

Offline fixtures only: a gzipped TSV OFF dump, a fixture Konzum page cache
and a fixture Tommy barcode register. The catalogue is injected as a fake
(no scratch DB needed): two products, three listings, snapshot 2026-12-15.
The DB-guard tests use fake asyncpg connections so they run everywhere.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from scripts.enrich import ceiling

EAN1 = "4006381333931"
EAN2 = "5901234123457"
SNAPSHOT = date(2026, 12, 15)

# Guide fixture: product 1 edited 2026-11-01 (older than the 30-day
# quarantine), product 2 edited 2026-12-15 (inside it -> excluded).
TS1 = 1793491200
TS2 = 1797292800

OFF_HEADERS = "code\tlast_modified_t\tbrands\tquantity\tingredients_text\timage_url"


def _off_dump(path: Path) -> None:
    rows = [
        OFF_HEADERS,
        f"{EAN1}\t{TS1}\tAcme\t500 g\tWater\thttps://example.org/a.jpg",
        f"{EAN2}\t{TS2}\tAcme\t500 g\tWater\thttps://example.org/a.jpg",
    ]
    path.write_bytes(gzip.compress(("\n".join(rows) + "\n").encode("utf-8")))


def _konzum_page(ean: str, image: str) -> str:
    return (
        '<html><head><script type="application/ld+json">'
        + json.dumps(
            {
                "@type": "Product",
                "gtin13": ean,
                "brand": "Acme",
                "image": image,
            }
        )
        + "</script></head><body>page</body></html>"
    )


def _fixture_inputs(tmp_path: Path) -> dict:
    off_dump = tmp_path / "off-products.csv.gz"
    _off_dump(off_dump)
    cache = tmp_path / "pdp-cache"
    cache.mkdir()
    (cache / "page1.html").write_text(
        _konzum_page(EAN1, "https://cdn.example.org/1.jpg")
    )
    (cache / "page2.html").write_text(
        _konzum_page(EAN2, "https://cdn.example.org/2.jpg")
    )
    # Non-HTML cache entries must not count as pages (rig: 924 HTML of 1,859).
    (cache / "page1.meta.json").write_text("{}")
    register = tmp_path / "trusted_barcodes.json"
    register.write_text(
        json.dumps({"built_at": "2026-12-12T06:22:25Z", "barcodes": [EAN1]})
    )
    return {"off_dump": off_dump, "cache": cache, "register": register}


def _catalogue() -> ceiling.Catalogue:
    return ceiling.Catalogue(
        products={
            1: ceiling.ProductRow(id=1, listings=2),  # Konzum + Tommy listing
            2: ceiling.ProductRow(id=2, listings=1),  # Konzum listing
        },
        ean_to_ids={EAN1: [1], EAN2: [2]},
        sku_map={},
    )


def _duplicate_ean_catalogue() -> ceiling.Catalogue:
    """Two distinct products sharing one EAN: counts must not overwrite."""
    return ceiling.Catalogue(
        products={
            1: ceiling.ProductRow(id=1, listings=2),
            2: ceiling.ProductRow(id=2, listings=1),
        },
        ean_to_ids={EAN1: [1, 2]},
        sku_map={},
    )


CLEARANCE = {
    "off": {
        name: "test fixture: open licence"
        for name in ("photo", "brand", "label_facts", "pack")
    },
    "konzum": {
        name: "test fixture: cached pages, family-only staging use"
        for name in ("photo", "brand", "label_facts", "pack")
    },
    "tommy": {},
}


def _run_pipeline(tmp_path: Path, monkeypatch) -> dict:
    inputs = _fixture_inputs(tmp_path)
    catalogue = _catalogue()
    off_fields, off_stats = ceiling.scan_off(inputs["off_dump"], catalogue, SNAPSHOT)
    konzum_fields, konzum_page_counts, pages = ceiling.scan_konzum(
        inputs["cache"], catalogue
    )
    tommy_matched = ceiling.scan_tommy(inputs["register"], catalogue)
    return ceiling.aggregate(
        catalogue,
        CLEARANCE,
        off_fields,
        off_stats,
        konzum_fields,
        konzum_page_counts,
        pages,
        tommy_matched,
        sitemap_sizes={"konzum": 10, "tommy": 4772},
        snapshot_date=SNAPSHOT,
    )


def test_measured_union_and_listing_weights(tmp_path, monkeypatch):
    report = _run_pipeline(tmp_path, monkeypatch)

    # Denominator: 2 products, 3 listings (snapshot minus 7 days rule).
    assert report["snapshot_date"] == "2026-12-15"
    assert report["denominator"] == {"products": 2, "listings": 3}

    # OFF: only product 1 survives the 30-day freshness quarantine,
    # and product 1 carries 2 listings -> every OFF field is 1/2.
    for field in ("photo", "brand", "label_facts", "pack"):
        assert report["sources"]["off"]["fields"][field] == {
            "products": 1,
            "listings": 2,
        }, field
    assert report["sources"]["off"]["excluded_recent_edits"] == 1

    # Konzum: both cached pages match, both carry photo + brand.
    assert report["sources"]["konzum"]["cached_html_pages"] == 2
    assert report["sources"]["konzum"]["fields"]["photo"] == {
        "products": 2,
        "listings": 3,
    }
    assert report["sources"]["konzum"]["fields"]["brand"] == {
        "products": 2,
        "listings": 3,
    }
    assert report["sources"]["konzum"]["fields"]["label_facts"]["products"] == 0

    # Tommy: register matches product 1 but proves no field availability.
    assert report["sources"]["tommy"]["matched_products"] == 1
    assert report["sources"]["tommy"]["fields"] == {}

    # Union, deduplicated across sources: photo/brand 2/3, facts/pack 1/2.
    assert report["union"]["photo"] == {"products": 2, "listings": 3}
    assert report["union"]["brand"] == {"products": 2, "listings": 3}
    assert report["union"]["label_facts"] == {"products": 1, "listings": 2}
    assert report["union"]["pack"] == {"products": 1, "listings": 2}

    # Extrapolated: cache hit rate (2/2 pages with photo) x sitemap 10 = 10.
    assert report["sources"]["konzum"]["extrapolated"]["photo"] == 10


def test_konzum_extrapolation_counts_pages_not_distinct_eans(tmp_path, monkeypatch):
    """Luna #647 finding 3: the extrapolation hit rate is a PAGE rate.

    Two cached pages for the SAME EAN both carry a photo. The distinct-EAN
    rate would be 1/2 (extrapolated 5); the page rate is 2/2 (extrapolated
    10). Several pages can share one EAN, so counting distinct EANs would
    undercount the hit rate and extrapolate too low.
    """
    off_dump = tmp_path / "off.csv.gz"
    _off_dump(off_dump)
    cache = tmp_path / "pdp-cache"
    cache.mkdir()
    (cache / "page1.html").write_text(
        _konzum_page(EAN1, "https://cdn.example.org/1.jpg")
    )
    (cache / "page2.html").write_text(
        _konzum_page(EAN1, "https://cdn.example.org/1.jpg")
    )
    register = tmp_path / "trusted_barcodes.json"
    register.write_text(
        json.dumps({"built_at": "2026-12-12T06:22:25Z", "barcodes": []})
    )
    catalogue = _catalogue()
    off_fields, off_stats = ceiling.scan_off(off_dump, catalogue, SNAPSHOT)
    konzum_fields, page_counts, pages = ceiling.scan_konzum(cache, catalogue)
    assert pages == 2
    # Both pages bear a photo even though they share one EAN.
    assert page_counts["photo"] == 2
    report = ceiling.aggregate(
        catalogue,
        CLEARANCE,
        off_fields,
        off_stats,
        konzum_fields,
        page_counts,
        pages,
        ceiling.scan_tommy(register, catalogue),
        sitemap_sizes={"konzum": 10, "tommy": 4772},
        snapshot_date=SNAPSHOT,
    )
    # Page rate 2/2 x sitemap 10 = 10 (a distinct-EAN rate of 1/2 would give 5).
    assert report["sources"]["konzum"]["extrapolated"]["photo"] == 10


def test_konzum_extrapolation_half_page_rounds_up(tmp_path, monkeypatch):
    """Luna #647 r2 finding 2: an exact-half extrapolation rounds UP.

    One of two cached pages bears a photo: the page rate is 1/2, and with a
    sitemap of 9 the extrapolation is exactly 4.5 pages. Python's round() is
    ties-to-even and would give 4 (understating); the documented rule
    floor(rate * sitemap + 0.5) gives 5.
    """
    off_dump = tmp_path / "off.csv.gz"
    _off_dump(off_dump)
    cache = tmp_path / "pdp-cache"
    cache.mkdir()
    (cache / "page1.html").write_text(
        _konzum_page(EAN1, "https://cdn.example.org/1.jpg")
    )
    # page2 carries NO image field at all (the _konzum_page helper always
    # embeds one, so build the photo-less page inline — same shape, no image).
    (cache / "page2.html").write_text(
        '<html><head><script type="application/ld+json">'
        + json.dumps({"@type": "Product", "gtin13": EAN1, "brand": "Acme"})
        + "</script></head><body>page</body></html>"
    )
    register = tmp_path / "trusted_barcodes.json"
    register.write_text(
        json.dumps({"built_at": "2026-12-12T06:22:25Z", "barcodes": []})
    )
    catalogue = _catalogue()
    off_fields, off_stats = ceiling.scan_off(off_dump, catalogue, SNAPSHOT)
    konzum_fields, page_counts, pages = ceiling.scan_konzum(cache, catalogue)
    assert pages == 2
    assert page_counts["photo"] == 1
    report = ceiling.aggregate(
        catalogue,
        CLEARANCE,
        off_fields,
        off_stats,
        konzum_fields,
        page_counts,
        pages,
        ceiling.scan_tommy(register, catalogue),
        sitemap_sizes={"konzum": 9, "tommy": 4772},
        snapshot_date=SNAPSHOT,
    )
    # Page rate 1/2 x sitemap 9 = 4.5 -> floor(4.5 + 0.5) = 5 (round() would give 4).
    assert report["sources"]["konzum"]["extrapolated"]["photo"] == 5


def test_duplicate_ean_keeps_all_products_and_listings(tmp_path, monkeypatch):
    """Luna finding 1: products keyed by product id, EANs map to all ids.

    Two products share EAN1 (2 + 1 listings). Before the fix, EAN-keyed
    products overwrote each other and only the last product survived:
    denominator would report 1 product / 1 listing and every OFF field
    1 product instead of 2.
    """
    inputs = _fixture_inputs(tmp_path)
    catalogue = _duplicate_ean_catalogue()
    off_fields, off_stats = ceiling.scan_off(inputs["off_dump"], catalogue, SNAPSHOT)
    konzum_fields, konzum_page_counts, konzum_pages = ceiling.scan_konzum(
        inputs["cache"], catalogue
    )
    report = ceiling.aggregate(
        catalogue,
        CLEARANCE,
        off_fields,
        off_stats,
        konzum_fields,
        konzum_page_counts,
        konzum_pages,
        ceiling.scan_tommy(inputs["register"], catalogue),
        sitemap_sizes={"konzum": 10, "tommy": 4772},
        snapshot_date=SNAPSHOT,
    )

    # Denominator: both products counted (3 listings), EAN1 kept both ids.
    assert report["denominator"] == {"products": 2, "listings": 3}
    # OFF: product 1 (EAN1) survives the quarantine -> both EAN1 products.
    assert report["sources"]["off"]["fields"]["photo"] == {
        "products": 2,
        "listings": 3,
    }
    # Union photo: OFF(EAN1 -> ids 1,2) + Konzum(EAN1 -> ids 1,2, EAN2 -> id 2)
    # deduplicated by product id = 2 products, 3 listings.
    assert report["union"]["photo"] == {"products": 2, "listings": 3}


def test_write_reports_states_denominator_and_snapshot(tmp_path, monkeypatch):
    report = _run_pipeline(tmp_path, monkeypatch)
    out = tmp_path / "out"
    md_path, json_path = ceiling.write_reports(out, report)
    assert md_path.name == "CEILING.md"
    assert json_path.name == "CEILING.json"
    text = md_path.read_text(encoding="utf-8")
    assert "2026-12-15" in text
    assert "snapshot − 7 days through snapshot, inclusive" in text
    # Luna PR #647: assert the fixture denominator explicitly (was a
    # tautology that always passed).
    assert "2 products" in text and "3 listings" in text
    assert "403" not in text
    assert json.loads(json_path.read_text(encoding="utf-8")) == report


def test_reviewed_snapshot_matches_pr_correction():
    evidence = ceiling.DEFAULT_OUT_DIR
    report = json.loads((evidence / "CEILING.json").read_text())
    markdown = (evidence / "CEILING.md").read_text()
    den = report["denominator"]
    assert f"Snapshot: {report['snapshot_date']}" in markdown
    assert (
        f"Denominator: {den['products']} products, {den['listings']} listings"
        in markdown
    )
    assert "`bc29b634`" in markdown
    changelog = (evidence.parents[1] / "CHANGELOG.md").read_text()
    assert any(
        "PR #647" in line
        and "`bc29b634`" in line
        and report["snapshot_date"] in line
        and f"{den['products']:,} products and {den['listings']:,} listings" in line
        for line in changelog.splitlines()
    )


@pytest.fixture
def listed_catalogue():
    # Execute both catalogue queries offline. Dates are day offsets from SNAPSHOT.
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE chains (id, code);
            CREATE TABLE products (id, ean);
            CREATE TABLE chain_products (id, chain_id, product_id, code);
            CREATE TABLE chain_prices (chain_product_id, price_date);
            INSERT INTO chains VALUES (1, 'konzum'), (2, 'outside');
            INSERT INTO products VALUES (1, '4006381333931'), (2, '5901234123457'),
                                        (3, NULL), (4, NULL);
            INSERT INTO chain_products VALUES
                (11,1,1,'a'), (12,1,1,'b'), (13,1,1,'c'), (14,1,1,'d'),
                (15,2,1,'e'), (21,1,2,'f'), (31,1,3,'g'), (41,1,4,'h');
            INSERT INTO chain_prices VALUES
                (11,-7), (12,-1), (12,0), (13,1), (14,-8), (15,0),
                (21,1), (31,0), (41,0);
        """)

        class Conn:
            async def fetch(self, sql, *args):
                if not args:
                    return db.execute(sql).fetchall()
                assert args == (["konzum"], SNAPSHOT, 7)
                sql = sql.replace("ANY($1::text[])", "?1")
                sql = sql.replace("$2::date", "?2").replace("$3::int", "?3")
                return db.execute(sql, ("konzum", 0, 7)).fetchall()

        return asyncio.run(ceiling.load_catalogue(Conn(), ["konzum"], SNAPSHOT))


def test_snapshot_bounds_apply_to_products_and_listing_weights(listed_catalogue):
    assert 2 not in listed_catalogue.products  # future-only product
    assert listed_catalogue.products[1].listings == 2  # IDs 11 and 12


def test_missing_eans_count_only_in_denominator(listed_catalogue):
    assert listed_catalogue.products.keys() >= {3, 4}
    assert listed_catalogue.ean_to_ids == {EAN1: [1]}
    report = ceiling.aggregate(
        listed_catalogue,
        CLEARANCE,
        {"photo": {EAN1}},
        {},
        {},
        {},
        0,
        set(),
        {},
        SNAPSHOT,
    )
    assert report["denominator"] == {"products": 3, "listings": 4}
    assert report["union"]["photo"] == {"products": 1, "listings": 2}


# ---------------------------------------------------------------------------
# DB guard: a writable role is refused before any catalogue read.
# ---------------------------------------------------------------------------


class FakeConn:
    def __init__(self, role_flags, table_privs):
        self._role_flags = role_flags
        self._table_privs = table_privs
        self.queries: list[str] = []

    async def fetch(self, sql, *args):
        self.queries.append(sql)
        if "rolsuper" in sql:
            return [self._role_flags]
        if "has_table_privilege" in sql:
            return [{"allowed": v} for v in self._table_privs]
        raise AssertionError(f"unexpected SQL: {sql}")

    async def close(self):
        pass


def test_writable_role_refused():
    conn = FakeConn(
        {"rolsuper": False, "rolcreatedb": False, "rolcreaterole": False},
        [True] * 12,  # INSERT/UPDATE/DELETE/TRUNCATE on the catalogue tables
    )
    with pytest.raises(ceiling.WritableRoleError):
        asyncio.run(ceiling.assert_read_only(conn))

    conn2 = FakeConn(
        {"rolsuper": True, "rolcreatedb": False, "rolcreaterole": False},
        [False] * 12,
    )
    with pytest.raises(ceiling.WritableRoleError):
        asyncio.run(ceiling.assert_read_only(conn2))


def test_read_only_role_passes():
    conn = FakeConn(
        {"rolsuper": False, "rolcreatedb": False, "rolcreaterole": False},
        [False] * 12,
    )
    asyncio.run(ceiling.assert_read_only(conn))


def test_main_refuses_writable_role_before_catalogue_read(monkeypatch):
    conn = FakeConn(
        {"rolsuper": False, "rolcreatedb": False, "rolcreaterole": False},
        [True] * 12,
    )

    async def fake_connect(dsn, **kwargs):
        assert kwargs.get("server_settings", {}).get("statement_timeout") == "30000"
        return conn

    def boom(*args, **kwargs):
        raise AssertionError("load_catalogue ran before the role guard")

    monkeypatch.setattr(ceiling.asyncpg, "connect", fake_connect)
    monkeypatch.setattr(ceiling, "load_catalogue", boom)
    with pytest.raises(ceiling.WritableRoleError):
        asyncio.run(
            ceiling.amain(["--dry-run", "--dsn", "postgresql://cjena_ro@/cjena"])
        )


def test_real_ro_dsn_passes_guard_and_timeout():
    """Rig-only: the sanctioned cjena_ro audit DSN must pass the guard."""
    env_file = Path.home() / ".config" / "cjena" / "data-audit.env"
    dsn = None
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if "=" in line and "DSN" in line.split("=", 1)[0]:
                dsn = line.split("=", 1)[1].strip()
                break
    if not dsn:
        pytest.skip("no cjena DSN in ~/.config/cjena/data-audit.env")

    async def run():
        conn = await ceiling.asyncpg.connect(
            dsn, server_settings={"statement_timeout": "30000"}
        )
        try:
            await ceiling.assert_read_only(conn)
            row = await conn.fetchval("SHOW statement_timeout")
            assert row == "30s"
        finally:
            await conn.close()

    asyncio.run(run())


def test_off_match_requires_ean_bearing_product_and_resolves_leading_zero(tmp_path):
    """Luna #647 finding 1: OFF matches resolve through the normalized index, so
    (a) a catalogue ean stored WITH a leading zero is still matched by the
    normalized OFF code, and (b) an EAN-less product sharing the matched EAN is
    counted in the denominator only, never in measured coverage."""
    lead = "04006381333931"  # raw DB ean, leading zero
    norm = "4006381333931"  # normalize_barcode strips the leading zero
    catalogue = ceiling.Catalogue(
        products={
            1: ceiling.ProductRow(id=1, listings=2),
            2: ceiling.ProductRow(id=2, listings=1),  # EAN-less product
        },
        ean_to_ids={lead: [1]},
        sku_map={},
    )
    off = tmp_path / "off.csv.gz"
    off.write_bytes(
        gzip.compress(
            (
                OFF_HEADERS
                + "\n"
                + f"{norm}\t{TS1}\tAcme\t500 g\tWater\thttps://example.org/a.jpg\n"
            ).encode("utf-8")
        )
    )
    off_fields, off_stats = ceiling.scan_off(off, catalogue, SNAPSHOT)
    report = ceiling.aggregate(
        catalogue, CLEARANCE, off_fields, off_stats, {}, {}, 0, set(), {}, SNAPSHOT
    )
    # The leading-zero catalogue ean IS matched by the normalized OFF code.
    assert report["union"]["photo"] == {"products": 1, "listings": 2}
    # Denominator counts both products (EAN-less included); coverage only the
    # EAN-bearing one.
    assert report["denominator"] == {"products": 2, "listings": 3}


def test_missing_timestamp_counted_before_barcode_match(tmp_path):
    """Luna #647 finding 2: excluded_missing_ts counts every OFF record with a
    missing/unparsable timestamp, including rows whose barcode is not in the
    catalogue (previously dropped by the unmatched-barcode skip, understating
    the metric and able to report zero incorrectly)."""
    catalogue = _catalogue()  # EAN1 -> 1, EAN2 -> 2
    off = tmp_path / "off.csv.gz"
    off.write_bytes(
        gzip.compress(
            (
                OFF_HEADERS
                + "\n"
                + "9999999999999\t\tAcme\t500 g\tWater\thttps://example.org/a.jpg\n"
                + f"{EAN1}\t{TS1}\tAcme\t500 g\tWater\thttps://example.org/a.jpg\n"
            ).encode("utf-8")
        )
    )
    off_fields, off_stats = ceiling.scan_off(off, catalogue, SNAPSHOT)
    assert off_stats["rows_seen"] == 2
    assert off_stats["excluded_missing_ts"] == 1
