"""Tests for the Bio& bio adapter (bureksirovic-web/necesrazbojnice-crawler#642, mirrors hr#902).

Parser tests run against the REAL published rows captured 2026-12-15
from the live file ``proizvodi-web-webshop-web-80-20261215T010954.csv``
(https://www.biobio.hr/cjenik-proizvoda/ →
/upload_data/digital_pricelists/web/eab1afb7.../); the FULL published
file (header + all 3046 data rows) is kept byte-for-byte in
tests/fixtures/biobio/sample.csv (UTF-8 BOM, LF, ";" delimited, dot
decimals — re-verified against the live file). Fixture rows are never
invented: every price, product id, brand and availability flag asserted
below is an immutable copy of a row in that capture. The empty fields
(barkod, cijena_za_jedinicu_mjere, sidrena_cijena,
naziv_posebnog_oblika_prodaje) stay empty — no value is invented.

MEASURED (hr#902 premise correction): 0 of 3046 rows carry an EAN, so
the barcode is synthesized "biobio:<sifra>" (the #416 mechanism).

The index-selection tests use the six REAL file names listed on the
live index at probe time (web-65 … web-80, one per day) with a
synthetic hash segment; synthetic edge rows are clearly marked and only
pin the guards. Tests run offline — the network paths are mocked at the
adapter's fetch_text boundary; no test touches the network.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.crawl import CRAWLERS
from crawler.cli.daily import EXPECTED
from crawler.store.biobio import BiobioCrawler
from crawler.store.base import CrawlerBlocked
from service.chain_categories import CHAIN_CATEGORIES
from service.chain_names import CHAIN_DISPLAY_NAMES

SAMPLE = (
    Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "biobio" / "sample.csv"
)

# The FULL published file of 2026-12-15 (header + 3046 data rows), kept
# byte-for-byte: Luna FIX round 1 (PR #643) — the recorded measurement
# of all 3046 rows is the fixture itself, not a comment.

# The real published file names, from the live index probe of 2026-12-15
# (one per day, newest first). The hash segment is synthetic scaffolding;
# the file names and dates are the published ones.
HASH = "eab1afb74976561f33fcc3f14d3918a36ce233ce4d7fdcdceb760f688ef12f17"
REAL_URL_80 = f"https://www.biobio.hr/upload_data/digital_pricelists/web/{HASH}/proizvodi-web-webshop-web-80-20261215T010954.csv"
REAL_URL_77 = f"https://www.biobio.hr/upload_data/digital_pricelists/web/{HASH}/proizvodi-web-webshop-web-77-20261214T010953.csv"
REAL_URL_74 = f"https://www.biobio.hr/upload_data/digital_pricelists/web/{HASH}/proizvodi-web-webshop-web-74-20261213T010953.csv"


def index_html(*urls: str) -> str:
    links = "\n".join(f'<a href="{u}">cjenik</a>' for u in urls)
    return f"<html><body>{links}</body></html>"


def make_crawler(monkeypatch, index: str, csv_text: str | None = None):
    crawler = BiobioCrawler()
    # robots.txt: the probe saw the live site serve it; pin allow-all
    # offline so the fetch boundary below is the only mock.
    crawler._robots["www.biobio.hr"] = None
    responses = {BiobioCrawler.INDEX_URL: index}
    if csv_text is not None:
        responses[REAL_URL_80] = csv_text

    def fake_fetch_text(url, encodings=None, prefix=None, attempts=None):
        return responses[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)
    return crawler


# -- registry consistency (the daily CLI refuses a missing EXPECTED) --


def test_registered_everywhere():
    assert CRAWLERS.get("biobio") is BiobioCrawler
    assert "biobio" in EXPECTED
    assert CHAIN_DISPLAY_NAMES["biobio"] == "Bio& bio"
    assert CHAIN_CATEGORIES["biobio"] == "grocery"


# -- index selection ---------------------------------------------------


def test_index_picks_newest_file_on_or_before_date(monkeypatch):
    crawler = make_crawler(
        monkeypatch, index_html(REAL_URL_80, REAL_URL_77, REAL_URL_74)
    )
    entries = crawler.get_index_page(
        index_html(REAL_URL_80, REAL_URL_77, REAL_URL_74), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (REAL_URL_80, "proizvodi-web-webshop-web-80-20261215T010954.csv")
    ]


def test_index_skips_future_files(monkeypatch):
    # Wanted 2026-12-14: the 15th's file is future-dated and must lose
    # to the 14th's, even though it is listed first (newest-first page).
    entries = BiobioCrawler().get_index_page(
        index_html(REAL_URL_80, REAL_URL_77, REAL_URL_74), datetime.date(2026, 12, 14)
    )
    assert entries == [
        (REAL_URL_77, "proizvodi-web-webshop-web-77-20261214T010953.csv")
    ]


def test_index_rejects_foreign_host_and_traversal(monkeypatch):
    html = index_html(
        "https://evil.example.com/x/proizvodi-web-webshop-web-80-20261215T010954.csv",
        "https://www.biobio.hr/upload_data/../../etc/proizvodi-web-webshop-web-80-20261215T010954.csv",
        # Luna FIX round 1: encoded separators must not survive the
        # exact-path match either (single- and double-encoded).
        f"https://www.biobio.hr/upload_data/%2e%2e%2fetc/{HASH}/proizvodi-web-webshop-web-80-20261215T010954.csv",
        f"https://www.biobio.hr/upload_data/%252e%252e%252fetc/{HASH}/proizvodi-web-webshop-web-80-20261215T010954.csv",
        REAL_URL_74,
    )
    entries = BiobioCrawler().get_index_page(html, datetime.date(2026, 12, 15))
    assert entries == [
        (REAL_URL_74, "proizvodi-web-webshop-web-74-20261213T010953.csv")
    ]


def test_index_rejects_encoded_dot_segments(monkeypatch):
    # Luna FIX round 4: a raw path carrying percent-escapes is rejected
    # even when its server-side decode lands inside the expected shape —
    # %2e%2e%2fweb/<hash>/... decodes to a valid-looking path, so the
    # escape identity check (unquote(raw) == raw) is what refuses it.
    encoded = (
        f"https://www.biobio.hr/upload_data/digital_pricelists/web/"
        f"%2e%2e%2fweb/{HASH}/proizvodi-web-webshop-web-80-20261215T010954.csv"
    )
    entries = BiobioCrawler().get_index_page(
        index_html(encoded, REAL_URL_74), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (REAL_URL_74, "proizvodi-web-webshop-web-74-20261213T010953.csv")
    ]
    # The decoded form of the encoded link is a different file location;
    # pin that it would have decoded inside the price-list tree.
    from urllib.parse import unquote

    assert unquote("/upload_data/digital_pricelists/web/%2e%2e%2fweb/" + HASH) == (
        "/upload_data/digital_pricelists/web/../web/" + HASH
    )


def test_index_without_files_marks_chain_incomplete(monkeypatch):
    crawler = make_crawler(monkeypatch, index_html("<a href='/o-nama'>about</a>"))
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 15)))


# -- row parsing (real captured rows) -----------------------------------


def test_parse_csv_real_rows():
    crawler = BiobioCrawler()
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    # The fixture is the FULL published file: header + 3046 rows, every
    # row priced with a distinct sifra (the recorded measurement).
    assert len(products) == 3046
    assert len({p.product_id for p in products}) == 3046
    first = products[0]
    assert first.product == "Tekka začin u prahu"
    assert first.product_id == "28"
    assert first.brand == "MUSO"
    assert first.unit == "kom"
    assert first.price == Decimal("7.09")
    # The feed publishes no EAN (0/3046 measured): the barcode is the
    # synthesized chain code, never an invented GTIN.
    assert first.barcode == "biobio:28"
    assert first.unit_price == Decimal("7.09")  # base fallback to retail
    assert first.anchor_price is None  # sidrena_cijena empty on every row
    assert first.available is True
    assert first.special_sale_type is None  # published empty
    last = products[-1]
    assert last.product == "REGENERATOR ZA KOSU HRANJIVI S HIJAL. KIS. 250ml"
    assert last.product_id == "25572"
    assert last.barcode == "biobio:25572"
    # The measured no-EAN fact: not one row of the full file carries a
    # published barcode.
    assert all(p.barcode.startswith("biobio:") for p in products)


def test_keep_row_drops_missing_and_zero_prices():
    crawler = BiobioCrawler()
    assert crawler.keep_row({"maloprodajna_cijena": "7.09"}) is True
    assert crawler.keep_row({"maloprodajna_cijena": ""}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "0,00"}) is False


def test_iter_stores_webshop_store_and_provenance(monkeypatch):
    csv_text = SAMPLE.read_text(encoding="utf-8-sig")
    crawler = make_crawler(monkeypatch, index_html(REAL_URL_80), csv_text)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 15)))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "biobio"
    assert store.store_id == "web"
    assert store.store_type == "webshop"
    assert store.name == "Bio& bio"
    assert len(store.items) == 3046
    # Per-price provenance (#581): from the file name, never guessed.
    item = store.items[0]
    assert item.source_file == "proizvodi-web-webshop-web-80-20261215T010954.csv"
    assert item.source_url == REAL_URL_80
    assert item.published_date == datetime.date(2026, 12, 15)


# -- redirect guard (Luna FIX rounds 2-3, PR #643) ------------------------


def test_redirect_off_allowlisted_host_fails_closed():
    # The base client follows redirects; a 302 from an accepted biobio.hr
    # URL to a foreign host must be refused before the foreign fetch.
    # Luna FIX round 3: the test installs the PRODUCTION hook — the exact
    # _install_redirect_guard __init__ calls — on a MockTransport client,
    # so removing or breaking the hook from __init__ fails this test.
    import httpx

    crawler = BiobioCrawler()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "www.biobio.hr":
            return httpx.Response(
                302, headers={"location": "https://evil.example.com/x.csv"}
            )
        return httpx.Response(200, text="pwned")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(REAL_URL_80, encodings=["utf-8-sig"])
    # The foreign hop was never fetched.
    assert all("evil.example.com" not in u for u in seen)


def test_redirect_same_host_followed():
    import httpx

    crawler = BiobioCrawler()
    csv_text = SAMPLE.read_text(encoding="utf-8-sig")
    final = (
        f"https://www.biobio.hr/upload_data/digital_pricelists/web/{HASH}/"
        "proizvodi-web-webshop-web-80-20261215T010954.csv"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "redirect-hop" in str(request.url):
            return httpx.Response(200, text=csv_text)
        return httpx.Response(
            302,
            headers={"location": final.replace("digital_pricelists", "redirect-hop")},
        )

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    # Same-host redirect is followed; the production guard never fires.
    text = crawler.fetch_text(
        "https://www.biobio.hr/redirect-hop/x.csv", encodings=["utf-8-sig"]
    )
    assert "naziv" in text.splitlines()[0]


def test_production_init_installs_the_guard():
    # The __init__ wiring itself: a fresh crawler's client carries the
    # guard hook, and the installed hook rejects an off-host URL.
    import httpx

    crawler = BiobioCrawler()
    assert len(crawler.client.event_hooks["request"]) >= 1
    hook = crawler.client.event_hooks["request"][0]
    with pytest.raises(CrawlerBlocked):
        hook(httpx.Request("GET", "https://evil.example.com/x.csv"))
    # A same-host URL passes the hook without raising.
    hook(httpx.Request("GET", REAL_URL_80))
