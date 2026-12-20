"""Tests for the Tifon adapter (bureksirovic-web/necesrazbojnice-crawler#685,
mirrors hr#906, coverage sweep #884).

Fixture: tests/fixtures/tifon/sample.csv — the byte-for-byte Banići-Slano
station capture (1279 rows, UTF-8 BOM, CRLF, ";" delimited, COMMA decimals),
recorded 2026-12-17 from
https://tifon.hr/hr/vozite-se-s-nama/popis-maloprodajnih-cijena/ via the
adapter's own guarded fetch (robots checked first, 2 s politeness delay).
"""

import datetime
import re
from decimal import Decimal
from urllib.parse import urlsplit

import httpx
import pytest

from crawler.store import base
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


SMALL_CSV = (
    "Naziv proizvoda;Šifra;Marka;Neto količina;Jedinica mjere;"
    "Cijena za jedinicu mjere (ako je primjenjivo);Maloprodajna cijena;"
    "Poseban oblik prodaje (DA / NE);Naziv posebnog oblika prodaje;"
    "Bazna cijena;Barkod (ako ima);Dostupnost (dostupan ili nedostupan)"
    "\nTest artikl;910;TEST;1;KOM;1,00;2,50;NE;;2,50;5038483159941;dostupan\n"
)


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
    # Contract docs/crawler.md:578: the DA/NE flag is BOOL_MAP on_special
    # (popped in fix_product_data, not a Product field); the sale NAME
    # column maps to special_sale_type. This NE row publishes no sale
    # name, so it is None — never the literal "NE" token.
    assert first.special_sale_type is None
    assert first.special_price is None
    assert first.available is True  # dostupnost (dostupan ili nedostupan)
    last = items[-1]
    assert last.barcode == "4895247405161"  # valid EAN preserved


def test_sale_row_da_mirrors_price_and_ne_row_has_none():
    # Parse-level NN 101/2026 sale contract on the recorded capture:
    # product_id 188 is an explicit DA row — the DA/NE flag drives
    # BOOL_MAP on_special, the published price is mirrored into
    # special_price by fix_product_data, and the sale name column is
    # special_sale_type.
    crawler = TifonCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    sale = next(i for i in items if i.product_id == "188")
    assert sale.quantity == "3,0000"
    assert sale.unit == "KOM"
    assert sale.price == Decimal("5.49")
    assert sale.unit_price == Decimal("1.83")
    assert sale.anchor_price == Decimal("5.29")
    assert sale.special_sale_type == "Akcija"
    assert sale.special_price == Decimal("5.49")  # DA mirrors the price
    # A normal NE row carries no sale price and no sale-type token.
    ne = next(i for i in items if i.product_id == "100")
    assert ne.special_price is None
    assert ne.special_sale_type is None


def test_quantity_contradicts_name_pack_size():
    # #690 review round 2: the feed's "Neto količina" sometimes contradicts
    # the pack size written in the product name (RAKIJA TRAVARICA 0,1 L
    # published as 0,0100 L; NUTELLA&GO T1x144 published as 1,0000 KOM).
    # The adapter must not pass the contradictory quantity through: a
    # measured-size contradiction is normalised name-first (#482
    # canonicalise_pack), a contradicting piece count is omitted.
    crawler = TifonCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    by_id = {i.product_id: i for i in items}

    # Measured-size contradiction, same dimension: normalised to the name.
    rakija = by_id["20441"]  # RAKIJA TRAVARICA 0,1 L BADEL, feed 0,0100 L
    assert rakija.quantity == "0,1000"
    assert rakija.unit == "L"

    dorina = by_id["29293"]  # ČOK.DORINA KREM KAKAO 38 g, feed 0,3800 KG
    assert dorina.quantity == "0,0380"

    # Piece-count contradiction that cannot be normalised: omitted.
    nutella = by_id["13317"]  # NUTELLA&GO T1x144 (144-count), feed 1,0000 KOM
    assert nutella.quantity == ""

    # A dimension triple is not a multipack count: the 1,0000 KOM of a
    # single bag passes through.
    vreca = by_id["28194"]  # FC PAPIRNATA VREĆICA 32x16x40
    assert vreca.quantity == "1,0000"

    # Consistent rows are untouched (byte-identical pass-through).
    assert by_id["100"].quantity == "0,0140"  # ORBIT 14 g, feed 0,0140 KG
    assert by_id["188"].quantity == "3,0000"  # DUREX CLASSIC 3/1, feed 3 KOM
    # SKIPPER 500 KOM: feed 1,0000 KOM contradicts the name count -> name.
    assert by_id["17834"].quantity == "500,0000"


