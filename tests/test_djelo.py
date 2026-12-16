"""Tests for the Djelo adapter (crawler#657, mirrors hr#916).

Fixture: tests/fixtures/djelo/sample.csv — the byte-for-byte Čista Velika
2026-12-08 capture (header + all 5203 rows), recorded 2026-12-16 from
https://cjenik.djelo.hr/.
"""

import datetime

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.djelo import DjeloCrawler

SAMPLE = "tests/fixtures/djelo/sample.csv"
CV = (
    "https://cjenik.djelo.hr/"
    "62613135937%23PRODAVAONICA%23%c4%8cISTA_VELIKA_1-3_22214_"
    "%c4%8cISTA_VELIKA%2302022%23ROBA%2326342%2320261208_0306.csv"
)


def index_html(links: list[str]) -> str:
    items = "\n".join(f'<li><a href="{u}">cjenik</a></li>' for u in links)
    return f"<html><body><ul>{items}</ul></body></html>"


def fname(
    oib: str, stype: str, place: str, sid: str, kind: str, fid: str, dt: str
) -> str:
    return f"{oib}%23{stype}%23{place}%23{sid}%23{kind}%23{fid}%23{dt}.csv"


def test_parsed_fixture_full_capture():
    # The recorded measurement IS the fixture: all 5203 rows parse, every
    # row keeps a distinct product, and the last row is intact.
    crawler = DjeloCrawler()
    text = open(SAMPLE, encoding="utf-8-sig").read()
    items = crawler.parse_csv(text, delimiter=";")
    assert len(items) == 5203
    ids = [i.product_id for i in items]
    assert len(set(ids)) == 5203
    last = items[-1]
    assert last.product == "KREM ŠTAPIĆ BIJELI LJEŠNJAK 200 g LASTA"
    assert last.product_id == "044376"
    assert last.price is not None and last.price > 0


def test_field_mapping_and_prices():
    crawler = DjeloCrawler()
    text = open(SAMPLE, encoding="utf-8-sig").read()
    items = crawler.parse_csv(text, delimiter=";")
    first = items[0]
    assert first.product == "STORY"
    assert first.product_id == "010003"
    assert first.unit == "KOMAD"
    assert first.quantity == "1 kom"
    assert float(first.price) == pytest.approx(3.99)  # MP cijena
    assert float(first.unit_price) == pytest.approx(3.99)  # Cijena za jedinicu mj.
    assert float(first.anchor_price) == pytest.approx(3.99)  # Bazna cijena
    assert first.barcode == "9771333258604"  # valid EAN preserved
    assert first.special_sale_type == "Ne"  # Akcija recorded as published


def test_valid_ean_preserved_and_chain_id_synthesized():
    # Measured: 4617/5203 rows carry a checksum-valid GTIN in Barkod; the
    # rest are empty/garbage -> djelo:<sifra> (#416 pattern).
    crawler = DjeloCrawler()
    text = open(SAMPLE, encoding="utf-8-sig").read()
    items = crawler.parse_csv(text, delimiter=";")
    ean = [i for i in items if i.barcode and not i.barcode.startswith("djelo:")]
    synth = [i for i in items if i.barcode.startswith("djelo:")]
    assert len(ean) == 4617
    assert len(synth) == 586
    # All valid barcodes are GTIN-8/12/13/14 digit strings.
    assert all(i.barcode.isdigit() and len(i.barcode) in (8, 12, 13, 14) for i in ean)
    # Synthesized ids are djelo:<sifra_artikla>.
    for i in synth[:5]:
        assert i.barcode == f"djelo:{i.product_id}"


def test_parse_store_from_file_name():
    crawler = DjeloCrawler()
    store = crawler.parse_store_from_file_name(
        "62613135937#PRODAVAONICA#ČISTA_VELIKA_1-3_22214_ČISTA_VELIKA#02022#ROBA#26342#20261208_0306.csv"
    )
    assert store is not None
    assert store.chain == "djelo"
    assert store.store_id == "02022"
    assert store.city == "Čista Velika"
    assert store.zipcode == "22214"
    assert store.street_address == "ČISTA VELIKA 1-3"
    assert store.store_type == "supermarket"
    assert store.name == "Djelo Čista Velika"
    assert crawler.parse_store_from_file_name("garbage.csv") is None


