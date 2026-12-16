"""Tests for the Mesnice Ravlić adapter (crawler#659, mirrors hr#912).

Fixture: tests/fixtures/ravlic/sample.csv — the byte-for-byte Gajev trg
Osijek 2026-12-16 capture (header + all 1047 rows), recorded 2026-12-16
from https://ravlic.com/cjenici/.
"""

import datetime

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.ravlic import RavlicCrawler

SAMPLE = "tests/fixtures/ravlic/sample.csv"
GT = (
    "https://ravlic.com/cjenici/"
    "38495941444_mesnica_Gajev-trg-Trznica-bb-OSIJEK_003_robe_000027_20261216_0400.csv"
)


def index_html(links: list[str]) -> str:
    items = "\n".join(f'<li><a href="{u}">cjenik</a></li>' for u in links)
    return f"<html><body><ul>{items}</ul></body></html>"


def fname(oib: str, addr: str, sid: str, fid: str, dt: str, tm: str) -> str:
    return f"{oib}_mesnica_{addr}_{sid}_robe_{fid}_{dt}_{tm}.csv"


def test_parsed_fixture_full_capture():
    # The recorded measurement IS the fixture: all 1047 rows parse, every
    # row keeps a distinct product, and the last row is intact.
    crawler = RavlicCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    assert len(items) == 1047
    ids = [i.product_id for i in items]
    assert len(set(ids)) == 1047
    last = items[-1]
    assert last.product == "Žu-žu sa sezamom 1kg smrz."
    assert last.product_id == "96171"
    assert last.price is not None and last.price > 0


def test_field_mapping_and_prices():
    crawler = RavlicCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    first = items[0]
    assert first.product == "1/2 pečeno grill pile"
    assert first.product_id == "60127"
    assert first.unit == "kg"
    assert float(first.price) == pytest.approx(2.99)  # maloprodajna_cijena
    assert float(first.unit_price) == pytest.approx(2.99)  # cijena_za_jedinicu_mjere
    assert float(first.anchor_price) == pytest.approx(2.99)  # bazna_cijena
    assert first.barcode == "ravlic:60127"  # ean_barkod empty -> synthesized
    assert first.special_sale_type == "NE"  # posebni_oblik_prodaje as published
    last = items[-1]
    assert last.barcode == "3859890883289"  # valid EAN preserved


def test_valid_ean_preserved_and_chain_id_synthesized():
    # Measured: 469/1047 rows carry a checksum-valid EAN in ean_barkod;
    # the rest are empty/garbage -> ravlic:<sifra> (#416 pattern).
    crawler = RavlicCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    ean = [i for i in items if i.barcode and not i.barcode.startswith("ravlic:")]
    synth = [i for i in items if i.barcode.startswith("ravlic:")]
    assert len(ean) == 469
    assert len(synth) == 578
    # All valid barcodes are GTIN-8/12/13/14 digit strings.
    assert all(i.barcode.isdigit() and len(i.barcode) in (8, 12, 13, 14) for i in ean)
    # Synthesized ids are ravlic:<sifra>.
    for i in synth[:5]:
        assert i.barcode == f"ravlic:{i.product_id}"


def test_invalid_ean_barkod_yields_chain_id():
    # Luna #660: a row whose ean_barkod is NOT a valid GTIN (here a 7-digit
    # chain code, outside the GTIN lengths) must be synthesized to
    # ravlic:<sifra> through USE_CHAIN_ID_FOR_INVALID_GTIN applied during row
    # parsing — not kept verbatim as an invalid barcode, and not dropped.
    crawler = RavlicCrawler()
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "posebni_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
        "bazna_cijena"
    )
    row = "Test artikl;12345;;;kom;2.99;NE;2.99;9999999;1234567;2.99"
    items = crawler.parse_csv(header + "\n" + row, delimiter=";")
    assert len(items) == 1
    item = items[0]
    assert item.product_id == "12345"
    # The invalid 7-digit ean_barkod is cleared and the chain id synthesized.
    assert item.barcode == "ravlic:12345"


