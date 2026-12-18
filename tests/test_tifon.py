"""Tests for the Tifon adapter (bureksirovic-web/necesrazbojnice-crawler#685,
mirrors hr#906, coverage sweep #884).

Fixture: tests/fixtures/tifon/sample.csv — the byte-for-byte Banići-Slano
station capture (1279 rows, UTF-8 BOM, CRLF, ";" delimited, COMMA decimals),
recorded 2026-12-17 from
https://tifon.hr/hr/vozite-se-s-nama/popis-maloprodajnih-cijena/ via the
adapter's own guarded fetch (robots checked first, 2 s politeness delay).
"""

import datetime
from decimal import Decimal
from urllib.parse import urlsplit

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.tifon import TifonCrawler

SAMPLE = "tests/fixtures/tifon/sample.csv"
INDEX = "https://tifon.hr/hr/vozite-se-s-nama/popis-maloprodajnih-cijena/"
GT = (
    "https://tifon.hr/images/tifon/price-lists/20261217/products/"
    "benzinska-postaja-banici-slano-054t-000-17-12-2026-0600.csv"
)


def index_html(links: list[str]) -> str:
    items = "\n".join(f'<li><a href="{u}">csv</a></li>' for u in links)
    return f"<html><body><ul>{items}</ul></body></html>"


def fname(slug: str, code: str, sub: str, dt: str, tm: str) -> str:
    return f"benzinska-postaja-{slug}-{code}-{sub}-{dt}-{tm}.csv"


def url_for(name: str, folder: str = "20261217") -> str:
    # The published hrefs are root-relative ("/images/...").
    return f"https://tifon.hr/images/tifon/price-lists/{folder}/products/" + name


def test_parsed_fixture_full_capture():
    # The recorded measurement IS the fixture: all 1279 rows parse, every
    # row keeps a distinct product, and the last row is intact.
    crawler = TifonCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    assert len(items) == 1279
    ids = [i.product_id for i in items]
    assert len(set(ids)) == 1279
    last = items[-1]
    assert last.product == "IGR. TINY PURSE CLUB MINI TORBICA SORT"
    assert last.product_id == "29367"
    assert last.price is not None and last.price > 0


def test_field_mapping_and_prices():
    crawler = TifonCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    first = items[0]
    assert first.product == "ŽVAK -OA- ORBIT PEPER.DRAŽ.14 g"
    assert first.product_id == "100"
    assert first.brand == "ORBIT"
    assert first.unit == "KG"
    # COMMA decimals, exact.
    assert first.price == Decimal("1.39")  # Maloprodajna cijena
    assert first.unit_price == Decimal("99.29")  # Cijena za jedinicu
    assert first.anchor_price == Decimal("1.39")  # Bazna cijena
    assert first.barcode == "50173204"  # valid GTIN preserved as-is
    assert first.special_sale_type == "NE"  # as published
    assert first.available is True  # dostupnost (dostupan ili nedostupan)
    last = items[-1]
    assert last.barcode == "4895247405161"  # valid EAN preserved


def test_valid_gtin_preserved_and_chain_id_synthesized():
    # Measured: 1271/1279 rows carry a checksum-valid GTIN in
    # "Barkod (ako ima)"; the rest are empty/invalid -> tifon:<šifra>
    # (#416 pattern, USE_CHAIN_ID_FOR_INVALID_GTIN).
    crawler = TifonCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    ean = [i for i in items if i.barcode and not i.barcode.startswith("tifon:")]
    synth = [i for i in items if i.barcode.startswith("tifon:")]
    assert len(ean) == 1271
    assert len(synth) == 8
    # All valid barcodes are GTIN-8/12/13/14 digit strings.
    assert all(i.barcode.isdigit() and len(i.barcode) in (8, 12, 13, 14) for i in ean)
    # Synthesized ids are tifon:<šifra>.
    for i in synth[:5]:
        assert i.barcode == f"tifon:{i.product_id}"


