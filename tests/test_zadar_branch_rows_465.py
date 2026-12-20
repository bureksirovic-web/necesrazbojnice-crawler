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
import re
from pathlib import Path

from crawler.cli.daily import EXPECTED
from crawler.store.zadar import ZadarCrawler

ROOT = Path(__file__).resolve().parents[1]
STORES_CSV = ROOT / "enrichment" / "stores.csv"
INDEX_HTML = ROOT / "evidence" / "zadar-433" / "cjenik-live.html"
COUNTS_TXT = ROOT / "evidence" / "zadar-465" / "counts.txt"

EXPECTED_CODES = {"011", "019", "021", "027", "035", "051", "060", "078", "094"}
# Croatia bbox from the geo-177 shared contract (geocoder_client.py).
LAT_MIN, LAT_MAX = 42.4, 46.6
LON_MIN, LON_MAX = 13.4, 19.5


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
