"""Tests for the Slavonija-Bošković adapter (crawler#651, mirrors hr#903).

Fixture: tests/fixtures/boskovic/sample.csv — the byte-for-byte PJ03
Vinkovci 2026-12-16 capture (header + all 4903 rows), recorded 2026-12-16
from https://slavonija-boskovic.hr/wp-content/uploads/cjenici/.
"""

import datetime

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.boskovic import BoskovicCrawler

SAMPLE = "tests/fixtures/boskovic/sample.csv"
PJ03 = (
    "https://slavonija-boskovic.hr/wp-content/uploads/cjenici/"
    "Cjenik_PJ03%20Vinkovci,Vinkovci,%20Kraji%C4%8Dka_VINKOVCI_20261126.CSV"
)


def index_html(links: list[str]) -> str:
    items = "\n".join(f'<li><a href="{u}">cjenik</a></li>' for u in links)
    return f"<html><body><ul>{items}</ul></body></html>"


def make_crawler(monkeypatch, index_text: str, csv_text: str, url: str = PJ03):
    crawler = BoskovicCrawler()
    fetched: list[str] = []

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        fetched.append(url)
        if url == BoskovicCrawler.INDEX_URL:
            return index_text
        assert url == url
        return csv_text

    monkeypatch.setattr(BoskovicCrawler, "fetch_text", fake_fetch)
    # robots.txt is checked by fetch_text in production; the fake bypasses
    # it, so stub the parser cache to "allow all".
    crawler._robots["slavonija-boskovic.hr"] = None
    return crawler, fetched


def test_parsed_fixture_full_capture():
    # The recorded measurement IS the fixture: all 4903 rows parse,
    # every row keeps a distinct product, and the last row is intact.
    crawler = BoskovicCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    assert len(items) == 4903
    ids = [i.product_id for i in items]
    assert len(set(ids)) == 4903
    last = items[-1]
    assert last.product == "CLIPSY MAX 70 g PILETINA"
    assert last.price is not None and last.price > 0


def test_field_mapping_and_prices():
    crawler = BoskovicCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    first = items[0]
    assert first.product == "KRUH KUKURUZNI MIJEŠANI 450g"
    assert first.product_id == "00018"
    assert first.unit == "KOM"
    assert float(first.unit_price) == pytest.approx(3.31)
    assert float(first.price) == pytest.approx(1.49)  # MPC_Cijena
    assert first.barcode == "boskovic:00018"  # invalid GTIN -> synthesized
    # MPC_Cijena is the retail price; Cijena_za_Jm the per-unit price;
    # Sidrena_cijena the NN 132/2026 anchor.
    assert float(first.anchor_price) == pytest.approx(1.49)


def test_valid_ean_preserved_and_chain_id_synthesized():
    # Measured: 4743/4903 rows carry a valid EAN in Barkod_robe; the
    # rest are chain codes / garbage -> boskovic:<sifra> (#416 pattern).
    crawler = BoskovicCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    ean = [i for i in items if i.barcode and not i.barcode.startswith("boskovic:")]
    synth = [i for i in items if i.barcode.startswith("boskovic:")]
    assert len(ean) == 4743
    assert len(synth) == 160
    # All valid barcodes are GTIN-8 or GTIN-12/13/14 digit strings.
    assert all(
        i.barcode.isdigit() and (len(i.barcode) == 8 or 12 <= len(i.barcode) <= 14)
        for i in ean
    )
    # Synthesized ids are boskovic:<sifra_proizvoda>.
    by_id = {i.product_id: i.barcode for i in synth}
    assert by_id["00018"] == "boskovic:00018"


def test_parse_store_from_file_name():
    crawler = BoskovicCrawler()
    store = crawler.parse_store_from_file_name(
        "Cjenik_PJ03 Vinkovci,Vinkovci, Krajička_VINKOVCI_20261126.CSV"
    )
    assert store is not None
    assert store.chain == "boskovic"
    assert store.store_id == "PJ03"
    assert store.city == "Vinkovci"
    assert store.store_type == "supermarket"
    assert store.name == "Slavonija-Bošković Vinkovci"
    assert crawler.parse_store_from_file_name("garbage.csv") is None


def test_index_picks_newest_on_or_before_per_store(monkeypatch):
    # Per-store recency varies; the newest file on-or-before the wanted
    # date wins per store, and future-dated files are skipped.
    newer = (
        "https://slavonija-boskovic.hr/wp-content/uploads/cjenici/"
        "Cjenik_PJ03%20Vinkovci,Vinkovci,%20Kraji%C4%8Dka_VINKOVCI_20261210.CSV"
    )
    older = (
        "https://slavonija-boskovic.hr/wp-content/uploads/cjenici/"
        "Cjenik_PJ03%20Vinkovci,Vinkovci,%20Kraji%C4%8Dka_VINKOVCI_20261120.CSV"
    )
    future = (
        "https://slavonija-boskovic.hr/wp-content/uploads/cjenici/"
        "Cjenik_PJ03%20Vinkovci,Vinkovci,%20Kraji%C4%8Dka_VINKOVCI_20261230.CSV"
    )
    other_store = (
        "https://slavonija-boskovic.hr/wp-content/uploads/cjenici/"
        "Cjenik_PJ04%20Babina%20Greda_BABINA%20GREDA_20261201.CSV"
    )
    crawler = BoskovicCrawler()
    entries = crawler.get_index_page(
        index_html([newer, older, future, other_store]), datetime.date(2026, 12, 15)
    )
    assert len(entries) == 2
    urls = [u for u, _ in entries]
    assert newer in urls
    assert other_store in urls
    assert older not in urls
    assert future not in urls