def test_invalid_barcode_yields_chain_id():
    # A row whose "Barkod (ako ima)" is NOT a valid GTIN (here a 7-digit
    # chain code, outside the GTIN lengths) must be synthesized to
    # tifon:<šifra> through USE_CHAIN_ID_FOR_INVALID_GTIN applied during
    # row parsing — not kept verbatim as an invalid barcode, and not dropped.
    crawler = TifonCrawler()
    header = (
        "Naziv proizvoda;Šifra;Marka;Neto količina;Jedinica mjere;"
        "Cijena za jedinicu mjere (ako je primjenjivo);Maloprodajna cijena;"
        "Poseban oblik prodaje (DA / NE);Naziv posebnog oblika prodaje;"
        "Bazna cijena;Barkod (ako ima);Dostupnost (dostupan ili nedostupan)"
    )
    row = "Test artikl;777;TEST;1;KOM;1,00;2,50;NE;;2,50;1234567;dostupan"
    items = crawler.parse_csv(header + "\n" + row, delimiter=";")
    assert len(items) == 1
    item = items[0]
    assert item.product_id == "777"
    # The invalid 7-digit barkod is cleared and the chain id synthesized.
    assert item.barcode == "tifon:777"


def test_parse_store_from_file_name():
    crawler = TifonCrawler()
    store = crawler.parse_store_from_file_name(
        "benzinska-postaja-banici-slano-054t-000-17-12-2026-0600.csv"
    )
    assert store is not None
    assert store.chain == "tifon"
    assert store.store_id == "054t-000"
    assert store.city == "Slano"
    assert store.street_address == "banici"
    assert store.store_type == "store"
    assert store.name == "Tifon Slano"
    assert store.lat is None and store.lon is None
    assert crawler.parse_store_from_file_name("garbage.csv") is None


def test_index_picks_newest_on_or_before_per_store():
    # The newest file on-or-before the wanted date wins per store,
    # future-dated files are skipped.
    newer = GT  # 054t-000 @ 17-12-2026 0600
    older = url_for(
        fname("banici-slano", "054t", "000", "10-12-2026", "0600"),
        folder="20261210",
    )
    other = url_for(
        fname("andrije-kacica", "051t", "000", "10-12-2026", "0600"),
        folder="20261210",
    )
    future = url_for(
        fname("banici-slano", "054t", "000", "30-12-2026", "0600"),
        folder="20261230",
    )
    crawler = TifonCrawler()
    entries = crawler.get_index_page(
        index_html([newer, older, other, future]), datetime.date(2026, 12, 17)
    )
    urls = [u for u, _ in entries]
    assert newer in urls
    assert older not in urls
    assert other in urls
    assert future not in urls
    assert len(entries) == 2


def test_index_tiebreaks_same_day_by_time():
    # Two files for one store on the same day — the newest time wins,
    # not the first index link.
    early = url_for(fname("banici-slano", "054t", "000", "17-12-2026", "0400"))
    late = url_for(fname("banici-slano", "054t", "000", "17-12-2026", "0600"))
    # Late link listed FIRST: the time tie-break must still pick late.
    entries = TifonCrawler().get_index_page(
        index_html([late, early]), datetime.date(2026, 12, 17)
    )
    assert entries == [
        (
            late,
            "benzinska-postaja-banici-slano-054t-000-17-12-2026-0600.csv",
        )
    ]


def test_index_rejects_residual_and_offshape_links():
    crawler = TifonCrawler()
    # Double-encoded: %255f decodes once to %5f, still escaped -> rejected.
    double = url_for(fname("banici%255sslano", "054t", "000", "17-12-2026", "0600"))
    # Right shape, wrong directory.
    wrongdir = "https://tifon.hr/images/tifon/other/" + fname(
        "banici-slano", "054t", "000", "17-12-2026", "0600"
    )
    good = GT
    entries = crawler.get_index_page(
        index_html([double, wrongdir, good]), datetime.date(2026, 12, 17)
    )
    assert entries == [
        (
            good,
            "benzinska-postaja-banici-slano-054t-000-17-12-2026-0600.csv",
        )
    ]


def test_index_rejects_foreign_host_with_matching_path():
    # A scheme-relative foreign-host link whose path matches the published
    # shape is refused by the host check before selection.
    crawler = TifonCrawler()
    foreign = "//evil.example.com/images/tifon/price-lists/20261217/products/" + fname(
        "banici-slano", "054t", "000", "17-12-2026", "0600"
    )
    own = GT
    entries = crawler.get_index_page(
        index_html([foreign, own]), datetime.date(2026, 12, 17)
    )
    assert entries == [
        (
            own,
            "benzinska-postaja-banici-slano-054t-000-17-12-2026-0600.csv",
        )
    ]


def test_index_rejects_traversal_and_encoded_dot_segments():
    name = fname("banici-slano", "054t", "000", "17-12-2026", "0600")
    good = url_for(name)
    traversal = (
        "https://tifon.hr/images/tifon/price-lists/20261217/products/../products/"
        + name
    )
    encoded = (
        "https://tifon.hr/images/tifon/price-lists/20261217/products/"
        "%2e%2e/products/" + name
    )
    double_encoded = (
        "https://tifon.hr/images/tifon/price-lists/20261217/products/"
        "%252e%252e/products/" + name
    )
    entries = TifonCrawler().get_index_page(
        index_html([traversal, encoded, double_encoded, good]),
        datetime.date(2026, 12, 17),
    )
    assert entries == [(good, name)]


