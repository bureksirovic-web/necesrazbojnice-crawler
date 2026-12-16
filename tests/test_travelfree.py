"""Tests for the Travel FREE adapter (crawler#663, mirrors hr#905).

Fixture: tests/fixtures/travelfree/sample.csv — the byte-for-byte Gruda
2026-12-16 capture (header + all 5764 rows), recorded 2026-12-16 from
https://travelfree.hr/modules/vtanchorprice/output/Gruda/Gruda_16122026014027.csv.
"""

import datetime

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.travelfree import FILENAME_PATTERN, TravelfreeCrawler

SAMPLE = "tests/fixtures/travelfree/sample.csv"
GT_URL = (
    "https://travelfree.hr/modules/vtanchorprice/output/Gruda/Gruda_16122026014027.csv"
)

HOMEPAGE = """<html><body>
<ul class="shop-list">
<li><a class="text-left select-store d-block btn btn-secondary " href="/">Trgovina  Gruda</a></li>
<li><a class="text-left select-store d-block btn btn-secondary " href="/novi-varos/">Trgovina  Novi Varoš</a></li>
<li><a class="text-left select-store d-block btn btn-secondary " href="/vinjani-donji/">Trgovina  Vinjani Donji</a></li>
<li><a class="text-left select-store d-block btn btn-secondary " href="/zupanja/">Trgovina  Županja</a></li>
</ul>
</body></html>"""


def test_parsed_fixture_full_capture():
    # The recorded measurement IS the fixture: all keepable rows parse,
    # every row keeps a distinct product, and the last keepable row is intact.
    crawler = TravelfreeCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=",")
    # Measured: 5764 data rows, 259 with no/nonpositive price -> keep_row
    # drops them; 5505 keepable (4 sifra repeat in the source, kept as-is).
    assert len(items) == 5505
    assert len(set(i.product_id for i in items)) == 5501
    first = items[0]
    assert first.product == "JAMESON *** 40%  1 L"
    assert first.product_id == "5794"
    assert first.price is not None and first.price > 0


def test_field_mapping_and_prices():
    crawler = TravelfreeCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=",")
    first = items[0]
    assert first.product == "JAMESON *** 40%  1 L"
    assert first.product_id == "5794"
    assert first.brand == "Jameson"
    assert first.unit == "l"
    assert float(first.price) == pytest.approx(17.52)  # Maloprodajna cijena
    assert float(first.unit_price) == pytest.approx(21.90)  # Cijenu za jedinicu mjere
    assert first.barcode == "5011007022297"  # valid Barkod preserved
    assert first.category == "Piće"


def test_valid_ean_preserved_and_chain_id_synthesized():
    # Measured on the 5505 keepable rows: 5442 carry a checksum-valid
    # Barkod; the rest are empty/garbage -> travelfree:<sifra> (#416 pattern).
    crawler = TravelfreeCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=",")
    ean = [i for i in items if i.barcode and not i.barcode.startswith("travelfree:")]
    synth = [i for i in items if i.barcode.startswith("travelfree:")]
    assert len(ean) == 5442
    assert len(synth) == 63
    # All valid barcodes are GTIN-8/12/13/14 digit strings.
    assert all(i.barcode.isdigit() and len(i.barcode) in (8, 12, 13, 14) for i in ean)
    # Synthesized ids are travelfree:<sifra>.
    for i in synth[:5]:
        assert i.barcode == f"travelfree:{i.product_id}"


def test_keep_row_drops_missing_or_nonpositive_price():
    crawler = TravelfreeCrawler()
    assert crawler.keep_row({"maloprodajna cijena": "17.52"}) is True
    assert crawler.keep_row({"maloprodajna cijena": ""}) is False
    assert crawler.keep_row({"maloprodajna cijena": "0,00"}) is False
    assert crawler.keep_row({"maloprodajna cijena": "abc"}) is False


def test_store_list_parsed_from_homepage():
    crawler = TravelfreeCrawler()
    stores = crawler.get_stores_page(HOMEPAGE)
    assert stores == [
        ("Gruda", "/"),
        ("Novi Varoš", "/novi-varos/"),
        ("Vinjani Donji", "/vinjani-donji/"),
        ("Županja", "/zupanja/"),
    ]


def test_store_list_empty_raises():
    crawler = TravelfreeCrawler()
    with pytest.raises(ValueError):
        crawler.get_stores_page("<html><body></body></html>")