def test_no_kept_quantity_contradicts_name_pack_size():
    # #690 Luna round-2 finding: the full recorded capture must not keep a
    # "Neto količina" that contradicts the pack size written in the name.
    # Concrete Luna example: NUTELLA BISCUITS 41,4 g kept as 0,0414 KG —
    # that is the SAME mass expressed in the feed's unit (41,4 g =
    # 0,0414 kg), a consistent pass-through, not a wrong pack size.
    crawler = TifonCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    by_id = {i.product_id: i for i in items}
    nutella_biscuits = by_id["26730"]
    assert nutella_biscuits.quantity == "0,0414"
    assert nutella_biscuits.unit == "KG"

    # Multipack-aware ground truth over every kept row: all "<n>x<m> <unit>"
    # size tokens in the name must sum (in base units) to the stored size in
    # the same dimension, within 2 %. Omitted quantities publish no size.
    tok = re.compile(r"(?:(\d+)\s*[x×]\s*)?(\d+[.,]?\d*)\s*(g|kg|ml|l|gr|kom)\b", re.I)
    contradictions = []
    for item in items:
        quantity = item.quantity.replace(",", ".")
        if not quantity:
            continue
        feed_unit = item.unit.lower()
        feed_base = float(Decimal(quantity)) * (1000 if feed_unit in ("kg", "l") else 1)
        total = None
        family = None
        mixed = False
        for m in tok.finditer(item.product):
            mult = int(m.group(1)) if m.group(1) else 1
            value = float(m.group(2).replace(",", ".")) * mult
            unit = m.group(3).lower()
            fam = (
                "g"
                if unit in ("g", "gr", "kg")
                else ("ml" if unit in ("ml", "l") else "kom")
            )
            if family is None:
                family = fam
            elif family != fam:
                mixed = True
                break
            base = value * (1000 if unit in ("kg", "l") else 1)
            total = base if total is None else total + base
        if mixed or family is None or total is None:
            continue
        feed_dim = (
            "g"
            if feed_unit in ("kg", "g")
            else ("ml" if feed_unit in ("l", "ml") else "kom")
        )
        if family != feed_dim:
            continue
        if abs(total - feed_base) > max(0.02 * max(total, feed_base), 1e-9):
            contradictions.append(
                (item.product_id, item.product, item.quantity, item.unit)
            )
    assert not contradictions, contradictions


def test_dorina_krem_rows_keep_name_pack_size_over_feed_shift():
    # #690 Luna round-3 finding: the two ČOK.DORINA KREM rows carry a feed
    # "Neto količina" of 0,3800 KG under names declaring 38 g / 37 g. The
    # feed interpretation was verified before publishing these quantities:
    # - the live Tifon price list (2026-12-20 Banići-Slano file, the same
    #   public feed) still publishes 0,3800 KG for both rows, so the shift
    #   is on the publisher's side; its own price arithmetic corroborates
    #   it: Maloprodajna 1,18 = Cijena-za-jedinicu 3,11 × 0,38, and
    #   1,18 / 0,038 kg = 31,05 €/kg = 3,105 €/100 g ≈ 3,11, i.e. column 6
    #   is the per-100-g price of the bar and column 4 is the shifted
    #   38 g/37 g. A genuine 380 g bag at 3,11 €/kg would retail at 1,18 €,
    #   an order of magnitude below every other Dorina KG row (12,88 to
    #   32,38 €/kg in this very capture).
    # - the Open Food Facts package photo for barcode 3850102018642 (Krem
    #   Lješnjak, Kraš Dorina) shows a single thin bar, consistent with a
    #   37-38 g bar, not a 380 g bag.
    # The name-first rewrite (0,0380 / 0,0370) is therefore the verified
    # pack size; the shifted 0,3800 is never published.
    crawler = TifonCrawler()
    text = open(SAMPLE, encoding="utf-8").read()
    items = crawler.parse_csv(text, delimiter=";")
    by_id = {i.product_id: i for i in items}

    kakao = by_id["29293"]  # ČOK.DORINA KREM KAKAO 38 g, feed 0,3800 KG
    assert kakao.quantity == "0,0380"
    assert kakao.unit == "KG"

    ljesnjak = by_id["29295"]  # ČOK.DORINA KREM LJEŠNJAK 37 g, feed 0,3800 KG
    assert ljesnjak.quantity == "0,0370"
    assert ljesnjak.unit == "KG"


