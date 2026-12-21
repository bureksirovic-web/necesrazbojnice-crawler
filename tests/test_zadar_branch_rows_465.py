"""#465 Ljekarna Zadar branch rows (lane qwen-crawler-465).

Binding acceptance rules from the ENRICHED guide, all offline:

1. enrichment/stores.csv carries exactly nine zadar rows, one per branch
   the live /cjenik page publishes (evidence/zadar-433/cjenik-live.html),
   codes kept as published strings with leading zeros, (chain_code, code)
   unique.
2. The rows' code -> (address, city) match the Store metadata the real
   adapter parses from the captured index page, exactly.
3. Coordinates: both lat/lon blank or both inside the Croatia bbox
   (lat 42.4-46.6, lon 13.4-19.5, geo-177 contract); 011 and 021 stay
   blank (#93: never invented); the row set is nonempty (not vacuous).
4. crawler.cli.daily.EXPECTED["zadar"] equals the measured counts line
   in evidence/zadar-465/counts.txt (committed from the 2026-12-20
   staging run).

No network, no geocoding: the only inputs are the captured fixtures.
"""

import csv
import datetime
import importlib.util
import io
import re
from pathlib import Path

from crawler.cli.daily import EXPECTED
from crawler.store.zadar import ZadarCrawler

ROOT = Path(__file__).resolve().parents[1]
STORES_CSV = ROOT / "enrichment" / "stores.csv"
INDEX_HTML = ROOT / "evidence" / "zadar-433" / "cjenik-live.html"
COUNTS_TXT = ROOT / "evidence" / "zadar-465" / "counts.txt"
PER_BRANCH_TSV = ROOT / "evidence" / "zadar-465" / "per-branch.tsv"
SCRIPT = ROOT / "evidence" / "zadar-465" / "scratch_counts.py"

EXPECTED_CODES = {"011", "019", "021", "027", "035", "051", "060", "078", "094"}
# Croatia bbox from the geo-177 shared contract (geocoder_client.py).
LAT_MIN, LAT_MAX = 42.4, 46.6
LON_MIN, LON_MAX = 13.4, 19.5

# The staging script's branch/product gates, imported the same way
# tests/test_pharmacy_branch_rows_464.py imports its scratch_counts.py.
_spec = importlib.util.spec_from_file_location("scratch_counts_465", SCRIPT)
assert _spec is not None and _spec.loader is not None
scratch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scratch)

# code -> (id, type, address, city, zipcode, lat, lon, phone), pinned from
# the committed rows and the saved geocode decision: ALL nine lat/lon blank
# (evidence/zadar-465/geocode-decisions.md — no exact Nominatim hit, #93);
# zipcode 23273 for 060 (Preko), 23000 for the eight Zadar rows; phone blank.
PINNED_ROWS = {
    "011": ("10718", "pharmacy", "Jurja Barakovića 2", "Zadar", "23000", "", "", ""),
    "019": ("10719", "pharmacy", "Jurja Barakovića 2", "Zadar", "23000", "", "", ""),
    "021": ("10720", "pharmacy", "Jurja Barakovića 2", "Zadar", "23000", "", "", ""),
    "027": ("10721", "pharmacy", "Braće Vranjanina 14", "Zadar", "23000", "", "", ""),
    "035": ("10722", "pharmacy", "Put Murvice 2", "Zadar", "23000", "", "", ""),
    "051": ("10723", "pharmacy", "Borelli 1", "Zadar", "23000", "", "", ""),
    "060": ("10724", "pharmacy", "Ive Mašine 4", "Preko", "23273", "", "", ""),
    "078": ("10725", "pharmacy", "Put vrela 2", "Zadar", "23000", "", "", ""),
    "094": ("10726", "pharmacy", "Put Petrića 34", "Zadar", "23000", "", "", ""),
}


def _zadar_rows() -> list[dict[str, str]]:
    with open(STORES_CSV, newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r["chain_code"] == "zadar"]


