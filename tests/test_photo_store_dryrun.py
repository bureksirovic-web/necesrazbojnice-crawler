"""Tests for the OFF product-page parsing in scripts/photo_store_dryrun.py.

Luna FIX round 5 (PR #395) finding 2: the old code matched the ``x:image``
meta with two hand-rolled REGEXES that only recognised DOUBLE-quoted,
lower-case attributes. A valid single-quoted or differently-cased HTML
attribute silently appeared to have "no image", so the dry run skipped
products OFF actually had. The fix parses the page with an HTML parser and
matches attributes case-insensitively; these tests pin that behaviour.

No test touches the live network (httpx.MockTransport).
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from crawler.store.locator import LocatorHttp
from tests.test_photo_store import _mock_transport, _png_bytes, _store

EAN = "9008700124195"
OFF_PAGE_URL = f"https://world.openfoodfacts.org/product/{EAN}"


def _page_transport(body: str):
    """MockTransport serving ``body`` for the OFF product page and an
    allow-all robots.txt for the host."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if str(request.url) == OFF_PAGE_URL:
            return httpx.Response(200, text=body)
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(handler)


def _http(body: str) -> LocatorHttp:
    return LocatorHttp(log_path=None, transport=_page_transport(body), min_interval=0)


# ---------------------------------------------------------------------------
# Finding 2 — the REAL bug: single-quoted / differently-cased attributes.
# These fail against the old double-quoted-only regexes.
# ---------------------------------------------------------------------------


def test_single_quoted_x_image_is_found():
    """``name='x:image'`` (single quotes) must be found — the old regex only
    matched double quotes and silently returned no image."""
    from scripts import photo_store_dryrun as dryrun

    body = (
        "<html><head>"
        "<meta name='x:image' content='https://images.openfoodfacts.org/a.jpg'>"
        "</head></html>"
    )
    url = dryrun.resolve_off_image_url(EAN, _http(body))
    assert url == "https://images.openfoodfacts.org/a.jpg"


def test_uppercase_meta_tag_and_attrs_are_found():
    """``<META NAME="X:IMAGE" CONTENT=...>`` (upper-case tag + attribute
    names) must be found — HTML attribute names are case-insensitive."""
    from scripts import photo_store_dryrun as dryrun

    body = (
        "<html><head>"
        '<META NAME="X:IMAGE" CONTENT="https://images.openfoodfacts.org/b.jpg">'
        "</head></html>"
    )
    url = dryrun.resolve_off_image_url(EAN, _http(body))
    assert url == "https://images.openfoodfacts.org/b.jpg"


def test_content_before_name_is_found():
    """Attribute ORDER must not matter (content attr listed before name)."""
    from scripts import photo_store_dryrun as dryrun

    body = (
        "<html><head>"
        '<meta content="https://images.openfoodfacts.org/c.jpg" name="x:image">'
        "</head></html>"
    )
    url = dryrun.resolve_off_image_url(EAN, _http(body))
    assert url == "https://images.openfoodfacts.org/c.jpg"


def test_no_image_meta_returns_none():
    """A page with no x:image meta yields None (regression guard)."""
    from scripts import photo_store_dryrun as dryrun

    body = "<html><head><title>no image here</title></head></html>"
    assert dryrun.resolve_off_image_url(EAN, _http(body)) is None


# ---------------------------------------------------------------------------
# Finding 1 (dry-run side) — the licence version must come from the page's
# actual <meta itemprop="license">, not a hardcoded string.
# ---------------------------------------------------------------------------


def test_parse_off_meta_extracts_image_and_licence():
    """The HTML parser returns BOTH the image URL and the licence URL from
    the page's actual metadata."""
    from scripts.photo_store_dryrun import parse_off_meta

    body = (
        "<html><head>"
        '<meta name="x:image" content="https://images.openfoodfacts.org/a.jpg">'
        '<meta itemprop="license" content="https://creativecommons.org/licenses/by-sa/4.0/">'
        "</head></html>"
    )
    image_url, licence_url = parse_off_meta(body)
    assert image_url == "https://images.openfoodfacts.org/a.jpg"
    assert licence_url == "https://creativecommons.org/licenses/by-sa/4.0/"