def test_ne_row_with_sale_name_stays_unspecial():
    # Explicit NE row whose sale-NAME column is filled: the row must NOT
    # become a sale. The name is preserved in special_sale_type, the
    # price is not mirrored into special_price, and the DA/NE flag is
    # consumed (popped) by fix_product_data — no on_special leaks out.
    crawler = TifonCrawler()
    header = (
        "Naziv proizvoda;Šifra;Marka;Neto količina;Jedinica mjere;"
        "Cijena za jedinicu mjere (ako je primjenjivo);Maloprodajna cijena;"
        "Poseban oblik prodaje (DA / NE);Naziv posebnog oblika prodaje;"
        "Bazna cijena;Barkod (ako ima);Dostupnost (dostupan ili nedostupan)"
    )
    row = "NE Artikal;910;TEST;1;KOM;1,00;2,50;NE;Akcija;2,50;5038483159941;dostupan"
    items = crawler.parse_csv(header + "\n" + row, delimiter=";")
    assert len(items) == 1
    parsed = items[0]
    assert parsed.special_sale_type == "Akcija"
    assert parsed.special_price is None
    assert parsed.price == Decimal("2.50")

    # fix_product_data consumes the DA/NE flag: no on_special leaks out.
    fixed = crawler.fix_product_data(
        {
            "product": "NE Artikal",
            "product_id": "910",
            "brand": "TEST",
            "quantity": "1",
            "unit": "KOM",
            "unit_price": Decimal("1.00"),
            "price": Decimal("2.50"),
            "on_special": False,  # explicit NE
            "special_sale_type": "Akcija",
            "anchor_price": Decimal("2.50"),
            "barcode": "5038483159941",
            "available": True,
        }
    )
    assert "on_special" not in fixed  # flag popped by fix_product_data
    assert fixed["special_sale_type"] == "Akcija"
    assert fixed["special_price"] is None


def test_parse_csv_exact_comma_decimal_sale_row():
    # Parse-level mapping test through parse_csv (not direct keep_row):
    # PRICE_MAP, FIELD_MAP, BOOL_MAP and fix_product_data must all hold
    # or this fails. COMMA decimals, exact values.
    crawler = TifonCrawler()
    header = (
        "Naziv proizvoda;Šifra;Marka;Neto količina;Jedinica mjere;"
        "Cijena za jedinicu mjere (ako je primjenjivo);Maloprodajna cijena;"
        "Poseban oblik prodaje (DA / NE);Naziv posebnog oblika prodaje;"
        "Bazna cijena;Barkod (ako ima);Dostupnost (dostupan ili nedostupan)"
    )
    row = "Test artikl;900;TEST;3,0000;KOM;1,83;5,49;DA;Akcija;5,29;5038483159941;dostupan"
    items = crawler.parse_csv(header + "\n" + row, delimiter=";")
    assert len(items) == 1
    item = items[0]
    assert item.product_id == "900"
    assert item.brand == "TEST"
    assert item.quantity == "3,0000"
    assert item.unit == "KOM"
    assert item.price == Decimal("5.49")
    assert item.unit_price == Decimal("1.83")
    assert item.anchor_price == Decimal("5.29")
    assert item.special_sale_type == "Akcija"
    assert item.special_price == Decimal("5.49")  # explicit DA mirrors price
    assert item.available is True
    assert item.barcode == "5038483159941"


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
    # EVERY synthesized id is tifon:<šifra> (all 8, not a sample).
    for i in synth:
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