def test_parse_store_from_file_name():
    crawler = RavlicCrawler()
    store = crawler.parse_store_from_file_name(
        "38495941444_mesnica_Gajev-trg-Trznica-bb-OSIJEK_003_robe_000027_20261216_0400.csv"
    )
    assert store is not None
    assert store.chain == "ravlic"
    assert store.store_id == "003"
    assert store.city == "Osijek"
    assert store.street_address == "Gajev trg Trznica bb"
    assert store.store_type == "butcher"
    assert store.name == "Mesnice Ravlić Osijek"
    assert crawler.parse_store_from_file_name("garbage.csv") is None


def test_index_picks_newest_on_or_before_per_store():
    # Per-store recency varies; the newest file on-or-before the wanted
    # date wins per store (timestamp tie-break), future-dated files are
    # skipped, aktualno-proizvodi is skipped.
    newer = GT  # 003 @ 20261216_0400
    older = "https://ravlic.com/cjenici/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000027", "20261210", "0400"
    )
    future = "https://ravlic.com/cjenici/" + fname(
        "38495941444", "Provala-1-PETRIJEVCI", "008", "000027", "20261230", "0400"
    )
    akt = "https://ravlic.com/cjenici/aktualno-proizvodi-008.csv"
    crawler = RavlicCrawler()
    entries = crawler.get_index_page(
        index_html([newer, older, future, akt]), datetime.date(2026, 12, 16)
    )
    urls = [u for u, _ in entries]
    assert newer in urls
    assert older in urls
    assert future not in urls
    assert akt not in urls


def test_index_tiebreaks_same_day_by_timestamp():
    # Luna #658 r1 pattern: two files for one store on the same day — the
    # newest timestamp wins, not the first index link.
    crawler = RavlicCrawler()
    early = "https://ravlic.com/cjenici/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000027", "20261210", "0400"
    )
    late = "https://ravlic.com/cjenici/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000028", "20261210", "1430"
    )
    # Late link listed FIRST: the timestamp tie-break must still pick late.
    entries = crawler.get_index_page(
        index_html([late, early]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (
            late,
            "38495941444_mesnica_Ive-Tijardovica-4a-OSIJEK_006_robe_000028_20261210_1430.csv",
        )
    ]


def test_index_pins_chain_oib():
    # Luna #658 r1 pattern: another entity's files are not imported.
    crawler = RavlicCrawler()
    foreign = "https://ravlic.com/cjenici/" + fname(
        "99999999999", "Ive-Tijardovica-4a-OSIJEK", "006", "000027", "20261210", "0400"
    )
    own = "https://ravlic.com/cjenici/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000027", "20261210", "0400"
    )
    entries = crawler.get_index_page(
        index_html([foreign, own]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (
            own,
            "38495941444_mesnica_Ive-Tijardovica-4a-OSIJEK_006_robe_000027_20261210_0400.csv",
        )
    ]


def test_index_rejects_residual_and_offshape_links():
    crawler = RavlicCrawler()
    # Double-encoded: %255f decodes once to %5f, still escaped -> rejected.
    double = "https://ravlic.com/cjenici/" + fname(
        "38495941444",
        "Ive%255fTijardovica-4a-OSIJEK",
        "006",
        "000027",
        "20261210",
        "0400",
    )
    # Right shape, wrong directory.
    wrongdir = "https://ravlic.com/other/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000027", "20261210", "0400"
    )
    good = "https://ravlic.com/cjenici/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000027", "20261210", "0400"
    )
    entries = crawler.get_index_page(
        index_html([double, wrongdir, good]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (
            good,
            "38495941444_mesnica_Ive-Tijardovica-4a-OSIJEK_006_robe_000027_20261210_0400.csv",
        )
    ]


def test_iter_stores_sets_provenance_and_store_metadata(monkeypatch):
    text = open(SAMPLE, encoding="utf-8").read()
    crawler = RavlicCrawler()

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        if url == RavlicCrawler.INDEX_URL:
            return index_html([GT])
        return text

    monkeypatch.setattr(RavlicCrawler, "fetch_text", fake_fetch)
    crawler._robots["ravlic.com"] = None
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 16)))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "ravlic"
    assert store.store_id == "003"
    assert store.store_type == "butcher"
    assert store.city == "Osijek"
    assert len(store.items) == 1047
    item = store.items[0]
    assert item.source_file.endswith("20261216_0400.csv")
    assert item.source_url == GT
    assert item.published_date == datetime.date(2026, 12, 16)