def test_find_store_csv_fixed_time_backscan(monkeypatch):
    # Gruda publishes at 01:40:27 daily. Probe the fixed time going back;
    # the newest file on-or-before the wanted date wins.
    crawler = TravelfreeCrawler()
    probes: list[str] = []

    def fake_probe(url: str) -> int:
        probes.append(url)
        # Only the 15th and 16th exist at the fixed time.
        if "16122026014027" in url or "15122026014027" in url:
            return 200
        return 404

    monkeypatch.setattr(crawler, "_probe", fake_probe)
    found = crawler.find_store_csv("Gruda", datetime.date(2026, 12, 16))
    assert found is not None
    url, file_name = found
    assert url == GT_URL
    assert file_name == "Gruda_16122026014027.csv"
    # The wanted date is probed FIRST (newest-on-or-before).
    assert probes[0] == GT_URL


def test_find_store_csv_none_when_no_file(monkeypatch):
    # The other three stores have no files (verified 2026-12-16): find_store_csv
    # returns None and the store is skipped.
    crawler = TravelfreeCrawler()
    monkeypatch.setattr(crawler, "_probe", lambda url: 404)
    # Disable the expensive fallback scan by making it return nothing fast.
    found = crawler.find_store_csv("Županja", datetime.date(2026, 12, 16))
    assert found is None


def test_parse_store_from_name():
    crawler = TravelfreeCrawler()
    store = crawler.parse_store_from_name("Gruda")
    assert store.chain == "travelfree"
    assert store.store_id == "Gruda"
    assert store.name == "Travel FREE Gruda"


def test_iter_stores_sets_provenance_and_skips_empty(monkeypatch):
    text = open(SAMPLE, encoding="utf-8").read()
    crawler = TravelfreeCrawler()

    monkeypatch.setattr(
        crawler,
        "get_stores",
        lambda date: [
            ("Gruda", "/"),
            ("Županja", "/zupanja/"),
        ],
    )

    def fake_probe(url: str) -> int:
        return 200 if "Gruda" in url else 404

    monkeypatch.setattr(crawler, "_probe", fake_probe)

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        return text

    monkeypatch.setattr(TravelfreeCrawler, "fetch_text", fake_fetch)
    crawler._robots["travelfree.hr"] = None
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 16)))
    # Only Gruda has a file; Županja is skipped, not an error.
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "travelfree"
    assert store.store_id == "Gruda"
    assert store.name == "Travel FREE Gruda"
    assert len(store.items) == 5505
    item = store.items[0]
    assert item.source_file == "Gruda_16122026014027.csv"
    assert item.source_url == GT_URL
    assert item.published_date == datetime.date(2026, 12, 16)


def test_redirect_guard_off_host_fails_closed():
    import httpx

    crawler = TravelfreeCrawler()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "travelfree.hr":
            return httpx.Response(
                302, headers={"location": "https://evil.example.com/x.csv"}
            )
        return httpx.Response(200, text="pwned")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(GT_URL, encodings=["utf-8"])
    assert all("evil.example.com" not in u for u in seen)