def test_index_rejects_normalized_dot_segments_and_url_suffixes():
    name = fname("banici-slano", "054t", "000", "17-12-2026", "0600")
    good = url_for(name)
    dot = "https://tifon.hr/images/tifon/price-lists/20261217/products/./" + name
    root_dot = "/images/tifon/price-lists/20261217/products/./" + name
    encoded_dot = (
        "https://tifon.hr/images/tifon/price-lists/20261217/products/%2e/" + name
    )
    encoded_separator = (
        "https://tifon.hr/images/tifon/price-lists/20261217/products%2F" + name
    )
    entries = TifonCrawler().get_index_page(
        index_html(
            [
                dot,
                root_dot,
                encoded_dot,
                encoded_separator,
                good + "%0A",
                good + "\n",
                good + " ",
                good + "?download=1",
                good + "#fragment",
                good,
            ]
        ),
        datetime.date(2026, 12, 17),
    )
    assert entries == [(good, name)]


def test_index_rejects_invalid_or_mismatched_folder_dates():
    name = fname("banici-slano", "054t", "000", "17-12-2026", "0600")
    good = url_for(name)
    entries = TifonCrawler().get_index_page(
        index_html(
            [
                url_for(name, folder="99999999"),
                url_for(name, folder="20261230"),
                url_for(name, folder="20261216"),
                good,
            ]
        ),
        datetime.date(2026, 12, 17),
    )
    assert entries == [(good, name)]


def test_empty_index_blocks(monkeypatch):
    # An index with no usable price-list links is a blocked chain, not a
    # silently empty crawl.
    crawler = TifonCrawler()

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        return index_html([])

    monkeypatch.setattr(TifonCrawler, "fetch_text", fake_fetch)
    crawler._robots["tifon.hr"] = None
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 17)))


def test_iter_stores_sets_provenance_and_store_metadata(monkeypatch):
    text = open(SAMPLE, encoding="utf-8").read()
    crawler = TifonCrawler()

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        if url == TifonCrawler.INDEX_URL:
            return index_html([GT])
        return text

    monkeypatch.setattr(TifonCrawler, "fetch_text", fake_fetch)
    crawler._robots["tifon.hr"] = None
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 17)))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "tifon"
    assert store.store_id == "054t-000"
    assert store.store_type == "store"
    assert store.city == "Slano"
    assert len(store.items) == 1279
    item = store.items[0]
    assert item.source_file == (
        "benzinska-postaja-banici-slano-054t-000-17-12-2026-0600.csv"
    )
    assert item.source_url == GT
    assert item.published_date == datetime.date(2026, 12, 17)


def test_keep_row_drops_missing_or_nonpositive_price():
    crawler = TifonCrawler()
    assert crawler.keep_row({"Maloprodajna cijena": "1,39"}) is True
    assert crawler.keep_row({"Maloprodajna cijena": ""}) is False
    assert crawler.keep_row({"Maloprodajna cijena": "0,00"}) is False
    assert crawler.keep_row({"Maloprodajna cijena": "abc"}) is False


def test_redirect_guard_off_host_fails_closed():
    import httpx

    crawler = TifonCrawler()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == urlsplit(GT).path:
            return httpx.Response(
                302, headers={"location": "https://evil.example.com/x.csv"}
            )
        return httpx.Response(200, text="pwned")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(GT, encodings=["utf-8"])
    assert all("evil.example.com" not in u for u in seen)


@pytest.mark.parametrize(
    "location",
    [
        "/private/secret.csv",
        "/robots.txt",
        "/images/tifon/price-lists/20261217/products%2F"
        "benzinska-postaja-banici-slano-054t-000-17-12-2026-0600.csv",
        "/images/tifon/price-lists/20261217/products/./"
        "benzinska-postaja-banici-slano-054t-000-17-12-2026-0600.csv",
    ],
)
def test_redirect_rejects_offshape_and_dot_segment_targets(location):
    import httpx

    crawler = TifonCrawler()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == urlsplit(TifonCrawler.INDEX_URL).path:
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, text="target must not be fetched")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(TifonCrawler.INDEX_URL, encodings=["utf-8"], attempts=1)
    assert len(seen) == 2  # robots.txt and the index; no redirect target