def test_keep_row_drops_missing_or_nonpositive_price():
    crawler = RavlicCrawler()
    assert crawler.keep_row({"maloprodajna_cijena": "2.99"}) is True
    assert crawler.keep_row({"maloprodajna_cijena": ""}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "0,00"}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "abc"}) is False


def test_redirect_guard_off_host_fails_closed():
    import httpx

    crawler = RavlicCrawler()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "ravlic.com":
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


def test_robots_fail_closed_on_non_404_status():
    # Only an explicit 404 allows crawling; a 401 fails closed (disallow
    # all). 401 is used because 403 is a BLOCKED_STATUS that aborts the
    # whole crawler before the robots branch.
    import httpx

    crawler = RavlicCrawler()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(401)
        return httpx.Response(200, text="")

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    crawler._ensure_robots(RavlicCrawler.INDEX_URL)
    parser = crawler._robots["ravlic.com"]
    assert parser is not None
    assert parser.can_fetch("*", "https://ravlic.com/anything") is False

    crawler2 = RavlicCrawler()

    def handler404(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("robots.txt"):
            return httpx.Response(404)
        return httpx.Response(200, text="")

    crawler2.client = httpx.Client(transport=httpx.MockTransport(handler404))
    crawler2._ensure_robots(RavlicCrawler.INDEX_URL)
    assert crawler2._robots["ravlic.com"] is None


def test_registered_everywhere():
    from crawler.crawl import CRAWLERS
    from crawler.cli.daily import EXPECTED
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert "ravlic" in CRAWLERS
    assert "ravlic" in EXPECTED
    assert CHAIN_CATEGORIES["ravlic"] == "grocery"
    assert CHAIN_DISPLAY_NAMES["ravlic"] == "Mesnice Ravlić"


def test_fixture_byte_integrity():
    # Luna FIX round 1 (PR #660): the fixture IS the recorded capture —
    # pin its sha256 so any drift from the byte-for-byte capture fails.
    import hashlib

    digest = hashlib.sha256(open(SAMPLE, "rb").read()).hexdigest()
    assert digest == "c96944b3c707abaf55d710de9717efb97a24cdf09b5bb0cd3fe997cc3925b1fa"


def test_index_tiebreaks_same_time_by_file_id():
    # Luna FIX round 1 (PR #660): date AND time equal — the higher file id
    # wins deterministically, never the first index link.
    crawler = RavlicCrawler()
    low_id = "https://ravlic.com/cjenici/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000027", "20261210", "0400"
    )
    high_id = "https://ravlic.com/cjenici/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000099", "20261210", "0400"
    )
    # Low-id link listed FIRST: the file-id tie-break must still pick high.
    entries = crawler.get_index_page(
        index_html([low_id, high_id]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (
            high_id,
            "38495941444_mesnica_Ive-Tijardovica-4a-OSIJEK_006_robe_000099_20261210_0400.csv",
        )
    ]


def test_index_rejects_foreign_host_with_matching_path():
    # Luna FIX round 1 (PR #660): a scheme-relative foreign-host link whose
    # path matches the published shape is refused by the host check before
    # selection.
    crawler = RavlicCrawler()
    foreign = "//evil.example.com/cjenici/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000027", "20261210", "0400"
    )
    own = "https://ravlic.com/cjenici/" + fname(
        "38495941444", "Ive-Tijardovica-4a-OSIJEK", "006", "000027", "20261210", "0400"
    )
    entries = crawler.get_index_page(
        index_html([foreign, own]), datetime.date(2026, 12, 15)
    )
    assert entries == [
        (
            own,
            "38495941444_mesnica_Ive-Tijardovica-4a-OSIJEK_006_robe_000027_20261210_0400.csv",
        )
    ]