def test_parse_off_meta_case_insensitive_licence():
    """The licence meta is matched case-insensitively too."""
    from scripts.photo_store_dryrun import parse_off_meta

    body = (
        "<html><head>"
        '<meta ITEMPROP="LICENSE" CONTENT="https://creativecommons.org/licenses/by-sa/3.0/">'
        "</head></html>"
    )
    _image, licence_url = parse_off_meta(body)
    assert licence_url == "https://creativecommons.org/licenses/by-sa/3.0/"


def test_parse_off_meta_missing_licence_is_none():
    from scripts.photo_store_dryrun import parse_off_meta

    body = '<html><head><meta name="x:image" content="https://x/a.jpg"></head></html>'
    image_url, licence_url = parse_off_meta(body)
    assert image_url == "https://x/a.jpg"
    assert licence_url is None


def test_resolve_off_metadata_returns_image_and_licence():
    """End-to-end: resolve_off_metadata returns the (image, licence) pair
    from a real-shaped OFF page."""
    from scripts import photo_store_dryrun as dryrun

    body = (
        "<html><head>"
        '<meta name="x:image" content="https://images.openfoodfacts.org/a.jpg">'
        '<meta itemprop="license" content="https://creativecommons.org/licenses/by-sa/4.0/">'
        "</head></html>"
    )
    result = dryrun.resolve_off_metadata(EAN, _http(body))
    assert result is not None
    image_url, licence_url = result
    assert image_url == "https://images.openfoodfacts.org/a.jpg"
    assert licence_url == "https://creativecommons.org/licenses/by-sa/4.0/"


# ---------------------------------------------------------------------------
# Luna FIX round 6 (PR #395): the --root guard must reject ANY root inside
# /tmp (resolved prefix), not just /tmp itself (string equality). The old
# guard let ``--root /tmp/photos`` through and wrote images under /tmp.
# ---------------------------------------------------------------------------


def _main_rc(monkeypatch, tmp_path: Path, root: str) -> int:
    """Run the dry-run CLI against an empty CSV with --dry-db so no
    network, DB or photo bytes are involved; return its exit code."""
    from scripts import photo_store_dryrun as dryrun

    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("barcode\n")
    monkeypatch.setattr(
        sys,
        "argv",
        ["photo_store_dryrun.py", "--root", root, "--csv", str(empty_csv), "--dry-db"],
    )
    return dryrun.main()


def test_dryrun_main_rejects_root_inside_tmp(monkeypatch, tmp_path):
    """--root /tmp/photos must be rejected (Luna round 6): the old guard
    compared strings and only rejected /tmp itself."""
    assert _main_rc(monkeypatch, tmp_path, "/tmp/photos") == 2


def test_dryrun_main_rejects_tmp_root_itself(monkeypatch, tmp_path):
    """/tmp itself stays rejected (keep covered)."""
    assert _main_rc(monkeypatch, tmp_path, "/tmp") == 2


def test_dryrun_main_rejects_repo_root(monkeypatch, tmp_path):
    """A root inside the repository stays rejected (issue #388 item 1)."""
    repo_root = str(Path(__file__).resolve().parents[1])
    assert _main_rc(monkeypatch, tmp_path, repo_root) == 2


# ---------------------------------------------------------------------------
# Issue #306 remaining ACs (guide at c7ea4a77): coverage reporting and the
# incomplete-run exit code. AC4 wants "EANs with a photo / priced EANs,
# overall and top-1000"; the guide requires the dry run to return NONZERO
# when fewer than the requested photos (default 50) are stored or indexed.
# ---------------------------------------------------------------------------


def test_coverage_counts_multiple_sources_once_per_priced_ean():
    """Edge case (guide): multiple sources count ONCE per priced EAN —
    the numerator is the set of distinct priced EANs that have a photo,
    never the number of photo rows."""
    from scripts.photo_store_dryrun import coverage_counts

    photo_eans = {EAN, EAN, "9008700145268"}  # duplicate source rows
    priced_eans = {EAN, "9008700145268", "9008700999999"}
    assert coverage_counts(photo_eans, priced_eans) == (2, 3)


@pytest.fixture
def stored_photo(tmp_path):
    url = "https://off388.example/a.png"
    with _store(
        tmp_path, _mock_transport({url: _png_bytes()}), min_interval=0
    ) as store:
        return store.fetch(EAN, "off", url)