def test_nine_zadar_rows_unique_codes():
    rows = _zadar_rows()
    assert len(rows) == 9, f"expected exactly 9 zadar rows, got {len(rows)}"
    codes = [r["code"] for r in rows]
    assert set(codes) == EXPECTED_CODES, f"zadar codes changed: {set(codes)}"
    keys = [(r["chain_code"], r["code"]) for r in rows]
    assert len(keys) == len(set(keys)), "(chain_code, code) must be unique"


def test_zadar_rows_match_adapter_index():
    """The CSV rows' code -> (address, city) equal the metadata the real
    adapter parses from the captured live index page, exactly."""
    crawler = ZadarCrawler()
    html = INDEX_HTML.read_text(encoding="utf-8")
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 12))
    adapter = {
        store.store_id: (store.street_address, store.city)
        for _url, store, _published in entries
    }
    rows = _zadar_rows()
    assert rows, "no zadar rows in enrichment"
    from_csv = {r["code"]: (r["address"], r["city"]) for r in rows}
    assert from_csv == adapter, (
        f"zadar rows do not match the adapter index: csv={from_csv} adapter={adapter}"
    )


def test_zadar_coords_croatia_or_blank():
    rows = _zadar_rows()
    assert rows, "the zadar row set must be nonempty"
    by_code = {r["code"]: r for r in rows}
    for code in ("011", "021"):
        assert by_code[code]["lat"] == "", f"{code} lat must be blank (#93)"
        assert by_code[code]["lon"] == "", f"{code} lon must be blank (#93)"
    for r in rows:
        lat, lon = r["lat"], r["lon"]
        if lat == "" and lon == "":
            continue  # unverified: blank is the #93-compliant state
        assert lat != "" and lon != "", f"half-set coordinates: {r}"
        assert LAT_MIN <= float(lat) <= LAT_MAX, f"{r['code']}: lat out of bbox"
        assert LON_MIN <= float(lon) <= LON_MAX, f"{r['code']}: lon out of bbox"


def test_zadar_rows_exact_metadata_pinned():
    """Every zadar row's exact metadata is pinned: id, type, address, city,
    zipcode, lat, lon, phone. Coordinates for all nine codes are blank per
    the saved geocode decision (geocode-decisions.md); zipcode 23273 for 060
    (Preko), 23000 otherwise. An in-bbox coordinate for 019 or a changed
    zipcode for 060 fails here, not just the bbox test."""
    rows = _zadar_rows()
    by_code = {r["code"]: r for r in rows}
    assert set(by_code) == set(PINNED_ROWS), f"zadar codes changed: {set(by_code)}"
    for code, pinned in PINNED_ROWS.items():
        r = by_code[code]
        actual = (
            r["id"],
            r["type"],
            r["address"],
            r["city"],
            r["zipcode"],
            r["lat"],
            r["lon"],
            r["phone"],
        )
        assert actual == pinned, f"{code}: row {actual} != pinned {pinned}"


def test_branch_row_gates_reject_dropped_rows():
    """Offline dropped-row regression for the staging script's gate 7/8:
    the 019 feed publishes 3,845 rows; a run that keeps fewer than that
    (3,844 or even 1) must fail the branch gates — kept > 0 alone is not
    enough — and positive prices must equal kept rows."""
    fails = scratch.branch_row_gates("019", 3845, 3845, 3844, 3844)
    assert fails, "kept != raw feed rows must fail the branch gates"
    fails = scratch.branch_row_gates("019", 3845, 3845, 1, 1)
    assert fails, "a near-empty kept set must fail"
    fails = scratch.branch_row_gates("019", 3845, 3845, 3845, 3844)
    assert fails, "positive != kept must fail"
    fails = scratch.branch_row_gates("019", 3845, 3844, 3844, 3844)
    assert fails, "raw rows != published Stavaka must fail"
    assert scratch.branch_row_gates("019", 3845, 3845, 3845, 3845) == []