def test_index_exact_tie_is_total_and_order_independent():
    # Luna finding: an exact date+time tie between two files of the SAME
    # store must be a total order, not first-seen — the same two links
    # in forward and reversed index order must select the same file.
    # Contract: the lexicographically greatest (file_name, then url)
    # wins the tie. Old behavior: first-seen stands, so the two orders
    # select different files.
    name_a = fname("banici-slano", "054t", "000", "17-12-2026", "0600")
    name_b = fname("cakovec-zapad", "054t", "000", "17-12-2026", "0600")
    url_a = url_for(name_a)
    url_b = url_for(name_b)
    date = datetime.date(2026, 12, 17)
    # name_b is lexicographically greater ("...cakovec..." > "...banici...").
    assert name_b > name_a
    forward = TifonCrawler().get_index_page(index_html([url_a, url_b]), date)
    reverse = TifonCrawler().get_index_page(index_html([url_b, url_a]), date)
    assert forward == reverse
    assert forward == [(url_b, name_b)]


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


@pytest.mark.parametrize(
    "fail_with",
    [httpx.ConnectError("connection reset"), ValueError("bad decode")],
    ids=["httpx-error", "value-error"],
)
def test_iter_stores_skips_ordinary_store_failure(monkeypatch, fail_with):
    # Luna finding: an ordinary per-store failure (a transient httpx
    # error, a decode ValueError) kills only that store — the chain must
    # continue with the next store and must NOT mark the chain blocked.
    # Old behavior: CrawlerBlocked("chain incomplete — price list
    # failed") after the first store's failure.
    second = url_for(fname("andrije-kacica", "051t", "000", "17-12-2026", "0600"))
    crawler = TifonCrawler()
    attempted: list[str] = []

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        attempted.append(url)
        if url == TifonCrawler.INDEX_URL:
            return index_html([GT, second])
        if url == GT:
            raise fail_with
        return SMALL_CSV

    monkeypatch.setattr(TifonCrawler, "fetch_text", fake_fetch)
    crawler._robots["tifon.hr"] = None
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 17)))
    assert [s.store_id for s in stores] == ["051t-000"]
    assert len(stores[0].items) == 1
    assert stores[0].items[0].source_url == second
    # Both store URLs were attempted; the failure cost one store, not the chain.
    assert attempted == [TifonCrawler.INDEX_URL, GT, second]
    assert crawler.blocked is False


def test_iter_stores_blocked_propagates_despite_skip_logic(monkeypatch):
    # The skip applies to ORDINARY errors only: a CrawlerBlocked from a
    # store fetch must still end the chain with blocked=True, and the
    # second store must never be attempted.
    second = url_for(fname("andrije-kacica", "051t", "000", "17-12-2026", "0600"))
    crawler = TifonCrawler()
    attempted: list[str] = []

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        attempted.append(url)
        if url == TifonCrawler.INDEX_URL:
            return index_html([GT, second])
        raise CrawlerBlocked("403 from upstream")

    monkeypatch.setattr(TifonCrawler, "fetch_text", fake_fetch)
    crawler._robots["tifon.hr"] = None
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 17)))
    assert crawler.blocked is True
    assert attempted == [TifonCrawler.INDEX_URL, GT]


def test_keep_row_drops_missing_or_nonpositive_price():
    crawler = TifonCrawler()
    assert crawler.keep_row({"Maloprodajna cijena": "1,39"}) is True
    assert crawler.keep_row({"Maloprodajna cijena": ""}) is False
    assert crawler.keep_row({"Maloprodajna cijena": "0,00"}) is False
    assert crawler.keep_row({"Maloprodajna cijena": "abc"}) is False