def test_stored_progress_eans_counts_earlier_runs(tmp_path, stored_photo):
    """A real earlier fetch counts, but a log entry alone is insufficient."""
    from scripts.photo_store_dryrun import stored_progress_eans

    with (tmp_path / "progress.jsonl").open("a", encoding="utf-8") as log:
        log.write('not-json\n{"ean": "1111111111111", "source": "off"}\n')
    assert stored_progress_eans(tmp_path) == {EAN}


@pytest.mark.parametrize("field", ["path", "thumb_path"])
@pytest.mark.parametrize("damage", ["deleted", "corrupt"])
def test_stored_progress_eans_requires_both_files(
    tmp_path, stored_photo, field, damage
):
    from scripts.photo_store_dryrun import stored_progress_eans

    path = getattr(stored_photo, field)
    if damage == "deleted":
        path.unlink()
    else:
        path.write_bytes(b"broken image")
    assert stored_progress_eans(tmp_path) == set()


def test_stored_progress_eans_requires_matching_original(tmp_path, stored_photo):
    from scripts.photo_store_dryrun import stored_progress_eans

    stored_photo.path.write_bytes(_png_bytes(40, 30))
    assert stored_progress_eans(tmp_path) == set()


def test_stored_progress_eans_requires_one_intact_source(tmp_path, stored_photo):
    from scripts.photo_store_dryrun import stored_progress_eans

    url = "https://chain388.example/b.png"
    with _store(
        tmp_path, _mock_transport({url: _png_bytes()}), min_interval=0
    ) as store:
        chain = store.fetch(EAN, "konzum", url)
    stored_photo.path.unlink()
    assert stored_progress_eans(tmp_path) == {EAN}
    chain.thumb_path.unlink()
    assert stored_progress_eans(tmp_path) == set()


def test_stored_progress_eans_missing_log_is_empty(tmp_path):
    """A fresh root has no progress log — the empty set, never an error."""
    from scripts.photo_store_dryrun import stored_progress_eans

    assert stored_progress_eans(tmp_path) == set()


def test_coverage_line_zero_priced_reports_no_division_error():
    """Edge case (guide): zero priced EANs reports 0/0 without a
    ZeroDivisionError."""
    from scripts.photo_store_dryrun import coverage_line

    assert coverage_line(0, 0).startswith("0/0")


def test_top1000_ranking_sql_matches_binding_decision():
    """The DECISION (parent, Claude 16.12) pins the top-1000 metric: EANs
    ordered by the number of distinct chains with a price observation in
    the last 30 days (window ends at the run date), ties broken by the most
    recent observation, then the lower EAN. The dry run's ranking SQL must
    express exactly that (LIMIT-parameterised, pure SELECT)."""
    from scripts.photo_store_dryrun import TOP1000_EANS_SQL

    sql = " ".join(TOP1000_EANS_SQL.split()).lower()
    assert "count(distinct cp.chain_id)" in sql
    assert "max(p.price_date)" in sql
    assert "current_date - 30" in sql  # window ends at the run date
    assert "order by chain_count desc, last_seen desc, ean asc" in sql
    assert "limit $1" in sql


def test_dryrun_incomplete_run_returns_nonzero(monkeypatch, tmp_path):
    """The guide: the dry run returns NONZERO when fewer than the requested
    photos (default 50) are stored. An empty CSV stores 0 — exit 1, not 0."""
    rc = _main_rc(monkeypatch, tmp_path, "/mnt/e/cjena/photos-lane306-test")
    assert rc == 1


def _main_rc_with_dsn(monkeypatch, tmp_path: Path, root: str, dsn: str) -> int:
    """Run the dry-run CLI with --dry-db AND a coverage DSN; return exit code."""
    from scripts import photo_store_dryrun as dryrun

    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("barcode\n")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "photo_store_dryrun.py",
            "--root",
            root,
            "--csv",
            str(empty_csv),
            "--dry-db",
            "--ro-dsn",
            dsn,
        ],
    )
    return dryrun.main()