def test_index_picks_newest_on_or_before_per_store(monkeypatch):
    # Per-store recency varies; the newest file on-or-before the wanted date
    # wins per (OIB, store id), future-dated files are skipped, USLUGA is
    # skipped, and a different store is kept independently.
    newer = CV  # 02022 @ 20261208
    older = fname(
        "62613135937",
        "PRODAVAONICA",
        "BETINA_10_22212_BETINA",
        "02010",
        "ROBA",
        "26300",
        "20261201_0306",
    )
    older_url = "https://cjenik.djelo.hr/" + older
    future = fname(
        "62613135937",
        "PRODAVAONICA",
        "TISNO_5_22212_TISNO",
        "02030",
        "ROBA",
        "26350",
        "20261230_0306",
    )
    future_url = "https://cjenik.djelo.hr/" + future
    usluga = fname(
        "62613135937",
        "PRODAVAONICA",
        "TISNO_5_22212_TISNO",
        "02030",
        "USLUGA",
        "26351",
        "20261210_0306",
    )
    usluga_url = "https://cjenik.djelo.hr/" + usluga
    crawler = DjeloCrawler()
    entries = crawler.get_index_page(
        index_html([newer, older_url, future_url, usluga_url]),
        datetime.date(2026, 12, 15),
    )
    urls = [u for u, _ in entries]
    assert newer in urls
    assert older_url in urls
    assert future_url not in urls
    assert usluga_url not in urls


def test_index_rejects_residual_and_offshape_links():
    crawler = DjeloCrawler()
    # Double-encoded: %2523 decodes once to %23, still escaped -> rejected.
    double = fname(
        "62613135937",
        "PRODAVAONICA",
        "BETINA_10_22212_BETINA",
        "02010",
        "ROBA",
        "26300",
        "20261201_0306",
    ).replace("%23", "%2523")
    double_url = "https://cjenik.djelo.hr/" + double
    # Right shape, wrong directory.
    wrongdir = "https://cjenik.djelo.hr/other/" + fname(
        "62613135937",
        "PRODAVAONICA",
        "BETINA_10_22212_BETINA",
        "02010",
        "ROBA",
        "26300",
        "20261201_0306",
    )
    good_url = "https://cjenik.djelo.hr/" + fname(
        "62613135937",
        "PRODAVAONICA",
        "BETINA_10_22212_BETINA",
        "02010",
        "ROBA",
        "26300",
        "20261201_0306",
    )
    entries = crawler.get_index_page(
        index_html([double_url, wrongdir, good_url]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (
            good_url,
            "62613135937#PRODAVAONICA#BETINA_10_22212_BETINA#02010#ROBA#26300#20261201_0306.csv",
        )
    ]


def test_iter_stores_sets_provenance_and_store_metadata(monkeypatch):
    text = open(SAMPLE, encoding="utf-8-sig").read()
    crawler = DjeloCrawler()

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        if url == DjeloCrawler.INDEX_URL:
            return index_html([CV])
        return text

    monkeypatch.setattr(DjeloCrawler, "fetch_text", fake_fetch)
    crawler._robots["cjenik.djelo.hr"] = None
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 15)))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "djelo"
    assert store.store_id == "02022"
    assert store.store_type == "supermarket"
    assert store.city == "Čista Velika"
    assert len(store.items) == 5203
    item = store.items[0]
    assert item.source_file.endswith("20261208_0306.csv")
    assert item.source_url == CV
    assert item.published_date == datetime.date(2026, 12, 8)