def test_parse_csv_filters_price_rows_end_to_end():
    # Parse-level filtering through parse_csv (keep_row inside the real
    # parse pipeline): blank, zero and malformed prices are dropped;
    # only the valid row survives, with its exact price.
    crawler = TifonCrawler()
    header = (
        "Naziv proizvoda;Šifra;Marka;Neto količina;Jedinica mjere;"
        "Cijena za jedinicu mjere (ako je primjenjivo);Maloprodajna cijena;"
        "Poseban oblik prodaje (DA / NE);Naziv posebnog oblika prodaje;"
        "Bazna cijena;Barkod (ako ima);Dostupnost (dostupan ili nedostupan)"
    )
    rows = [
        "Blank Price;901;TEST;1;KOM;1,00;;NE;;1,00;5038483159941;dostupan",
        "Zero Price;902;TEST;1;KOM;1,00;0,00;NE;;0,00;5038483159941;dostupan",
        "Bad Price;903;TEST;1;KOM;1,00;xyz;NE;;1,00;5038483159941;dostupan",
        "Good Price;904;TEST;2,5000;KOM;2,00;9,99;NE;;9,99;5038483159941;dostupan",
    ]
    items = crawler.parse_csv(header + "\n" + "\n".join(rows), delimiter=";")
    assert len(items) == 1
    assert items[0].product_id == "904"
    assert items[0].price == Decimal("9.99")


def test_allowed_hosts_allowlist_exact():
    assert TifonCrawler.ALLOWED_HOSTS == {"tifon.hr", "www.tifon.hr"}
    crawler = TifonCrawler()
    path = urlsplit(GT).path
    # Both allowlisted hosts accepted.
    assert crawler._is_chain_url(GT) is True
    assert crawler._is_chain_url("https://www.tifon.hr" + path) is True
    # Uppercase host and explicit default :443 are the same authority.
    assert crawler._is_chain_url("https://TIFON.HR:443" + path) is True
    # Off-list host, non-default port and non-HTTPS are rejected.
    assert crawler._is_chain_url("https://evil.example.com" + path) is False
    assert crawler._is_chain_url("https://tifon.hr:8443" + path) is False
    assert crawler._is_chain_url("http://tifon.hr" + path) is False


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


def test_robots_cache_key_shared_across_host_alias():
    # Regression (Luna finding 1): the robots cache key must be the
    # canonical authority (lowercase host, default port omitted), so an
    # uppercase / explicit-:443 alias cannot mint a fresh robots entry.
    # GT disallows /images/ via the first robots fetch; fetching the
    # TIFON.HR:443 alias of the same CSV must hit the SAME cached
    # decision and raise CrawlerBlocked without ever requesting the CSV.
    # Old behavior: a second robots fetch (404 -> allow) then
    # "csv fetched" with blocked=False.
    import httpx

    crawler = TifonCrawler()
    crawler.REQUEST_DELAY = 0
    seen: list[str] = []
    alias = "https://TIFON.HR:443" + urlsplit(GT).path
    robots_text = "User-agent: *\nDisallow: /images/\n"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            if len(seen) == 1:
                return httpx.Response(200, text=robots_text)
            return httpx.Response(404)
        if request.url.path == urlsplit(GT).path:
            return httpx.Response(200, text="csv fetched")
        return httpx.Response(404)

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    crawler._ensure_robots(GT)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(alias, encodings=["utf-8"], attempts=1)
    assert crawler.blocked is True
    # Exactly one robots fetch (for the canonical tifon.hr authority);
    # the alias resolves against the cache and the CSV is never requested.
    assert seen == ["https://tifon.hr/robots.txt"]


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    """Record sleep durations with a fake monotonic clock that advances
    only when the code sleeps (same pattern as
    tests/crawler/store/test_retry.py, which stays untouched)."""
    recorded: list[float] = []
    now = [1000.0]

    def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(base, "sleep", fake_sleep)
    monkeypatch.setattr(base, "monotonic", lambda: now[0])
    return recorded