def test_index_rejects_encoded_and_offshape_links():
    crawler = BoskovicCrawler()
    # %2e%2e%2f traversal into the cjenici tree.
    traversal = (
        "https://slavonija-boskovic.hr/wp-content/uploads/cjenici/"
        "%2e%2e%2fcjenici/Cjenik_PJ01%20CERNA_CERNA_20261122.CSV"
    )
    # Right shape, wrong directory.
    wrongdir = (
        "https://slavonija-boskovic.hr/wp-content/uploads/other/"
        "Cjenik_PJ01%20CERNA_CERNA_20261122.CSV"
    )
    good = (
        "https://slavonija-boskovic.hr/wp-content/uploads/cjenici/"
        "Cjenik_PJ01%20CERNA_J.J.%20STROSSMAYERA%2023_CERNA_20261122.CSV"
    )
    entries = crawler.get_index_page(
        index_html([traversal, wrongdir, good]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (good, "Cjenik_PJ01 CERNA_J.J. STROSSMAYERA 23_CERNA_20261122.CSV")
    ]


def test_iter_stores_sets_provenance_and_store_metadata(monkeypatch):
    text = open(SAMPLE, encoding="utf-8").read()
    crawler = BoskovicCrawler()

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        if url == BoskovicCrawler.INDEX_URL:
            return index_html([PJ03])
        return text

    monkeypatch.setattr(BoskovicCrawler, "fetch_text", fake_fetch)
    crawler._robots["slavonija-boskovic.hr"] = None
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 15)))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "boskovic"
    assert store.store_id == "PJ03"
    assert store.store_type == "supermarket"
    assert store.city == "Vinkovci"
    assert len(store.items) == 4903
    item = store.items[0]
    assert item.source_file.endswith("VINKOVCI_20261126.CSV")
    assert item.source_url == PJ03
    assert item.published_date == datetime.date(2026, 11, 26)


def test_keep_row_drops_missing_or_nonpositive_price():
    crawler = BoskovicCrawler()
    assert crawler.keep_row({"MPC_Cijena": "3,31"}) is True
    assert crawler.keep_row({"MPC_Cijena": ""}) is False
    assert crawler.keep_row({"MPC_Cijena": "0,00"}) is False
    assert crawler.keep_row({"MPC_Cijena": "abc"}) is False


def test_redirect_guard_off_host_fails_closed():
    import httpx

    crawler = BoskovicCrawler()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "slavonija-boskovic.hr":
            return httpx.Response(
                302, headers={"location": "https://evil.example.com/x.csv"}
            )
        return httpx.Response(200, text="pwned")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(PJ03, encodings=["utf-8"])
    assert all("evil.example.com" not in u for u in seen)


def test_registered_everywhere():
    from crawler.crawl import CRAWLERS
    from crawler.cli.daily import EXPECTED
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert "boskovic" in CRAWLERS
    assert "boskovic" in EXPECTED
    assert CHAIN_CATEGORIES["boskovic"] == "grocery"
    assert CHAIN_DISPLAY_NAMES["boskovic"] == "Slavonija-Bošković"


def test_index_rejects_double_encoded_residual_escapes():
    # Luna FIX round 1 (PR #654): a double-encoded path (%252e%252e%252f)
    # decodes once to %2e%2e%2f, which still carries escapes; the residual
    # check rejects it before the decoded pattern can be fooled.
    crawler = BoskovicCrawler()
    double_encoded = (
        "https://slavonija-boskovic.hr/wp-content/uploads/cjenici/"
        "%252e%252e%252fcjenici/Cjenik_PJ01%2520CERNA_CERNA_20261122.CSV"
    )
    good = (
        "https://slavonija-boskovic.hr/wp-content/uploads/cjenici/"
        "Cjenik_PJ01%20CERNA_J.J.%20STROSSMAYERA%2023_CERNA_20261122.CSV"
    )
    entries = crawler.get_index_page(
        index_html([double_encoded, good]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (good, "Cjenik_PJ01 CERNA_J.J. STROSSMAYERA 23_CERNA_20261122.CSV")
    ]


def test_robots_fail_closed_on_non_404_status():
    # Luna FIX round 1 (PR #654): only an explicit 404 allows crawling;
    # a 401 (or any other non-404 error status) fails closed (disallow
    # all). 401 is used because 403 is a BLOCKED_STATUS that aborts the
    # whole crawler, while 401 reaches the robots HTTPStatusError branch.
    import httpx

    crawler = BoskovicCrawler()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(401)
        return httpx.Response(200, text="")

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    crawler._ensure_robots(BoskovicCrawler.INDEX_URL)
    parser = crawler._robots["slavonija-boskovic.hr"]
    assert parser is not None
    assert parser.can_fetch("*", "https://slavonija-boskovic.hr/anything") is False

    # And an explicit 404 allows all.
    crawler2 = BoskovicCrawler()

    def handler404(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(404)
        return httpx.Response(200, text="")

    crawler2.client = httpx.Client(transport=httpx.MockTransport(handler404))
    crawler2._ensure_robots(BoskovicCrawler.INDEX_URL)
    assert crawler2._robots["slavonija-boskovic.hr"] is None