def test_keep_row_drops_missing_or_nonpositive_price():
    crawler = DjeloCrawler()
    assert crawler.keep_row({"MP cijena": "3,99"}) is True
    assert crawler.keep_row({"MP cijena": ""}) is False
    assert crawler.keep_row({"MP cijena": "0,00"}) is False
    assert crawler.keep_row({"MP cijena": "abc"}) is False


def test_redirect_guard_off_host_fails_closed():
    import httpx

    crawler = DjeloCrawler()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "cjenik.djelo.hr":
            return httpx.Response(
                302, headers={"location": "https://evil.example.com/x.csv"}
            )
        return httpx.Response(200, text="pwned")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(CV, encodings=["utf-8-sig"])
    assert all("evil.example.com" not in u for u in seen)


def test_robots_fail_closed_on_non_404_status():
    # Only an explicit 404 allows crawling; a 401 fails closed (disallow all).
    # 401 is used because 403 is a BLOCKED_STATUS that aborts the crawler.
    import httpx

    crawler = DjeloCrawler()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(401)
        return httpx.Response(200, text="")

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    crawler._ensure_robots(DjeloCrawler.INDEX_URL)
    parser = crawler._robots["cjenik.djelo.hr"]
    assert parser is not None
    assert parser.can_fetch("*", "https://cjenik.djelo.hr/anything") is False

    crawler2 = DjeloCrawler()

    def handler404(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(404)
        return httpx.Response(200, text="")

    crawler2.client = httpx.Client(transport=httpx.MockTransport(handler404))
    crawler2._ensure_robots(DjeloCrawler.INDEX_URL)
    assert crawler2._robots["cjenik.djelo.hr"] is None


def test_registered_everywhere():
    from crawler.crawl import CRAWLERS
    from crawler.cli.daily import EXPECTED
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert "djelo" in CRAWLERS
    assert "djelo" in EXPECTED
    assert CHAIN_CATEGORIES["djelo"] == "grocery"
    assert CHAIN_DISPLAY_NAMES["djelo"] == "Djelo"


def test_index_pins_chain_oib():
    # Luna FIX round 1 (PR #658): another entity's files on the shared
    # cjenik host are not imported under this chain.
    crawler = DjeloCrawler()
    foreign = fname(
        "32497003047",
        "PRODAVAONICA",
        "VODICE_5_22211_VODICE",
        "02010",
        "ROBA",
        "26300",
        "20261208_0306",
    )
    foreign_url = "https://cjenik.djelo.hr/" + foreign
    own = fname(
        "62613135937",
        "PRODAVAONICA",
        "BETINA_10_22212_BETINA",
        "02010",
        "ROBA",
        "26300",
        "20261208_0306",
    )
    own_url = "https://cjenik.djelo.hr/" + own
    entries = crawler.get_index_page(
        index_html([foreign_url, own_url]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (
            own_url,
            "62613135937#PRODAVAONICA#BETINA_10_22212_BETINA#02010#ROBA#26300#20261208_0306.csv",
        )
    ]


def test_index_tiebreaks_same_day_by_timestamp():
    # Luna FIX round 1 (PR #658): two files for one store on the same day —
    # the newest timestamp wins, not the first index link.
    crawler = DjeloCrawler()
    early = fname(
        "62613135937",
        "PRODAVAONICA",
        "BETINA_10_22212_BETINA",
        "02010",
        "ROBA",
        "26300",
        "20261208_0306",
    )
    late = fname(
        "62613135937",
        "PRODAVAONICA",
        "BETINA_10_22212_BETINA",
        "02010",
        "ROBA",
        "26301",
        "20261208_1430",
    )
    early_url = "https://cjenik.djelo.hr/" + early
    late_url = "https://cjenik.djelo.hr/" + late
    # Late link listed FIRST: the timestamp tie-break must still pick late.
    entries = crawler.get_index_page(
        index_html([late_url, early_url]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (
            late_url,
            "62613135937#PRODAVAONICA#BETINA_10_22212_BETINA#02010#ROBA#26301#20261208_1430.csv",
        )
    ]
