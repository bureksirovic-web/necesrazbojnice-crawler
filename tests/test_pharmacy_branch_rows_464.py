"""Offline data tests for the #464 pharmacy branch rows (lane qwen-crawler-464).

Covers the rows appended to enrichment/stores.csv for Ljekarne Talan
(#449) and Ljekarne Skupnjak (#445), the measured EXPECTED floors in
crawler/cli/daily.py for talan and skupnjak (evidence/pharmacy-geo-464b/
<chain>/counts.txt), and the staging measurement script
evidence/pharmacy-geo-464b/scratch_counts.py.

Acceptance rules under test (continuation guide, Luna findings from #570):
- one row per (chain_code, code); codes are the adapters' exact store_ids
  (produced by the adapters' own fixture pages, never invented);
- coordinates: two finite Croatia-bbox values or both blank (#93: no
  centroid, no invented coordinate); PJ-02 stays blank: the census node
  n14382708461 is house 94/42104 and the saved Nominatim way 277854142
  is building-level (addresstype=building, place_rank=30), not exact
  house-level evidence (evidence/pharmacy-geo-464b/unresolved.txt);
- LF endings, ten-column Čakovec schema, ids unique and above the
  previous maximum (10711);
- the two hand-updated EXPECTED tuples equal the measured counts;
- the staging script crawls through crawler.crawl.crawl_chain into a
  daily.Paths staging layout, gates the raw export (count_rows == the
  CrawlResult counters, raw store IDs == the listed IDs, every listed
  ID has price rows) and copies to --out only when all gates pass.

The staging-script tests mock fetch_text at the adapter CLASS level (the
crawlers crawl_chain instantiates are built inside the production path),
using the adapters' own fixture constants; no test touches the network.
"""

import csv
import datetime
import importlib.util
import json
import re
from pathlib import Path

import pytest

from crawler.cli import daily
from crawler.cli.daily import EXPECTED
from crawler.store.skupnjak import SkupnjakCrawler
from crawler.store.talan import TalanCrawler

ROOT = Path(__file__).resolve().parents[1]
STORES_CSV = ROOT / "enrichment" / "stores.csv"
EVIDENCE = ROOT / "evidence" / "pharmacy-geo-464b"
SCRIPT = EVIDENCE / "scratch_counts.py"

HEADER = "id,chain_code,code,type,address,city,zipcode,lat,lon,phone"
# The previous maximum id in stores.csv before this lane's appends.
LAST_PREVIOUS_ID = 10711
# Chains whose rows this lane appends.
NEW_CHAINS = {"talan", "skupnjak"}
# Croatia bbox from the geo-177 shared contract (geocoder_client.py).
LAT_MIN, LAT_MAX = 42.4, 46.6
LON_MIN, LON_MAX = 13.4, 19.5


