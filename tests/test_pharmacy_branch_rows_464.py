"""#464b pharmacy branch rows: lepes + dvorzak only.

Two halves:

1. The enrichment rows match what the adapters really parse from the REAL
   published file names. LEPEŠ: the enrichment codes in stores.csv equal
   exactly the store IDs parsed from the real REAL_URL/TRG_URL fixtures of
   tests/test_lepes.py through LepesCrawler (no substring/prefix-only
   assertion). Dvoržak: the real live-index URLs (robots-checked
   2026-12-18) for 003 (the census REAL_URL), 006 and 007 parse through
   DvorzakCrawler to the exact store IDs 003/006/007; row 10717 keeps the
   published file metadata Gandhijeva 3/10090 with the city canonicalized
   to Zagreb (the published blob reads ZAGREBSUSEDGRAD; 10090 is a Zagreb
   postcode zone and every other dvorzak row and the census say Zagreb,
   #694) and blank coordinates (the census's Gandhijeva 1-3/10000
   disagrees — see evidence/pharmacy-geo-464b/provenance.txt).

2. The #464b staging script (evidence/pharmacy-geo-464b/scratch_counts.py)
   gates a production crawl_chain export offline: success copies the gated
   CSVs to --out with the final counts line; a partial download fails the
   raw store-ID set gate; a date with no published lists steps back one day
   (the only ValueError-triggered step-back); a file for the date whose
   stamp is unreadable fails the run closed instead of stepping back onto
   another day's data (Astra #695); thirty empty dates give up.
   All network paths are mocked at the adapters' fetch boundary with the
   real fixtures; all script output goes to tmp_path.

EXPECTED["lepes"] is pinned to the measured counts file
(evidence/pharmacy-geo-464b/lepes/counts.txt); EXPECTED["dvorzak"] stays
the 2026-12-13 measurement, unchanged by this PR.
"""

import csv
import datetime
import importlib.util
import io
import re
from pathlib import Path

import httpx

from crawler.cli.daily import EXPECTED
from crawler.store.dvorzak import DvorzakCrawler
from crawler.store.lepes import LepesCrawler

import tests.test_dvorzak as dvorzak_fixtures
import tests.test_lepes as lepes_fixtures

REPO = Path(__file__).resolve().parents[1]
STORES_CSV = REPO / "enrichment" / "stores.csv"
COUNTS_TXT = REPO / "evidence" / "pharmacy-geo-464b" / "lepes" / "counts.txt"

_spec = importlib.util.spec_from_file_location(
    "scratch_counts_464b",
    REPO / "evidence" / "pharmacy-geo-464b" / "scratch_counts.py",
)
assert _spec is not None
assert _spec.loader is not None
scratch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scratch)

ROBOTS_ALLOW = "User-agent: *\n"


def store_rows(chain: str) -> list[dict]:
    with open(STORES_CSV, newline="", encoding="utf-8") as f:
        return [row for row in csv.DictReader(f) if row["chain_code"] == chain]


# --- LEPEŠ: enrichment codes == the IDs parsed from the real fixtures ----


