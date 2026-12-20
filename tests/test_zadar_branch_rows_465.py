"""#465 Ljekarna Zadar branch rows (lane qwen-crawler-465, red batch).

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
   in evidence/zadar-465/counts.txt (intentionally absent in this red
   batch — the missing file is the expected red failure).

No network, no geocoding: the only inputs are the captured fixtures.
"""

import csv
import datetime
import importlib.util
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
    evidence/zadar-465/counts.txt. The file is intentionally absent in
    this red batch, so the read failing is the expected red state."""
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
