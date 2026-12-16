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

import httpx

from crawler.store.locator import LocatorHttp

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


def test_stored_progress_eans_counts_earlier_runs(tmp_path):
    """Luna FIX (PR #669): the coverage numerator must include photos stored
    by EARLIER runs — the staged photo index is <root>/progress.jsonl, so an
    EAN fetched in a previous run (not in this run's records) still counts."""
    from scripts.photo_store_dryrun import stored_progress_eans

    (tmp_path / "progress.jsonl").write_text(
        '{"ean": "1111111111111", "source": "off", "cached": true}\n'
        '{"ean": "2222222222222", "source": "off", "cached": false}\n'
        "not-json\n",
        encoding="utf-8",
    )
    assert stored_progress_eans(tmp_path) == {"1111111111111", "2222222222222"}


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


def test_dryrun_no_dsn_coverage_mandatory_fails(monkeypatch, tmp_path):
    """Luna FIX (PR #669): coverage is part of the run. A dry run with NO
    coverage DSN must exit NONZERO, not report 'unavailable' and pass."""
    rc = _main_rc(monkeypatch, tmp_path, "/mnt/e/cjena/photos-lane306-cov-nodsn")
    assert rc == 1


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