def test_product_join_gates_two_way_identity():
    """Offline regression for the staging script's gate 10: products.csv and
    prices.csv product_id sets must be equal in BOTH directions. An unused
    products.csv ID (a product with no price row) fails even when the
    crawl/count totals agree."""
    fails = scratch.product_join_gates({"P1", "P2"}, {"P1"})
    assert fails and any("P2" in f for f in fails), (
        "unused products.csv product_id must fail"
    )
    fails = scratch.product_join_gates({"P1"}, {"P1", "P2"})
    assert fails, "unknown prices.csv product_id must fail"
    assert scratch.product_join_gates({"P1", "P2"}, {"P1", "P2"}) == []


def test_expected_zadar_matches_counts_file():
    """EXPECTED["zadar"] equals the measured counts line in
    evidence/zadar-465/counts.txt. The file is committed from the
    2026-12-20 staging run; a mismatch fails here."""
    text = COUNTS_TXT.read_text(encoding="utf-8")
    m = re.search(
        r"n_stores=(\d+) n_products\(distinct sifra\)=(\d+) "
        r"n_prices\(rows kept\)=(\d+)",
        text,
    )
    assert m is not None, f"no measured counts line in {COUNTS_TXT}"
    measured = tuple(int(group) for group in m.groups())
    assert EXPECTED["zadar"] == measured, (
        f"EXPECTED['zadar'] {EXPECTED['zadar']} != measured {measured}"
    )