def test_alias_redirect_hop_shares_pacing_bucket(sleeps):
    # Nano finding 2: an allowed alias hop (uppercase host, explicit
    # default :443 — here the index slash normalization the guard permits)
    # is the SAME authority, but base._throttle keys pacing on the raw
    # urlsplit().netloc — so the adapter must canonicalize the hop URL
    # before _with_retry. Old behavior: the two hops used the fresh
    # "TIFON.HR:443" and "tifon.hr" buckets and neither paid
    # REQUEST_DELAY=2.0 (sleeps == []).
    import httpx

    crawler = TifonCrawler()
    crawler._robots["tifon.hr"] = None  # robots already decided: allow all
    seen: list[str] = []
    index_path = urlsplit(TifonCrawler.INDEX_URL).path
    start = "https://TIFON.HR:443" + index_path.rstrip("/")

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == index_path.rstrip("/"):
            return httpx.Response(302, headers={"location": TifonCrawler.INDEX_URL})
        if request.url.path == index_path:
            return httpx.Response(200, text="index text")
        return httpx.Response(404)

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    assert crawler.fetch_text(start, encodings=["utf-8"], attempts=1) == "index text"
    # Both hops share the tifon.hr pacing bucket: the canonical hop after
    # the alias 301 pays REQUEST_DELAY=2.0 like any same-host hop.
    assert sleeps == [2.0]
    assert len(seen) == 2  # the alias 301 and the canonical index, nothing else


def test_429_cooldown_shared_across_authority_alias(sleeps):
    # A 429 Retry-After cooldown recorded on an alias hop must throttle the
    # canonical authority of the same host: base keys _cooldown on the raw
    # netloc, so the adapter canonicalizes before _with_retry. Old behavior:
    # cooldown["TIFON.HR:443"] and a fresh canonical bucket -> the follow-up
    # fetch skipped the 60s hold-off (sleeps == []).
    import httpx

    crawler = TifonCrawler()
    crawler._robots["tifon.hr"] = None
    path = urlsplit(GT).path
    alias = "https://TIFON.HR:443" + path

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == path:
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(404)

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    # attempts=1: the 429 sets the cooldown and re-raises without sleeping.
    with pytest.raises(httpx.HTTPStatusError):
        crawler.fetch_text(alias, encodings=["utf-8"], attempts=1)
    assert sleeps == []
    # The canonical authority of the same host is now held off for the
    # full Retry-After window before the next request.
    with pytest.raises(httpx.HTTPStatusError):
        crawler.fetch_text(GT, encodings=["utf-8"], attempts=1)
    assert sleeps == [60.0]


def test_userinfo_url_rejected_before_canonicalization():
    # Nano finding (#690 re-review at 257a7811): fetch_text canonicalized
    # the URL BEFORE the allowlist check, and canonicalization drops
    # userinfo, so https://user:pass@TIFON.HR:443<index> sailed past
    # _is_chain_url's userinfo rejection and the request went out. The
    # ORIGINAL url must be validated before canonicalization: blocked,
    # zero requests sent.
    crawler = TifonCrawler()
    crawler._robots["tifon.hr"] = None  # robots already decided: allow all
    seen: list[str] = []
    index_path = urlsplit(TifonCrawler.INDEX_URL).path

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text="index text")

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    start = "https://user:pass@TIFON.HR:443" + index_path
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(start, encodings=["utf-8"], attempts=1)
    assert crawler.blocked is True
    assert seen == []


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


@pytest.mark.parametrize("status", [201, 202, 203, 204, 205, 206, 226, 301])
def test_robots_non_200_2xx_fails_closed(status):
    # Luna finding: only an explicit 200 (robots published) or 404 (not
    # published) is an answer to a robots fetch. Every other status —
    # including a contentless 2xx and a redirect — must fail closed
    # (disallow all), not parse the empty body into "no rules" and let
    # the CSV through. Old behavior: raise_for_status passes 2xx/3xx, an
    # empty rule set allows everything, and the CSV is fetched.
    crawler = TifonCrawler()
    crawler.REQUEST_DELAY = 0
    seen: list[str] = []
    headers = {"Location": TifonCrawler.INDEX_URL} if status == 301 else {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(status, headers=headers)
        if request.url.path == urlsplit(GT).path:
            return httpx.Response(200, text="CSV_OK")
        return httpx.Response(404)

    crawler.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    crawler._install_redirect_guard(crawler.client)
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_text(GT, encodings=["utf-8"], attempts=1)
    assert crawler.blocked is True
    # The CSV endpoint must never have been requested.
    assert all(urlsplit(GT).path not in u for u in seen)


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