def test_robots_fail_closed_on_non_404_status():
    # Only an explicit 404 allows crawling; a 401 fails closed (disallow
    # all). 401 is used because 403 is a BLOCKED_STATUS that aborts the
    # whole crawler before the robots branch.
    import httpx

    crawler = TravelfreeCrawler()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(401)
        return httpx.Response(200, text="")

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    crawler._ensure_robots(TravelfreeCrawler.INDEX_URL)
    parser = crawler._robots["travelfree.hr"]
    assert parser is not None
    assert parser.can_fetch("*", "https://travelfree.hr/anything") is False

    crawler2 = TravelfreeCrawler()

    def handler404(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(404)
        return httpx.Response(200, text="")

    crawler2.client = httpx.Client(transport=httpx.MockTransport(handler404))
    crawler2._ensure_robots(TravelfreeCrawler.INDEX_URL)
    assert crawler2._robots["travelfree.hr"] is None


def test_registered_everywhere():
    from crawler.crawl import CRAWLERS
    from crawler.cli.daily import EXPECTED
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert "travelfree" in CRAWLERS
    assert "travelfree" in EXPECTED
    assert CHAIN_CATEGORIES["travelfree"] == "grocery"
    assert CHAIN_DISPLAY_NAMES["travelfree"] == "Travel FREE"


def test_robots_bypass_scoped_to_csv_prefix():
    # The CSVs live under PrestaShop's boilerplate Disallow: /modules/; the
    # exact published CSV prefix is allowed, everything outside stays strict.
    crawler = TravelfreeCrawler()
    from urllib.robotparser import RobotFileParser

    parser = RobotFileParser()
    parser.parse(["User-agent: *", "Disallow: /modules/", "Allow: /"])
    crawler._robots["travelfree.hr"] = parser
    csv_url = (
        "https://travelfree.hr/modules/vtanchorprice/output/Gruda/"
        "Gruda_16122026014027.csv"
    )
    assert crawler._robots_allow(csv_url) is True
    # A non-CSV /modules/ path stays disallowed.
    assert crawler._robots_allow("https://travelfree.hr/modules/other/x.php") is False


def test_filename_pattern_reads_publish_date_not_wanted_date():
    """Luna #664 finding: the real filename is <Store>_<DDMMYYYYHHMMSS>.csv
    with NO underscore between date and time. The pattern must parse the
    publication date out of the filename so a historical file (probed for a
    later wanted date) records its OWN publish date, not the wanted date."""
    m = FILENAME_PATTERN.match("Gruda_16122026014027.csv")
    assert m is not None
    assert m.group("date") == "16122026"
    assert m.group("time") == "014027"
    assert m.group("store") == "Gruda"
    # The parsed date is the filename's date, independent of any wanted date.
    import datetime as _dt

    assert _dt.datetime.strptime(m.group("date"), "%d%m%Y").date() == _dt.date(
        2026, 12, 16
    )
    # A backscanned historical file carries its own (earlier) date.
    m2 = FILENAME_PATTERN.match("Gruda_10122026014027.csv")
    assert m2 is not None
    assert _dt.datetime.strptime(m2.group("date"), "%d%m%Y").date() == _dt.date(
        2026, 12, 10
    )


def test_filename_pattern_matches_published_shape():
    # Luna FIX round 1 (PR #664): the published name is <Store>_<DDMMYYYYHHMMSS>.csv
    # — date and time are 14 consecutive digits with NO underscore between
    # them. The pattern must match it so provenance parses the real date.
    from crawler.store.travelfree import FILENAME_PATTERN

    m = FILENAME_PATTERN.match("Gruda_16122026014027.csv")
    assert m is not None
    assert m.group("store") == "Gruda"
    assert m.group("date") == "16122026"
    assert m.group("time") == "014027"


def test_iter_stores_provenance_uses_file_date_not_requested(monkeypatch):
    # Luna FIX round 1 (PR #664): provenance must come from the file name's
    # date, not the requested date. Probe a file published the day before.
    import datetime as _dt

    text = open(SAMPLE, encoding="utf-8").read()
    crawler = TravelfreeCrawler()
    monkeypatch.setattr(crawler, "get_stores", lambda date: [("Gruda", "/")])

    # Only the 15th exists at the fixed time; request the 16th.
    def fake_probe(url: str) -> int:
        return 200 if "15122026014027" in url else 404

    monkeypatch.setattr(crawler, "_probe", fake_probe)
    monkeypatch.setattr(TravelfreeCrawler, "fetch_text", lambda self, url, **kw: text)
    crawler._robots["travelfree.hr"] = None
    stores = list(crawler.iter_stores(_dt.date(2026, 12, 16)))
    assert len(stores) == 1
    item = stores[0].items[0]
    assert item.published_date == _dt.date(2026, 12, 15)
    assert item.source_file == "Gruda_15122026014027.csv"


def test_find_store_csv_drift_fallback_finds_non_fixed_time(monkeypatch):
    # Luna FIX round 1 (PR #664): the fixed-time backscan misses stores that
    # publish at a drifting time (verified 2026-12-16: Novi Varoš 01:42:35,
    # Vinjani Donji 01:44:01, Županja 01:44:28). The minute-granular fallback
    # must find them.
    crawler = TravelfreeCrawler()
    hit = "Novi%20Varo%C5%A1_16122026014235.csv"

    def fake_probe(url: str) -> int:
        return 200 if hit in url else 404

    monkeypatch.setattr(crawler, "_probe", fake_probe)
    found = crawler.find_store_csv("Novi Varoš", datetime.date(2026, 12, 16))
    assert found is not None
    url, file_name = found
    assert file_name == hit
    assert url.endswith("/" + hit)


def test_find_store_csv_prefers_todays_out_of_band_over_yesterday(monkeypatch):
    # Luna #664 r5: when BOTH yesterday's file and today's out-of-band file
    # exist, today's wins (newest-on-or-before), even though the backscan ran
    # first and remembered yesterday's.
    import datetime as _dt

    crawler = TravelfreeCrawler()
    today_hit = "Gruda_16122026012035.csv"  # today 01:20:35, out of band
    yesterday = "Gruda_15122026014027.csv"  # yesterday fixed time

    def fake_probe(url: str) -> int:
        return 200 if (today_hit in url or yesterday in url) else 404

    monkeypatch.setattr(crawler, "_probe", fake_probe)
    found = crawler.find_store_csv("Gruda", _dt.date(2026, 12, 16))
    assert found is not None
    assert found[1] == today_hit


def test_find_store_csv_falls_back_to_yesterday_when_today_absent(monkeypatch):
    # Luna #664 r4/r5: with no file on the wanted date at all, the remembered
    # prior-day file is returned after the hour sweep finds nothing.
    import datetime as _dt

    crawler = TravelfreeCrawler()
    yesterday = "Gruda_15122026014027.csv"

    def fake_probe(url: str) -> int:
        return 200 if yesterday in url else 404

    monkeypatch.setattr(crawler, "_probe", fake_probe)
    found = crawler.find_store_csv("Gruda", _dt.date(2026, 12, 16))
    assert found is not None
    assert found[1] == yesterday


def test_find_store_csv_backscan_finds_drifted_prior_day(monkeypatch):
    # Luna #664 r7: a prior-day file published at a DRIFTED second (outside
    # the fixed time) must still be found — the backscan sweeps each prior
    # date over the observed band, newest-first.
    import datetime as _dt

    crawler = TravelfreeCrawler()
    drifted = "Gruda_15122026014235.csv"

    def fake_probe(url: str) -> int:
        return 200 if drifted in url else 404

    monkeypatch.setattr(crawler, "_probe", fake_probe)
    found = crawler.find_store_csv("Gruda", _dt.date(2026, 12, 16))
    assert found is not None
    assert found[1] == drifted


def test_find_store_csv_hour_sweep_catches_out_of_band_second(monkeypatch):
    # Luna #664 r3: with no band hit and no prior-day file, the full-hour
    # second sweep catches drift outside the observed band (e.g. 01:20:35).
    import datetime as _dt

    crawler = TravelfreeCrawler()
    hit = "Gruda_16122026012035.csv"

    def fake_probe(url: str) -> int:
        return 200 if hit in url else 404

    monkeypatch.setattr(crawler, "_probe", fake_probe)
    found = crawler.find_store_csv("Gruda", _dt.date(2026, 12, 16))
    assert found is not None
    assert found[1] == hit


def test_path_pattern_rejects_nested_and_mismatched():
    # Luna #664 r7: the robots override keys off PATH_PATTERN, so it must be
    # one filename segment with the store component matching the directory.
    from crawler.store.travelfree import TravelfreeCrawler

    pat = TravelfreeCrawler.PATH_PATTERN
    # Real published shapes match.
    assert pat.match("/modules/vtanchorprice/output/Gruda/Gruda_16122026014027.csv")
    assert pat.match(
        "/modules/vtanchorprice/output/Novi%20Varo%C5%A1/"
        "Novi%20Varo%C5%A1_16122026014235.csv"
    )
    # A nested path (extra "/") does NOT match -> not overridden.
    assert not pat.match("/modules/vtanchorprice/output/a/b/Gruda_16122026014027.csv")
    # A mismatched store name (dir vs filename) does NOT match.
    assert not pat.match(
        "/modules/vtanchorprice/output/Gruda/Vinjani_16122026014027.csv"
    )
    # Wrong digit count does not match.
    assert not pat.match("/modules/vtanchorprice/output/Gruda/Gruda_1612202601402.csv")


def test_robots_override_only_for_exact_csv_shape():
    # Luna #664 r6/r7: the robots bypass applies ONLY to the exact CSV path
    # shape; everything else under the prefix goes through the parser.
    from urllib.robotparser import RobotFileParser

    crawler = TravelfreeCrawler()
    parser = RobotFileParser()
    parser.parse(["User-agent: *", "Disallow: /modules/", "Allow: /"])
    crawler._robots["travelfree.hr"] = parser

    csv_url = (
        "https://travelfree.hr/modules/vtanchorprice/output/Gruda/"
        "Gruda_16122026014027.csv"
    )
    assert crawler._robots_allow(csv_url) is True
    # A nested path under the prefix is NOT the exact shape -> parser decides
    # (Disallow: /modules/ wins) -> False.
    nested = "https://travelfree.hr/modules/vtanchorprice/output/a/b/x.csv"
    assert crawler._robots_allow(nested) is False
    # A mismatched-store CSV is not the exact shape -> parser -> False.
    mismatch = (
        "https://travelfree.hr/modules/vtanchorprice/output/Gruda/"
        "Vinjani_16122026014027.csv"
    )
    assert crawler._robots_allow(mismatch) is False