def test_coverage_excludes_truncated_cache_hit(
    monkeypatch, tmp_path, stored_photo, capsys
):
    """The cached PNG header still opens, but its pixels cannot be loaded."""
    from scripts import photo_store_dryrun as dryrun

    stored_photo.path.write_bytes(stored_photo.path.read_bytes()[:50])
    store = _store(tmp_path, _mock_transport({}))
    monkeypatch.setattr(dryrun, "validate_photo_root", lambda root: tmp_path)
    monkeypatch.setattr(dryrun, "PhotoStore", lambda **kwargs: store)
    monkeypatch.setattr(dryrun, "read_eans", lambda *args: [EAN])
    monkeypatch.setattr(
        dryrun, "resolve_off_metadata", lambda *args: (stored_photo.source_url, None)
    )

    async def coverage_sets(dsn):
        return {EAN}, {EAN}

    monkeypatch.setattr(dryrun, "fetch_coverage_sets", coverage_sets)
    _main_rc_with_dsn(monkeypatch, tmp_path, str(tmp_path), "mock")
    output = capsys.readouterr()
    assert "invalid stored photo or thumbnail" in output.err
    assert "0 photos stored" in output.out
    assert "overall 0/1 (0.0%); top-1000 0/1 (0.0%)" in output.out


@pytest.mark.parametrize("dry_db", [True, False])
def test_dryrun_no_dsn_reports_coverage_unavailable(
    monkeypatch, tmp_path, capsys, dry_db
):
    rc = _one_photo_rc(monkeypatch, tmp_path, dry_db=dry_db, with_dsn=False)
    assert rc == 0
    assert "Coverage: unavailable" in capsys.readouterr().out


def test_dryrun_coverage_query_failure_fails(monkeypatch, tmp_path):
    """Luna FIX (PR #669): a coverage query that cannot connect (bad DSN)
    fails the run — exit NONZERO, never a silent pass."""
    from scripts import photo_store_dryrun as dryrun

    monkeypatch.setattr(
        dryrun,
        "fetch_coverage_sets",
        lambda dsn: _boom(),
    )
    rc = _main_rc_with_dsn(
        monkeypatch,
        tmp_path,
        "/mnt/e/cjena/photos-lane306-cov-bad",
        "postgresql://nobody@127.0.0.1:1/nope",
    )
    assert rc == 1


async def _boom():
    raise ConnectionError("coverage DB unreachable")


def _one_photo_rc(monkeypatch, tmp_path, *, dry_db=True, with_dsn=True):
    """Run with one stored photo and --limit 1, mocking both DB calls."""
    from scripts import photo_store_dryrun as dryrun

    csv = tmp_path / "one.csv"
    csv.write_text("barcode\n9008700124195\n")
    store = _store(tmp_path, _mock_transport({}))
    monkeypatch.setattr(dryrun, "validate_photo_root", lambda root: tmp_path)
    monkeypatch.setattr(dryrun, "PhotoStore", lambda **kwargs: store)
    monkeypatch.setattr(dryrun, "read_eans", lambda *args: [EAN])
    stored = _stored_fixture(tmp_path)
    monkeypatch.setattr(
        dryrun, "resolve_off_metadata", lambda *args: (stored.source_url, None)
    )

    coverage = AsyncMock(return_value=({EAN}, {EAN}))
    write = AsyncMock(return_value=1)
    monkeypatch.setattr(dryrun, "fetch_coverage_sets", coverage)
    monkeypatch.setattr(dryrun, "write_staging_rows", write)
    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "photo_store_dryrun.py",
            "--root",
            str(tmp_path),
            "--csv",
            str(csv),
            "--limit",
            "1",
            *(["--dry-db"] if dry_db else []),
            *(["--ro-dsn", "mock"] if with_dsn else []),
        ],
    )
    rc = dryrun.main()
    if not with_dsn:
        coverage.assert_not_called()
    if dry_db:
        write.assert_not_called()
    else:
        write.assert_awaited_once()
    return rc


def _stored_fixture(tmp_path):
    url = "https://off388.example/a.png"
    with _store(
        tmp_path, _mock_transport({url: _png_bytes()}), min_interval=0
    ) as store:
        return store.fetch(EAN, "off", url)


@pytest.mark.parametrize("dry_db", [True, False])
@pytest.mark.parametrize("indexed", [set(), {"9008700145268"}])
def test_incomplete_staged_index_fails(monkeypatch, tmp_path, dry_db, indexed):
    """An unrelated earlier photo cannot satisfy this run's limit."""
    from scripts import photo_store_dryrun as dryrun

    monkeypatch.setattr(dryrun, "stored_progress_eans", lambda root: indexed)
    assert _one_photo_rc(monkeypatch, tmp_path, dry_db=dry_db) == 1


def test_dry_db_complete_staged_index_succeeds(monkeypatch, tmp_path):
    """The positive control: the real progress log backs the stored photo."""
    rc = _one_photo_rc(monkeypatch, tmp_path)
    assert rc == 0