def test_redirect_rechecks_robots_before_target_request():
    import httpx

    crawler = TifonCrawler()
    seen: list[str] = []
    start = TifonCrawler.INDEX_URL.rstrip("/")
    target = TifonCrawler.INDEX_URL
    robots = f"User-agent: *\nDisallow: {urlsplit(target).path}\n"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=robots)
        if request.url.path == urlsplit(start).path:
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, text="target must not be fetched")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(start, encodings=["utf-8"], attempts=1)
    assert target not in seen


def test_same_host_exact_redirect_is_followed():
    import httpx

    crawler = TifonCrawler()
    seen: list[str] = []
    start = TifonCrawler.INDEX_URL.rstrip("/")
    target = TifonCrawler.INDEX_URL

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == urlsplit(start).path:
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, text="index text")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    assert crawler.fetch_text(start, encodings=["utf-8"], attempts=1) == "index text"
    assert seen[-1] == target


@pytest.mark.parametrize(
    "location",
    [
        url_for(fname("andrije-kacica", "051t", "000", "17-12-2026", "0600")),
        url_for(
            fname("banici-slano", "054t", "000", "10-12-2026", "0600"),
            folder="20261210",
        ),
        "https://www.tifon.hr" + urlsplit(GT).path,
    ],
)
def test_redirect_cannot_change_resource_identity(location):
    import httpx

    crawler = TifonCrawler()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == urlsplit(GT).path:
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, text="wrong resource must not be fetched")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(GT, encodings=["utf-8"], attempts=1)
    assert len(seen) == 2  # robots.txt and the original CSV only


def test_redirect_loop_detection_uses_canonical_resource():
    import httpx

    crawler = TifonCrawler()
    crawler.REQUEST_DELAY = 0
    seen: list[str] = []
    location = "https://TIFON.HR" + urlsplit(GT).path

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if len(seen) == 2:
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, text="canonical loop target must not be fetched")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(GT, encodings=["utf-8"], attempts=1)
    assert len(seen) == 2  # no request to the case/port variant


def test_fetch_rejects_encoded_separator_before_robots():
    import httpx

    crawler = TifonCrawler()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text="must not be fetched")

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    crawler._install_redirect_guard(crawler.client)
    encoded = "https://tifon.hr/images/tifon/price-lists/20261217/products%2F" + fname(
        "banici-slano", "054t", "000", "17-12-2026", "0600"
    )
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(encoded, encodings=["utf-8"], attempts=1)
    assert seen == []


def test_production_init_installs_redirect_guard():
    import httpx

    crawler = TifonCrawler()
    hooks = crawler.client.event_hooks["request"]
    assert hooks
    with pytest.raises(CrawlerBlocked):
        hooks[-1](httpx.Request("GET", "https://evil.example.com/x.csv"))


def test_robots_fail_closed_on_non_404_status():
    # Only an explicit 404 allows crawling; a 401 fails closed (disallow
    # all). 401 is used because 403 is a BLOCKED_STATUS that aborts the
    # whole crawler before the robots branch.
    import httpx

    crawler = TifonCrawler()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(401)
        return httpx.Response(200, text="")

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    crawler._ensure_robots(TifonCrawler.INDEX_URL)
    parser = crawler._robots["tifon.hr"]
    assert parser is not None
    assert parser.can_fetch("*", "https://tifon.hr/anything") is False

    crawler2 = TifonCrawler()

    def handler404(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(404)
        return httpx.Response(200, text="")

    crawler2.client = httpx.Client(transport=httpx.MockTransport(handler404))
    crawler2._ensure_robots(TifonCrawler.INDEX_URL)
    assert crawler2._robots["tifon.hr"] is None


def test_registered_everywhere():
    from crawler.crawl import CRAWLERS
    from crawler.cli.daily import EXPECTED
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert "tifon" in CRAWLERS
    assert "tifon" in EXPECTED
    assert EXPECTED["tifon"] == (1, 1279, 1279)
    assert CHAIN_CATEGORIES["tifon"] == "other"
    assert CHAIN_DISPLAY_NAMES["tifon"] == "Tifon"


def test_fixture_byte_integrity():
    # The fixture IS the recorded capture — pin its sha256 so any drift
    # from the byte-for-byte capture fails.
    import hashlib

    digest = hashlib.sha256(open(SAMPLE, "rb").read()).hexdigest()
    assert digest == "47068f4abec11f69934b1f241ef0f2208066a09019ca74dfba791d7e1cbc2e6a"