def _rows() -> list[dict[str, str]]:
    with open(STORES_CSV, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _load_test_module(name: str):
    """Import tests/<name>.py as a module to reuse its fixture constants."""
    path = ROOT / "tests" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_script():
    """Import evidence/pharmacy-geo-464b/scratch_counts.py as a module."""
    spec = importlib.util.spec_from_file_location("scratch_counts_464b", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_rows_schema_unique_lf():
    raw = STORES_CSV.read_bytes()
    assert b"\r" not in raw, "stores.csv must keep LF endings"
    first_line = raw.split(b"\n", 1)[0].decode("utf-8")
    assert first_line == HEADER

    rows = _rows()
    # Legacy rows predate the id column (1749 rows carry an empty id and
    # tommy carries duplicate (chain_code, code) keys); the guarantees
    # below apply to the populated ids and to the pharmacy chains this
    # lane touches.
    ids = [int(r["id"]) for r in rows if r["id"]]
    assert len(ids) == len(set(ids)), "populated ids must be unique"

    pharmacy_rows = [r for r in rows if r["chain_code"] in NEW_CHAINS]
    keys = [(r["chain_code"], r["code"]) for r in pharmacy_rows]
    assert len(keys) == len(set(keys)), "(chain_code, code) must be unique"

    new_rows = [r for r in rows if r["chain_code"] in NEW_CHAINS]
    # Pinned exactly (review round 1, finding 4): the five rows this lane
    # appends, with their ids. A deleted or re-keyed row fails here instead
    # of passing on any() + subset checks; all ids stay above the previous
    # maximum (10711).
    pinned = {
        ("talan", "P-6"): 10712,
        ("talan", "P-5"): 10713,
        ("skupnjak", "PJ-01"): 10714,
        ("skupnjak", "PJ-02"): 10715,
        ("skupnjak", "PJ-03"): 10716,
    }
    actual = {(r["chain_code"], r["code"]): int(r["id"]) for r in new_rows}
    assert actual == pinned, f"appended rows must be exactly {pinned}, got {actual}"
    for r in new_rows:
        assert r["type"] == "pharmacy"
        assert len(r) == 10


def test_rows_coordinates_in_croatia_or_blank():
    for r in _rows():
        if r["chain_code"] not in NEW_CHAINS:
            continue
        lat, lon = r["lat"], r["lon"]
        if lat == "" and lon == "":
            continue  # unverified: blank is the #93-compliant state
        assert lat != "" and lon != "", "lat/lon must be both present or both blank"
        assert LAT_MIN <= float(lat) <= LAT_MAX, f"{r['code']}: lat out of bbox"
        assert LON_MIN <= float(lon) <= LON_MAX, f"{r['code']}: lon out of bbox"


def test_pj02_coordinates_stay_blank():
    """Regression: PJ-02 Zagrebačka 13 keeps blank coords. The census
    node n14382708461 is house 94/42104 (not this house), and the saved
    Nominatim way 277854142 is building-level (addresstype=building,
    place_rank=30), not exact house-level evidence (#93: no centroid)."""
    pj02 = [
        r for r in _rows() if r["chain_code"] == "skupnjak" and r["code"] == "PJ-02"
    ]
    assert len(pj02) == 1
    assert pj02[0]["lat"] == "", "PJ-02 lat must be blank"
    assert pj02[0]["lon"] == "", "PJ-02 lon must be blank"


def test_pj03_zipcode_matches_nominatim_evidence():
    """Review round 2, finding 2 (#689): PJ-03 Koprivnička 78/A is in
    Šemovec, and the saved Nominatim evidence for that street
    (skupnjak/nominatim-PJ-03.json) gives postcode 42203. The row must
    carry the verified locality code, not 42202 (Trnovec Bartolovečki
    proper)."""
    hits = json.loads((EVIDENCE / "skupnjak" / "nominatim-PJ-03.json").read_text())
    postcodes = {h["display_name"].rsplit(", ", 2)[-2] for h in hits}
    assert postcodes == {"42203"}, f"evidence postcode changed: {postcodes}"
    pj03 = [
        r for r in _rows() if r["chain_code"] == "skupnjak" and r["code"] == "PJ-03"
    ]
    assert len(pj03) == 1
    assert pj03[0]["zipcode"] == "42203", (
        f"PJ-03 zipcode must be the verified Šemovec code 42203, "
        f"got {pj03[0]['zipcode']!r}"
    )


def test_rows_codes_match_adapter_fixtures():
    """Every enrichment code is a store_id the adapter's fixtures produce."""
    rows = _rows()

    # Talan: the fixture test's file_name/_page helpers build the chain's
    # published file names; parse them through the real index parser.
    talan_mod = _load_test_module("test_talan")
    talan_src = (ROOT / "tests" / "test_talan.py").read_text(encoding="utf-8")
    crawler = TalanCrawler()
    produced: set[str] = set()
    for token in sorted(set(re.findall(r"\bP-\d+\b", talan_src))):
        name = talan_mod.file_name(token, "20261211")
        entries = crawler.get_index_page(
            talan_mod._page([f"/cjenici/{name}"]), datetime.date(2026, 12, 11)
        )
        produced.update(store.store_id for _url, store in entries)
    talan_codes = {r["code"] for r in rows if r["chain_code"] == "talan"}
    assert talan_codes, "no talan rows in enrichment"
    assert talan_codes == {"P-5", "P-6"}, f"talan codes changed: {talan_codes}"
    assert talan_codes <= produced, (
        f"talan codes not produced: {talan_codes - produced}"
    )

    # Skupnjak: the fixture test's three real-shape URLs (PJ-01/02/03).
    skupnjak_mod = _load_test_module("test_skupnjak")
    entries = SkupnjakCrawler().get_index_page(
        skupnjak_mod.index_html(
            skupnjak_mod.PJ01_URL, skupnjak_mod.PJ02_URL, skupnjak_mod.PJ03_URL
        ),
        datetime.date(2026, 12, 11),
    )
    # skupnjak's index parser yields (url, store, published) triples.
    skupnjak_produced = {store.store_id for _url, store, _pub in entries}
    skupnjak_codes = {r["code"] for r in rows if r["chain_code"] == "skupnjak"}
    assert skupnjak_codes, "no skupnjak rows in enrichment"
    assert skupnjak_codes == {"PJ-01", "PJ-02", "PJ-03"}, (
        f"skupnjak codes changed: {skupnjak_codes}"
    )
    assert skupnjak_codes <= skupnjak_produced, (
        f"skupnjak codes not produced: {skupnjak_codes - skupnjak_produced}"
    )


def test_talan_p5_coords_stay_blank_unverified():
    """Regression (#700): P-5 Trg slobode 1 keeps blank coordinates. The
    saved Nominatim hit osm node 13233284774 ("Adiva Lekarna, 1, Trg
    slobode, ... Varaždin ... 42000", talan/nominatim-P-5.json) is
    addresstype=amenity, place_rank=30 — street quality under
    geocoder_client._quality (exact requires addresstype=house), not
    exact-house evidence. Branch identity is also unproven: the census's
    "Ljekarna Adiva" (owner Ljekarne Talan) is at Cvjetna cesta 9 (row
    10712), not Trg slobode 1, and the census Trg slobode 1 rows carry no
    coordinates. Rejected under the same exact-house rule as PJ-01/
    PJ-02/PJ-03; logged in unresolved.txt."""
    hits = json.loads((EVIDENCE / "talan" / "nominatim-P-5.json").read_text())
    node = next(
        h for h in hits if h["osm_type"] == "node" and h["osm_id"] == 13233284774
    )
    assert node["addresstype"] == "amenity"
    assert node["place_rank"] == 30, "the hit must stay street-quality evidence"
    p5 = [r for r in _rows() if r["chain_code"] == "talan" and r["code"] == "P-5"]
    assert len(p5) == 1
    assert p5[0]["lat"] == "", "P-5 lat must be blank (street-quality hit)"
    assert p5[0]["lon"] == "", "P-5 lon must be blank"
    unresolved = (EVIDENCE / "unresolved.txt").read_text(encoding="utf-8")
    assert "P-5" in unresolved and "13233284774" in unresolved


def test_p6_coords_pinned_and_unverified_branches_blank():
    """Counterexample guard (review round 1, finding 4): P-6 carries the
    census coordinates exactly (45.792175/15.962386, provenance.txt), and
    the four branches whose exact-house evidence is unverified stay blank
    — blanking P-6 or filling an unverified branch fails here."""
    rows = {
        (r["chain_code"], r["code"]): r
        for r in _rows()
        if r["chain_code"] in NEW_CHAINS
    }
    p6 = rows[("talan", "P-6")]
    assert (p6["lat"], p6["lon"]) == ("45.792175", "15.962386")
    for key in (
        ("talan", "P-5"),
        ("skupnjak", "PJ-01"),
        ("skupnjak", "PJ-02"),
        ("skupnjak", "PJ-03"),
    ):
        assert rows[key]["lat"] == "", f"{key} lat must be blank"
        assert rows[key]["lon"] == "", f"{key} lon must be blank"


def test_expected_floors_not_below_measured_evidence():
    """The hand-updated tuples equal the measured counts exactly,
    recomputed from the raw evidence exports themselves (review round 3,
    finding 6): counts.txt is only the claim; the raw stores.csv /
    products.csv / prices.csv are the measurement, and the distinct
    product_id count comes from the raw products.csv via count_rows."""
    for chain in ("talan", "skupnjak"):
        chain_dir = EVIDENCE / chain
        raw = daily.count_rows(chain_dir)
        assert raw is not None, f"count_rows failed on the raw export {chain_dir}"
        assert tuple(raw) == EXPECTED[chain], (
            f"{chain}: EXPECTED {EXPECTED[chain]} != raw-export counts {tuple(raw)}"
        )
        # The documented counts.txt line must agree with the raw exports.
        counts_file = chain_dir / "counts.txt"
        assert counts_file.exists(), f"missing {counts_file}"
        text = counts_file.read_text(encoding="utf-8")
        m = re.search(
            r"n_stores=(\d+) n_products\(distinct product_id\)=(\d+) "
            r"n_prices\(rows kept\)=(\d+)",
            text,
        )
        assert m, f"no measured counts line in {counts_file}"
        assert tuple(int(g) for g in m.groups()) == tuple(raw), (
            f"{chain}: counts.txt {m.groups()} != raw-export counts {tuple(raw)}"
        )


# --- staging script (offline, class-level fetch_text mocks) --------------


def _fake_fetch(pages: dict[str, str | Exception]):
    """A fetch_text replacement dispatching on the URL; a value that is
    an Exception instance is raised, as a failed download would be.
    Patched at the adapter CLASS level, so the bound call carries self."""

    def fetch(self_or_url, url=None, **kwargs):
        target = url if url is not None else self_or_url
        if target not in pages:
            raise OSError(f"unexpected URL requested: {target}")
        value = pages[target]
        if isinstance(value, Exception):
            raise value
        return value

    return fetch


SKUPNJAK_ROBOTS = "https://ljekarne-skupnjak.hr/robots.txt"
ROBOTS_OK = "User-agent: *\nDisallow: /private\n"


def test_scratch_counts_talan_success(tmp_path, monkeypatch, capsys):
    """The production crawl path exports the real fixture file: one store
    (P-6), the three raw CSVs land in --out, and the counts line equals
    count_rows on the raw export."""
    script = _load_script()
    talan_mod = _load_test_module("test_talan")
    csv_text = talan_mod.FIXTURE.read_text(encoding="utf-8-sig")
    file_url = f"https://ljekarnatalan.hr/cjenici/{talan_mod.REAL_FILE_NAME}"
    pages = {
        TalanCrawler.INDEX_URL: talan_mod._page(
            [f"/cjenici/{talan_mod.REAL_FILE_NAME}"]
        ),
        file_url: csv_text,
    }
    monkeypatch.setattr(TalanCrawler, "fetch_text", _fake_fetch(pages))

    scratch = tmp_path / "scratch"
    out = tmp_path / "out"
    rc = script.main(
        ["talan", "--date", "2026-12-11", "--scratch", str(scratch), "--out", str(out)]
    )
    assert rc == 0

    for name in ("stores.csv", "products.csv", "prices.csv"):
        assert (out / name).is_file(), f"{name} not copied to --out"
    counts = daily.count_rows(out)
    assert counts is not None and counts.stores == 1

    text = capsys.readouterr().out
    m = re.search(
        r"n_stores=(\d+) n_products\(distinct product_id\)=(\d+) "
        r"n_prices\(rows kept\)=(\d+)",
        text,
    )
    assert m, f"no counts line in output: {text}"
    assert tuple(int(g) for g in m.groups()) == tuple(counts)

    with open(out / "stores.csv", newline="", encoding="utf-8") as f:
        assert [r["store_id"] for r in csv.DictReader(f)] == ["P-6"]


def test_scratch_counts_partial_branch_fails_closed(tmp_path, monkeypatch, capsys):
    """A failing branch file (PJ-03) keeps the stores crawled before it,
    so the raw store IDs no longer equal the listed IDs: the run fails
    closed and copies nothing to --out."""
    script = _load_script()
    skupnjak_mod = _load_test_module("test_skupnjak")
    csv_text = skupnjak_mod.FIXTURE.read_text(encoding="utf-8-sig")
    pages = {
        SKUPNJAK_ROBOTS: ROBOTS_OK,
        SkupnjakCrawler.INDEX_URL: skupnjak_mod.index_html(
            skupnjak_mod.PJ01_URL, skupnjak_mod.PJ02_URL, skupnjak_mod.PJ03_URL
        ),
        skupnjak_mod.PJ01_URL: csv_text,
        skupnjak_mod.PJ02_URL: csv_text,
        skupnjak_mod.PJ03_URL: OSError("PJ-03 download failed"),
    }
    monkeypatch.setattr(SkupnjakCrawler, "fetch_text", _fake_fetch(pages))

    scratch = tmp_path / "scratch"
    out = tmp_path / "out"
    rc = script.main(
        [
            "skupnjak",
            "--date",
            "2026-12-12",
            "--scratch",
            str(scratch),
            "--out",
            str(out),
        ]
    )
    assert rc == 1
    assert not (out / "stores.csv").exists(), "output accepted despite partial crawl"
    text = capsys.readouterr().out
    assert "PJ-03" in text, f"failure does not name the missing branch: {text}"


def test_scratch_counts_steps_back_only_on_valueerror(tmp_path, monkeypatch, capsys):
    """Date stepping happens only for the adapter's get_index ValueError
    ("no goods files for that date"): the 20261211-dated skupnjak files
    are stale on 2026-12-14 (age 3 > MAX_STALE_DAYS) and current on
    2026-12-13 (age 2), so the run measures 2026-12-13. A non-ValueError
    index failure (DNS) propagates instead of stepping."""
    script = _load_script()
    skupnjak_mod = _load_test_module("test_skupnjak")
    csv_text = skupnjak_mod.FIXTURE.read_text(encoding="utf-8-sig")
    pages = {
        SKUPNJAK_ROBOTS: ROBOTS_OK,
        SkupnjakCrawler.INDEX_URL: skupnjak_mod.index_html(
            skupnjak_mod.PJ01_URL, skupnjak_mod.PJ02_URL, skupnjak_mod.PJ03_URL
        ),
        skupnjak_mod.PJ01_URL: csv_text,
        skupnjak_mod.PJ02_URL: csv_text,
        skupnjak_mod.PJ03_URL: csv_text,
    }
    monkeypatch.setattr(SkupnjakCrawler, "fetch_text", _fake_fetch(pages))

    scratch = tmp_path / "scratch"
    out = tmp_path / "out"
    rc = script.main(
        [
            "skupnjak",
            "--date",
            "2026-12-14",
            "--scratch",
            str(scratch),
            "--out",
            str(out),
        ]
    )
    assert rc == 0
    text = capsys.readouterr().out
    assert "stepping back" in text
    assert "measured date: 2026-12-13" in text

    # A DNS-style failure on the index is not a ValueError: it fails the
    # run instead of stepping the date back silently.
    dns_pages = dict(pages)
    dns_pages[SkupnjakCrawler.INDEX_URL] = OSError("DNS resolution failed")
    monkeypatch.setattr(SkupnjakCrawler, "fetch_text", _fake_fetch(dns_pages))
    with pytest.raises(OSError):
        script.main(
            [
                "skupnjak",
                "--date",
                "2026-12-14",
                "--scratch",
                str(tmp_path / "scratch2"),
                "--out",
                str(out),
            ]
        )


def test_scratch_counts_parse_valueerror_propagates(tmp_path, monkeypatch):
    """Regression (review round 3, finding 5): only the adapters' "no
    goods files for that date" ValueError steps the date back. A parse
    failure ValueError (mocked here, as a malformed index parse would
    raise) propagates out of the run instead of being swallowed as an
    empty date and exhausting the 30-step budget."""
    script = _load_script()

    def boom(self, date):
        raise ValueError("parse failure")

    monkeypatch.setattr(TalanCrawler, "get_index", boom)
    with pytest.raises(ValueError, match="parse failure"):
        script.main(
            [
                "talan",
                "--date",
                "2026-12-11",
                "--scratch",
                str(tmp_path / "scratch"),
                "--out",
                str(tmp_path / "out"),
            ]
        )


def test_scratch_counts_nonempty_scratch_fails_closed(tmp_path, monkeypatch):
    """Regression: a supplied scratch that already exists and is not
    empty fails closed (rc=1), so stale CSVs from an earlier run can
    never pass the gates; a fresh tmp_path scratch is accepted."""
    script = _load_script()
    talan_mod = _load_test_module("test_talan")
    csv_text = talan_mod.FIXTURE.read_text(encoding="utf-8-sig")
    file_url = f"https://ljekarnatalan.hr/cjenici/{talan_mod.REAL_FILE_NAME}"
    pages = {
        TalanCrawler.INDEX_URL: talan_mod._page(
            [f"/cjenici/{talan_mod.REAL_FILE_NAME}"]
        ),
        file_url: csv_text,
    }
    monkeypatch.setattr(TalanCrawler, "fetch_text", _fake_fetch(pages))

    scratch = tmp_path / "scratch"
    out = tmp_path / "out"
    args = [
        "talan",
        "--date",
        "2026-12-11",
        "--scratch",
        str(scratch),
        "--out",
        str(out),
    ]
    assert script.main(args) == 0  # fresh scratch accepted
    assert (out / "stores.csv").is_file()

    # The first run left the scratch nonempty: the second run fails
    # closed instead of reusing (or mixing with) the stale export.
    assert script.main(args) == 1


def test_scratch_counts_thirty_empty_dates_fail(tmp_path, monkeypatch, capsys):
    """An index with no recognized goods files on every one of the 30
    candidate dates fails the run (exit 1), never an empty success."""
    script = _load_script()
    talan_mod = _load_test_module("test_talan")
    uslug = talan_mod.file_name("P-6", "20261211", goods="USLUGE")
    pages = {TalanCrawler.INDEX_URL: talan_mod._page([f"/cjenici/{uslug}"])}
    monkeypatch.setattr(TalanCrawler, "fetch_text", _fake_fetch(pages))

    rc = script.main(
        [
            "talan",
            "--date",
            "2026-12-11",
            "--scratch",
            str(tmp_path / "scratch"),
            "--out",
            str(tmp_path / "out"),
        ]
    )
    assert rc == 1
    text = capsys.readouterr().out
    assert "No talan price lists" in text
    assert not (tmp_path / "out" / "stores.csv").exists()


def test_scratch_counts_phase_transition_keeps_pacing(tmp_path, monkeypatch):
    """Phase-transition pacing (review round 3, finding 1 rework): main's
    crawl_chain builds its own crawler instance, so the enumeration phase
    (scratch_counts get_index) and the crawl phase each carry a fresh
    per-host clock — sharing ONE crawler across the phases is the deferred
    #701 work. The real fetch_text path runs (pacing included) over a
    MockTransport; robots is preloaded so the measured sends are the index
    and the price file. Fake clock + sleep recorder: the two index sends
    (one per fresh crawler) are instant, and only the price-file send —
    the first send on a host whose clock is already set — waits out the
    per-host REQUEST_DELAY."""
    import httpx

    from crawler.store import base as store_base

    script = _load_script()
    talan_mod = _load_test_module("test_talan")
    csv_text = talan_mod.FIXTURE.read_text(encoding="utf-8-sig")
    file_url = f"https://ljekarnatalan.hr/cjenici/{talan_mod.REAL_FILE_NAME}"
    pages = {
        TalanCrawler.INDEX_URL: talan_mod._page(
            [f"/cjenici/{talan_mod.REAL_FILE_NAME}"]
        ),
        file_url: csv_text,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        target = str(request.url)
        if target not in pages:
            raise AssertionError(f"unexpected URL requested: {target}")
        return httpx.Response(200, text=pages[target])

    real_init = TalanCrawler.__init__

    def init(self):
        real_init(self)
        self.client = httpx.Client(transport=httpx.MockTransport(handler))
        # Robots preloaded (None = no rules, allow all): the test measures
        # the index/file sends, not the robots fetch.
        self._robots[TalanCrawler._robots_host_key(TalanCrawler.INDEX_URL)] = None

    monkeypatch.setattr(TalanCrawler, "__init__", init)

    now = [1000.0]
    recorded: list[float] = []

    def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(store_base, "monotonic", lambda: now[0])
    monkeypatch.setattr(store_base, "sleep", fake_sleep)

    assert TalanCrawler.REQUEST_DELAY == 2.0
    rc = script.main(
        [
            "talan",
            "--date",
            "2026-12-11",
            "--scratch",
            str(tmp_path / "scratch"),
            "--out",
            str(tmp_path / "out"),
        ]
    )
    assert rc == 0
    assert recorded == [2.0], (
        f"phase-transition pacing wrong: expected only the price-file "
        f"send to wait, sleeps {recorded}"
    )