def test_lepes_enrichment_codes_equal_ids_parsed_from_real_fixtures():
    crawler = LepesCrawler()
    html = (
        f'<a href="{lepes_fixtures.REAL_URL}">Roba 09.12.</a>\n'
        f'<a href="{lepes_fixtures.TRG_URL}">Trg S. Tuđmana 4</a>'
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    parsed = sorted(store_id for _url, store_id, _published in entries)
    # Exactly two entries — both real locations under branch 70300524887.
    assert len(parsed) == 2
    # The exact enrichment codes, not a prefix/substring match: the parsed
    # IDs equal the stores.csv codes for lepes, and both sides are the full
    # "<branch-id>-<location token>" identifiers.
    codes = sorted(row["code"] for row in store_rows("lepes"))
    assert parsed == codes
    assert parsed == [
        "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101",
        "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-TRG-S-I-F-TUĐMANA-4_100",
    ]


# --- Dvoržak: real live-index URLs parse to the exact store IDs ----------


def test_dvorzak_real_index_urls_parse_to_exact_store_ids():
    crawler = DvorzakCrawler()
    html = "\n".join(
        f'<a href="{url}">list</a>'
        for url in (
            dvorzak_fixtures.REAL_URL,
            dvorzak_fixtures.URL_006,
            dvorzak_fixtures.URL_007,
        )
    )
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert sorted(store.store_id for _url, store in entries) == [
        "003",
        "006",
        "007",
    ]
    # The index-free per-URL path agrees.
    store_003 = crawler.parse_store_from_filename(dvorzak_fixtures.REAL_URL)
    store_006 = crawler.parse_store_from_filename(dvorzak_fixtures.URL_006)
    store_007 = crawler.parse_store_from_filename(dvorzak_fixtures.URL_007)
    assert store_003 is not None
    assert store_006 is not None
    assert store_007 is not None
    assert store_003.store_id == "003"
    assert store_006.store_id == "006"
    assert store_007.store_id == "007"


def test_dvorzak_007_row_keeps_published_file_metadata():
    crawler = DvorzakCrawler()
    store = crawler.parse_store_from_filename(dvorzak_fixtures.URL_007)
    assert store is not None
    assert store.store_id == "007"
    # The published file blob GANDHIJEVA310090ZAGREBSUSEDGRADHRVATSKA
    # parses to this; the census's Gandhijeva 1-3/10000 disagrees (street
    # and zipcode are NOT normalized to it, provenance.txt).
    assert store.street_address == "Gandhijeva 3"
    assert store.city == "Zagrebsusedgrad"
    assert store.zipcode == "10090"

    rows = [row for row in store_rows("dvorzak") if row["code"] == "007"]
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == "10717"
    assert row["address"] == "Gandhijeva 3"
    # The row canonicalizes the city the blob mangles: 10090 is a Zagreb
    # postcode zone, every other dvorzak row and the census say Zagreb,
    # and "Zagrebsusedgrad" is not shopper-findable (#694, Luna BLOCK).
    assert row["city"] == "Zagreb"
    assert row["zipcode"] == "10090"
    # Blank coordinates: no OSM candidate (unresolved.txt), #93 never
    # invented.
    assert row["lat"] == ""
    assert row["lon"] == ""


# --- issue #464 guide: schema, LF and coordinate constraints --------------


def test_rows_schema_unique_lf():
    """Guide: header exact, ids unique and > 10711, LF only,
    (chain_code, code) unique; the appended rows carry exactly 10 columns.

    Scope: the blank-id legacy rows and the 78 pre-existing tommy
    (chain, code) dups are out of #464b's scope (reviewer at c8ba7f62),
    so id uniqueness covers the numeric ids and pair uniqueness covers
    the #464b chains plus every appended row file-wide.
    """
    raw = STORES_CSV.read_bytes()
    assert b"\r" not in raw, "stores.csv must be LF-only (grep -c $'\\r' == 0)"
    text = raw.decode("utf-8")
    rows = list(csv.reader(io.StringIO(text)))
    header = "id,chain_code,code,type,address,city,zipcode,lat,lon,phone".split(",")
    assert rows[0] == header, "header must be exact"
    body = rows[1:]
    numeric = [row for row in body if row[0].strip().isdigit()]
    ids = [row[0] for row in numeric]
    assert len(ids) == len(set(ids)), "numeric ids must be unique"
    appended = [row for row in numeric if int(row[0]) > 10711]
    assert appended, "the #464b appended row(s) must exist"
    scoped = [(row[1], row[2]) for row in body if row[1] in ("lepes", "dvorzak")]
    assert len(scoped) == len(set(scoped)), "(chain_code, code) must be unique"
    all_pairs = [(row[1], row[2]) for row in body]
    for row in appended:
        pair = (row[1], row[2])
        assert all_pairs.count(pair) == 1, f"appended pair not unique: {pair}"
        assert len(row) == 10, f"appended row must carry 10 columns: {row}"


def test_rows_coordinates_in_croatia_or_blank():
    """Guide: the appended rows carry coordinates inside Croatia
    (lat 42.4-46.6, lon 13.4-19.5) or both blank (#93: never invented)."""
    with open(STORES_CSV, newline="", encoding="utf-8") as f:
        rows = [
            row
            for row in csv.DictReader(f)
            if row["id"].strip().isdigit() and int(row["id"]) > 10711
        ]
    assert rows, "the #464b appended row(s) must exist"
    for row in rows:
        lat, lon = row["lat"], row["lon"]
        if lat == "" and lon == "":
            # Unverified: logged in evidence/.../unresolved.txt (#93).
            continue
        assert lat != "" and lon != "", f"half-set coordinates: {row}"
        assert 42.4 <= float(lat) <= 46.6, f"lat outside Croatia: {row}"
        assert 13.4 <= float(lon) <= 19.5, f"lon outside Croatia: {row}"


# --- EXPECTED: lepes pinned to the measured counts file -------------------


def test_expected_lepes_equals_measured_counts_file():
    text = COUNTS_TXT.read_text(encoding="utf-8")
    m = re.search(
        r"^n_stores=(\d+) n_products\(distinct product_id\)=(\d+) "
        r"n_prices\(rows kept\)=(\d+)$",
        text,
        re.MULTILINE,
    )
    assert m is not None
    measured = tuple(int(group) for group in m.groups())
    assert EXPECTED["lepes"] == measured
    assert EXPECTED["lepes"] == (2, 11_210, 13_633)
    # dvorzak stays the 2026-12-13 measurement — unchanged by this PR.
    assert EXPECTED["dvorzak"] == (3, 16_069, 37_140)


# --- staging script: offline, real fixture mocks, tmp_path output ---------


def _lepes_index_html() -> str:
    return (
        f'<a href="{lepes_fixtures.REAL_URL}">Roba 09.12.</a>\n'
        f'<a href="{lepes_fixtures.TRG_URL}">Trg S. Tuđmana 4</a>'
    )


def test_scratch_counts_lepes_success_copies_gated_export(
    tmp_path: Path, capsys, monkeypatch
):
    monkeypatch.setattr(LepesCrawler, "REQUEST_DELAY", 0)
    index_html = _lepes_index_html()

    def fake_fetch(self, url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url.endswith("34141/"):
            return index_html
        # The real fixture header + the first two real published rows.
        return lepes_fixtures.GUIDE_FIXTURE

    monkeypatch.setattr(LepesCrawler, "fetch_text", fake_fetch)

    scratch_dir = tmp_path / "scratch"
    out_dir = tmp_path / "out"
    rc = scratch.main(
        [
            "lepes",
            "--date",
            "2026-12-10",
            "--scratch",
            str(scratch_dir),
            "--out",
            str(out_dir),
        ]
    )
    assert rc == 0
    # The raw CSVs are copied to --out only after the gates pass.
    for name in ("stores.csv", "products.csv", "prices.csv"):
        assert (out_dir / name).is_file()
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[0] == "measured date: 2026-12-10"
    # Two stores (both real locations), the two distinct sifra products,
    # four kept price rows (one per store × product).
    assert lines[-1] == (
        "n_stores=2 n_products(distinct product_id)=2 n_prices(rows kept)=4"
    )
    # The run's own INFO logs go to stderr, so the evidence stderr.log is
    # meaningful and not empty (one INFO parse line per store).
    assert (
        "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101: 2 products"
        in captured.err
    )
    assert (
        "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-TRG-S-I-F-TUĐMANA-4_100: 2 products"
        in captured.err
    )


def test_scratch_counts_rejects_nonempty_scratch(tmp_path: Path, capsys, monkeypatch):
    # A stale scratch tree with leftover raw CSVs fails closed before any
    # fetch: the stale export must not be counted as this run's.
    monkeypatch.setattr(LepesCrawler, "REQUEST_DELAY", 0)
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    for name in ("stores", "products", "prices"):
        (scratch_dir / f"{name}.csv").write_text("header\nstale-row\n")
    out_dir = tmp_path / "out"
    rc = scratch.main(
        [
            "lepes",
            "--date",
            "2026-12-10",
            "--scratch",
            str(scratch_dir),
            "--out",
            str(out_dir),
        ]
    )
    assert rc == 1
    assert f"scratch dir must be empty: {scratch_dir}" in capsys.readouterr().out
    assert not out_dir.exists()


def test_scratch_counts_partial_download_fails_store_id_gate(
    tmp_path: Path, capsys, monkeypatch
):
    monkeypatch.setattr(DvorzakCrawler, "REQUEST_DELAY", 0)
    index_html = (
        f'<a href="{dvorzak_fixtures.REAL_URL}">list</a>\n'
        f'<a href="{dvorzak_fixtures.URL_006}">list</a>'
    )
    fixture_bytes = dvorzak_fixtures.FIXTURE.read_bytes()

    def fake_fetch_text(self, url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        assert url == DvorzakCrawler.INDEX_URL
        return index_html

    def fake_fetch_binary(self, url, fp, **kwargs):
        if url == dvorzak_fixtures.REAL_URL:
            fp.write(fixture_bytes)
        else:
            raise httpx.ConnectError("branch file gone")

    monkeypatch.setattr(DvorzakCrawler, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(DvorzakCrawler, "fetch_binary", fake_fetch_binary)

    scratch_dir = tmp_path / "scratch"
    out_dir = tmp_path / "out"
    rc = scratch.main(
        [
            "dvorzak",
            "--date",
            "2026-12-11",
            "--scratch",
            str(scratch_dir),
            "--out",
            str(out_dir),
        ]
    )
    # 006's download failed and was skipped, so the raw export carries only
    # 003 while the index listed both: the store-ID set gate fails and
    # nothing is copied to --out.
    assert rc == 1
    out = capsys.readouterr().out
    assert "GATE FAIL" in out
    assert "raw store-ID set ['003'] != listed ['003', '006']" in out
    assert not out_dir.exists()


def test_scratch_counts_steps_back_one_day_on_empty_date(
    tmp_path: Path, capsys, monkeypatch
):
    monkeypatch.setattr(DvorzakCrawler, "REQUEST_DELAY", 0)
    # The index publishes only the 2026-12-11 list; the wanted date
    # 2026-12-12 has no file, so get_index raises ValueError and the script
    # steps back exactly one day (the only ValueError-triggered step-back).
    index_html = f'<a href="{dvorzak_fixtures.REAL_URL}">list</a>'
    fixture_bytes = dvorzak_fixtures.FIXTURE.read_bytes()

    def fake_fetch_text(self, url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        assert url == DvorzakCrawler.INDEX_URL
        return index_html

    def fake_fetch_binary(self, url, fp, **kwargs):
        assert url == dvorzak_fixtures.REAL_URL
        fp.write(fixture_bytes)

    monkeypatch.setattr(DvorzakCrawler, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(DvorzakCrawler, "fetch_binary", fake_fetch_binary)

    scratch_dir = tmp_path / "scratch"
    out_dir = tmp_path / "out"
    rc = scratch.main(
        [
            "dvorzak",
            "--date",
            "2026-12-12",
            "--scratch",
            str(scratch_dir),
            "--out",
            str(out_dir),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "measured date: 2026-12-11" in out
    assert (out_dir / "stores.csv").is_file()


def test_scratch_counts_bad_stamp_file_fails_instead_of_stepping_back(
    tmp_path: Path, capsys, monkeypatch
):
    # Astra #695: the requested date 2026-12-12 DID publish its 007 list,
    # but the file name carries an unreadable stamp (20261312, month 13),
    # so parse_index drops the link at debug level. The broad ValueError
    # step-back then measured 2026-12-11's single list and reported success
    # on stale data, silently dropping the whole 007 branch. The run must
    # fail closed instead of stepping back.
    monkeypatch.setattr(DvorzakCrawler, "REQUEST_DELAY", 0)
    bad_stamp_url = (
        "https://www.ljekarne-dvorzak.hr/wp-content/uploads/ji-cjenici/"
        "7%20-%20Zagreb%20Gajnice/"
        "21981372220_007_GANDHIJEVA310090ZAGREBSUSEDGRADHRVATSKA_004_ROBA_0008_"
        "20261312_0700.xml"
    )
    index_html = (
        f'<a href="{dvorzak_fixtures.REAL_URL}">list</a>\n'
        f'<a href="{bad_stamp_url}">list</a>'
    )
    fixture_bytes = dvorzak_fixtures.FIXTURE.read_bytes()

    def fake_fetch_text(self, url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        assert url == DvorzakCrawler.INDEX_URL
        return index_html

    def fake_fetch_binary(self, url, fp, **kwargs):
        assert url == dvorzak_fixtures.REAL_URL
        fp.write(fixture_bytes)

    monkeypatch.setattr(DvorzakCrawler, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(DvorzakCrawler, "fetch_binary", fake_fetch_binary)

    scratch_dir = tmp_path / "scratch"
    out_dir = tmp_path / "out"
    rc = scratch.main(
        [
            "dvorzak",
            "--date",
            "2026-12-12",
            "--scratch",
            str(scratch_dir),
            "--out",
            str(out_dir),
        ]
    )
    assert rc == 1
    out = capsys.readouterr().out
    # No step-back onto the stale 2026-12-11 measurement.
    assert "measured date: 2026-12-11" not in out
    assert "bad-date" in out
    assert not out_dir.exists()


def test_scratch_counts_gives_up_after_thirty_empty_dates(
    tmp_path: Path, capsys, monkeypatch
):
    monkeypatch.setattr(LepesCrawler, "REQUEST_DELAY", 0)
    # An index page with no recognized ROBA links: get_index_page raises
    # ValueError for every one of the 30 stepped-back dates.
    empty_index = '<a href="/UserDocsImages/Webcjenici/napomena.pdf">Napomena</a>'

    def fake_fetch(self, url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        return empty_index

    monkeypatch.setattr(LepesCrawler, "fetch_text", fake_fetch)

    scratch_dir = tmp_path / "scratch"
    out_dir = tmp_path / "out"
    rc = scratch.main(
        [
            "lepes",
            "--date",
            "2026-12-10",
            "--scratch",
            str(scratch_dir),
            "--out",
            str(out_dir),
        ]
    )
    assert rc == 1
    assert (
        "No lepes price lists in the 30 days before 2026-12-10"
        in capsys.readouterr().out
    )
    assert not out_dir.exists()