def test_counts_recomputed_from_per_branch_export():
    """The counts line is recomputed from the per-branch export summary
    (evidence/zadar-465/per-branch.tsv), not merely trusted: nine branch
    rows, every branch's published Stavaka == raw feed rows == kept ==
    positive prices (the gate-7/8 equality the staging script now enforces),
    and the kept sum equals n_prices."""
    text = COUNTS_TXT.read_text(encoding="utf-8")
    m = re.search(
        r"n_stores=(\d+) n_products\(distinct sifra\)=(\d+) "
        r"n_prices\(rows kept\)=(\d+)",
        text,
    )
    assert m is not None, f"no measured counts line in {COUNTS_TXT}"
    n_stores, _n_products, n_prices = (int(g) for g in m.groups())
    with open(PER_BRANCH_TSV, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    assert len(rows) == 9, f"per-branch.tsv carries {len(rows)} rows, expected 9"
    assert {r["code"] for r in rows} == EXPECTED_CODES
    kept_sum = 0
    for r in rows:
        published = int(r["published_stavaka"])
        raw = int(r["raw_rows"])
        kept = int(r["parsed_kept"])
        positive = int(r["positive_prices"])
        assert published == raw == kept == positive, (
            f"{r['code']}: published {published} != raw {raw} != kept {kept} "
            f"!= positive {positive}"
        )
        kept_sum += kept
    assert n_stores == 9
    assert kept_sum == n_prices, (
        f"sum of per-branch kept rows {kept_sum} != n_prices {n_prices}"
    )


# --- offline staging-script integration (review round 2) ------------------

ZADAR_433 = ROOT / "evidence" / "zadar-433"
FEED_URL = ZadarCrawler.BASE_URL + "/cjenik/feed/proizvodi-{code}-latest.csv"
ROBOTS_TXT = (ZADAR_433 / "robots-live.txt").read_text(encoding="utf-8")
FEEDS = {
    code: (ZADAR_433 / f"proizvodi-{code}-latest.csv").read_text(encoding="utf-8-sig")
    for code in EXPECTED_CODES
}
STAGING_DATE = "2026-12-12"
COUNTS_LINE_RE = (
    r"n_stores=(\d+) n_products\(distinct sifra\)=(\d+) "
    r"n_prices\(rows kept\)=(\d+)"
)


def _offline_pages(index_html: str | None = None) -> dict[str, str]:
    """The captured zadar-433 robots, index and all nine feed CSVs keyed by
    the URLs the staging script and the adapter request."""
    pages = {
        f"{ZadarCrawler.BASE_URL}/robots.txt": ROBOTS_TXT,
        ZadarCrawler.INDEX_URL: (
            index_html
            if index_html is not None
            else INDEX_HTML.read_text(encoding="utf-8")
        ),
    }
    for code, text in FEEDS.items():
        pages[FEED_URL.format(code=code)] = text
    return pages


def _fake_fetch(pages: dict[str, str]):
    """A class-level fetch_text replacement dispatching on the URL (the
    test_pharmacy_branch_rows_464 pattern): the crawler instances
    crawl_chain builds inside the production path are mocked too."""

    def fetch(self, url, **kwargs):
        if url not in pages:
            raise OSError(f"unexpected URL requested: {url}")
        return pages[url]

    return fetch


def _run_staging(tmp_path, monkeypatch, index_html: str | None = None):
    monkeypatch.setattr(
        ZadarCrawler, "fetch_text", _fake_fetch(_offline_pages(index_html))
    )
    monkeypatch.setattr(ZadarCrawler, "REQUEST_DELAY", 0.0)
    scratch_dir = tmp_path / "scratch"
    out = tmp_path / "out"
    rc = scratch.main(
        ["--date", STAGING_DATE, "--scratch", str(scratch_dir), "--out", str(out)]
    )
    return rc, scratch_dir, out


def test_staging_replay_recomputes_counts_from_raw_exports(tmp_path, monkeypatch):
    """Offline integration regression (review round 2, finding 1): the
    staging script's main() runs end-to-end against the captured zadar-433
    index and the nine captured feed CSVs (class-level fetch_text mock;
    the production crawl_chain + ChainWriter export runs for real into
    --scratch). The counts are then RECOMPUTED from the raw exports and
    the captured feeds themselves — not from the script-generated
    per-branch.tsv/counts.txt summaries the old test read: per-branch raw
    feed rows == published Stavaka == kept == positive, the kept sum ==
    n_prices, and the distinct product count recomputed both from the raw
    products.csv and from the feeds' sifra_robe column == n_products.
    Reverting the main() gate calls to the new gates (branch_row_gates /
    product_join_gates wiring) keeps the helper tests green; this test
    fails when the raw exports stop carrying the recomputed numbers."""
    rc, scratch_dir, out = _run_staging(tmp_path, monkeypatch)
    assert rc == 0, "the offline replay of the captured run must pass every gate"
    chain_dir = scratch_dir / "staging" / STAGING_DATE / "zadar"

    # Raw feed rows per branch, recomputed from the captured feeds.
    raw_rows = {code: scratch.raw_feed_row_count(text) for code, text in FEEDS.items()}
    # Published Stavaka per branch, recomputed from the captured index.
    published = scratch.index_stavaka(
        INDEX_HTML.read_text(encoding="utf-8"), ZadarCrawler()
    )
    assert set(published) == EXPECTED_CODES
    for code in EXPECTED_CODES:
        assert published[code] == raw_rows[code], (
            f"{code}: published Stavaka {published[code]} != raw feed rows {raw_rows[code]}"
        )

    # kept/positive recomputed from the RAW prices.csv export.
    kept, positive, seen = scratch.per_branch_price_counts(
        chain_dir / "prices.csv", tuple(sorted(EXPECTED_CODES))
    )
    assert seen == set(EXPECTED_CODES)
    for code in EXPECTED_CODES:
        assert kept[code] == raw_rows[code], f"{code}: kept != raw feed rows"
        assert positive[code] == kept[code], f"{code}: positive != kept"

    # Distinct product IDs recomputed from the RAW products.csv export and
    # from the captured feeds' sifra_robe column (the adapter maps
    # product_id <- sifra_robe, required).
    with open(chain_dir / "products.csv", newline="", encoding="utf-8") as f:
        product_rows = list(csv.DictReader(f))
    product_ids = {r["product_id"] for r in product_rows}
    assert len(product_ids) == len(product_rows), (
        "products.csv must carry one row per product_id"
    )
    feed_sifra: set[str] = set()
    for text in FEEDS.values():
        feed_sifra.update(
            r["sifra_robe"] for r in csv.DictReader(io.StringIO(text), delimiter=";")
        )
    assert feed_sifra == product_ids, (
        "products.csv product_ids != the feeds' distinct sifra_robe"
    )

    # The script-generated counts.txt must equal the recomputation.
    m = re.search(COUNTS_LINE_RE, (out / "counts.txt").read_text(encoding="utf-8"))
    assert m, "no counts line in counts.txt"
    n_stores, n_products, n_prices = (int(g) for g in m.groups())
    assert n_stores == len(EXPECTED_CODES)
    assert n_products == len(product_ids) == len(feed_sifra), (
        f"n_products {n_products} != recomputed distinct product count "
        f"{len(product_ids)}"
    )
    assert (
        n_prices
        == sum(raw_rows.values())
        == sum(kept.values())
        == sum(positive.values())
    ), f"n_prices {n_prices} != recomputed row sums"


def test_staging_replay_dropped_feed_row_blocks(tmp_path, monkeypatch):
    """Negative case (finding 1): serving the 019 feed with its last data
    row dropped must fail the run closed — gate 7 compares the RAW feed
    rows against the published Stavaka (3.845), so 3,844 served rows fail
    even though the crawl keeps every row it was served, and no counts
    are reported."""
    pages = _offline_pages()
    feed_url = FEED_URL.format(code="019")
    records = list(csv.reader(io.StringIO(pages[feed_url]), delimiter=";"))
    assert len(records) == 3846, f"captured 019 feed shape changed: {len(records)}"
    buf = io.StringIO()
    csv.writer(buf, delimiter=";").writerows(records[:-1])
    pages[feed_url] = buf.getvalue()
    monkeypatch.setattr(ZadarCrawler, "fetch_text", _fake_fetch(pages))
    monkeypatch.setattr(ZadarCrawler, "REQUEST_DELAY", 0.0)
    scratch_dir = tmp_path / "scratch"
    out = tmp_path / "out"
    rc = scratch.main(
        ["--date", STAGING_DATE, "--scratch", str(scratch_dir), "--out", str(out)]
    )
    assert rc == 1, "a dropped feed row must block the run"
    blocked = (out / "BLOCKED.txt").read_text(encoding="utf-8")
    assert "019" in blocked and "raw feed rows 3844" in blocked, blocked
    assert not (out / "counts.txt").exists(), "counts reported despite the blocked run"


def test_staging_replay_dropped_export_row_blocks(tmp_path, monkeypatch):
    """Negative case (review round 3, export-only gate-8 regression): the
    019 feed keeps its full 3,845 rows, so the published Stavaka still
    equals the raw feed rows and the OLD inline gate-7 check
    (raw_rows != published) passes; one exported 019 price row is dropped
    from prices.csv and CrawlResult.n_prices is decremented so gate 5
    agrees. Only the current branch_row_gates wiring (kept == raw feed
    rows) blocks this run: with the old inline checks the replay would
    stay green (3845 == 3845, kept > 0, positive > 0)."""
    real_crawl_chain = scratch.crawl_chain

    def crawl_with_dropped_export_row(chain, date, path):
        result = real_crawl_chain(chain, date, path)
        prices_csv = path / "prices.csv"
        with open(prices_csv, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        header = rows[0]
        store_col = header.index("store_id")
        product_col = header.index("product_id")
        kept_rows = [header]
        dropped = 0
        for row in rows[1:]:
            if (
                dropped == 0
                and row[store_col] == "019"
                and row[product_col] == "C024672"
            ):
                dropped = 1  # also referenced by the 011/021/... feeds' rows
                continue
            kept_rows.append(row)
        assert dropped == 1, "no 019/C024672 price row in the export"
        with open(prices_csv, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(kept_rows)
        result.n_prices -= 1  # gate 5 must agree for gate 8 to be the failure
        return result

    monkeypatch.setattr(scratch, "crawl_chain", crawl_with_dropped_export_row)
    monkeypatch.setattr(ZadarCrawler, "fetch_text", _fake_fetch(_offline_pages()))
    monkeypatch.setattr(ZadarCrawler, "REQUEST_DELAY", 0.0)
    scratch_dir = tmp_path / "scratch"
    out = tmp_path / "out"
    rc = scratch.main(
        ["--date", STAGING_DATE, "--scratch", str(scratch_dir), "--out", str(out)]
    )
    assert rc == 1, "a dropped exported price row must block the run"
    blocked = (out / "BLOCKED.txt").read_text(encoding="utf-8")
    assert "019" in blocked and "kept rows 3844 != raw feed rows 3845" in blocked, (
        blocked
    )
    assert not (out / "counts.txt").exists(), "counts reported despite the blocked run"


def test_staging_replay_unused_product_blocks(tmp_path, monkeypatch):
    """Negative case (finding 1): an exported products.csv row that no
    prices.csv row references (an unused product) must fail gate 10 even
    when the crawl/count totals agree — the run blocks with the unused
    product_id named, and no counts are reported."""
    real_crawl_chain = scratch.crawl_chain

    def crawl_with_unused_product(chain, date, path):
        result = real_crawl_chain(chain, date, path)
        products_csv = path / "products.csv"
        with open(products_csv, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        rows.append(["UNUSED-465", "", "Unused product", "", "", "", ""])
        with open(products_csv, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)
        result.n_products += 1  # the totals must agree for gate 10 to be the failure
        return result

    monkeypatch.setattr(scratch, "crawl_chain", crawl_with_unused_product)
    monkeypatch.setattr(ZadarCrawler, "fetch_text", _fake_fetch(_offline_pages()))
    monkeypatch.setattr(ZadarCrawler, "REQUEST_DELAY", 0.0)
    scratch_dir = tmp_path / "scratch"
    out = tmp_path / "out"
    rc = scratch.main(
        ["--date", STAGING_DATE, "--scratch", str(scratch_dir), "--out", str(out)]
    )
    assert rc == 1, "an unused product must block the run"
    blocked = (out / "BLOCKED.txt").read_text(encoding="utf-8")
    assert "UNUSED-465" in blocked, blocked
    assert not (out / "counts.txt").exists(), "counts reported despite the blocked run"


def test_staging_replay_duplicate_index_row_blocks(tmp_path, monkeypatch):
    """Review round 2, finding 2 (fail-open data-safety gate): the adapter's
    get_index_page keeps the FIRST row per duplicate code while the
    staging script's index_stavaka dict is last-wins, so an index carrying
    the 019 branch twice — Stavaka "1" then "3.845" — validated against
    the SECOND count (3.845, matching the normal 3,845-row feed) while
    the crawl used the FIRST row, and the run stayed green (the entries
    loop's duplicate check never fired: the adapter had already deduped).
    The duplicate must now fail the run closed, counted BEFORE the
    first-wins dedup."""
    html = INDEX_HTML.read_text(encoding="utf-8")
    pos = html.index("proizvodi-019-latest.csv")
    start = html.rindex("<tr>", 0, pos)
    end = html.index("</tr>", pos) + len("</tr>")
    row = html[start:end]
    assert '<td class="lj-cj-broj">3.845</td>' in row, "019 row shape changed"
    first = row.replace(
        '<td class="lj-cj-broj">3.845</td>', '<td class="lj-cj-broj">1</td>'
    )
    dup_html = html[:start] + first + row + html[end:]
    rc, _scratch_dir, out = _run_staging(tmp_path, monkeypatch, index_html=dup_html)
    assert rc == 1, "a duplicated index row must block the run"
    blocked = (out / "BLOCKED.txt").read_text(encoding="utf-8")
    assert "019" in blocked and "duplicate" in blocked.lower(), blocked
