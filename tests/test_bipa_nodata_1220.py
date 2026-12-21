"""Bipa CSV format change of 2026-12-12 (daily crawl "no data" since).

Bipa restructured the per-store price-list CSVs between 2026-12-11 (last
good day) and 2026-12-12:

- the English header no longer starts with ``filiale;`` (the store column
  was dropped; the store code lives only in the file name), so
  ``read_csv`` fell back to line 0 and used the Croatian header as the
  field names;
- ``anchor_price`` was renamed to ``base_price`` (Bazna cijena);
- ``promo_name``, ``anchor_date`` and ``availability`` were dropped;
- ``net_quantity`` and ``ean_barcode`` were added.

With the Croatian header as field names every store file failed
``check_columns`` (missing required columns), all 153 stores were
abandoned and the daily crawl logged "bipa: exit 0, no data, discarded".

The fixture is a trimmed capture of the live 2026-12-20 file for store
P-7205 (Beli Manastir, Trg Slobode 39), ISO-8859-2, taken with the
crawler's own headers (httpx default UA) on 2026-12-20.
"""

import datetime
from decimal import Decimal
from pathlib import Path

from crawler.store.bipa import BipaCrawler

FIXTURE = Path(__file__).parent / "fixtures" / "bipa" / "beli_manastir_20261220.csv"


def _read():
    return FIXTURE.read_bytes().decode("iso-8859-2")


def test_read_csv_starts_at_the_new_english_header():
    crawler = BipaCrawler()
    reader = crawler.read_csv(_read(), delimiter=";")
    assert reader.fieldnames is not None
    assert reader.fieldnames[0] == "article_name"
    assert reader.fieldnames[1] == "code"


def test_parse_csv_maps_the_new_columns():
    crawler = BipaCrawler()
    products = crawler.parse_csv(_read(), delimiter=";")
    assert len(products) == 3

    first = products[0]
    assert first.product == "DUREX EXTRA SAFE 3 KOM"
    assert first.product_id == "100628"
    assert first.brand == "DUREX"
    assert first.price == Decimal("4.10")
    assert first.unit_price == Decimal("1.37")
    # base_price (Bazna cijena) is the anchor/reference price
    assert first.anchor_price == Decimal("4.10")
    assert first.barcode == "5010232968028"
    # promo_active NE: no special price
    assert first.special_price is None

    promo = products[2]
    assert promo.product.startswith("ELSEVE")
    assert promo.price == Decimal("4.20")
    # promo_active DA: the published price is the sale price
    assert promo.special_price == Decimal("4.20")
    assert promo.anchor_price == Decimal("4.55")


def test_missing_availability_is_not_read_as_unavailable():
    # The new file has no availability column at all; NN 101/2026 says the
    # absence must not be read as "unavailable" (models.Product.available).
    crawler = BipaCrawler()
    products = crawler.parse_csv(_read(), delimiter=";")
    assert all(p.available is None for p in products)


NEW_HEADER = (
    "article_name;code;brand;net_quantity;unit_of_measure;retail_price;"
    "promo_active;price_per_uom;barcode;ean_barcode;base_price"
)


def _parse_single_row(row: str):
    products = BipaCrawler().parse_csv(NEW_HEADER + "\n" + row, delimiter=";")
    assert len(products) == 1, products
    return products[0]


def test_ean_barcode_folds_into_empty_barcode():
    # Scanner product identity: a schema-valid new-format row with an empty
    # barcode and a populated ean_barcode must keep the EAN, not fall through
    # to the synthesized chain code (base.py: empty barcode -> bipa:<code>).
    product = _parse_single_row(
        "DUREX EXTRA SAFE 3 KOM;100628;DUREX;3;ST;4,10;NE;1,37;;5010232968028;4,10"
    )
    assert product.barcode == "5010232968028"


def test_two_valid_barcodes_differing_keep_barcode_and_count():
    # Collision regression (parent ruling 21.12): the importer uses bare EANs
    # as global product keys, so two products sharing one identity collide.
    # Row 100631 publishes barcode 5038483159941 and ean_barcode
    # 5010232968028, which is product 100628's barcode (fixture rows 3-4 of
    # beli_manastir_20261220.csv). Both are valid GTINs and differ: the
    # row's own barcode wins and the conflict is counted.
    crawler = BipaCrawler()
    products = crawler.parse_csv(
        NEW_HEADER
        + "\n"
        + "DUREX GOSSAMER/CLASSIC 3 KOM;100631;DUREX;3;ST;4,10;NE;1,37;"
        "5038483159941;5010232968028;4,10",
        delimiter=";",
    )
    assert products[0].barcode == "5038483159941"
    assert crawler._ean_barcode_conflicts == 1


def test_ean_barcode_folds_into_invalid_short_barcode():
    # "12345" is not a valid GTIN (too short), so the valid ean_barcode
    # folds into it; only proven GTINs block the fold.
    product = _parse_single_row(
        "DUREX GOSSAMER/CLASSIC 3 KOM;100631;DUREX;3;ST;4,10;NE;1,37;"
        "12345;5010232968028;4,10"
    )
    assert product.barcode == "5010232968028"


def test_ean_barcode_with_wrong_check_digit_is_ignored():
    # 5010232968029 fails the GS1 check digit (expected 8): an invalid
    # ean_barcode is ignored and an empty barcode falls through to the
    # synthesized chain code.
    product = _parse_single_row(
        "DUREX BEZ BARKODA;100699;DUREX;3;ST;4,10;NE;1,37;;5010232968029;4,10"
    )
    assert product.barcode == "bipa:100699"


def test_empty_barcode_and_ean_synthesize_chain_code():
    # Both empty: the base contract synthesizes the chain code.
    product = _parse_single_row(
        "DUREX BEZ BARKODA;100699;DUREX;3;ST;4,10;NE;1,37;;;4,10"
    )
    assert product.barcode == "bipa:100699"


def test_short_number_in_ean_column_is_not_folded():
    # is_valid_ean also passes 9-digit numbers whose check digit validates
    # (100000009 zero-extends to 00000100000009: payload sum 1, required
    # check digit 9), but 9 is not a GTIN length. Two distinct products with
    # the same value in ean_barcode must not fold onto one global key: each
    # keeps its own chain-local synthesized id (parent ruling, round 5).
    crawler = BipaCrawler()
    products = crawler.parse_csv(
        NEW_HEADER
        + "\n"
        + "DUREX EXTRA SAFE 3 KOM;100628;DUREX;3;ST;4,10;NE;1,37;;100000009;4,10\n"
        + "DUREX GOSSAMER/CLASSIC 3 KOM;100631;DUREX;3;ST;4,10;NE;1,37;;100000009;4,10",
        delimiter=";",
    )
    assert products[0].barcode == "bipa:100628"
    assert products[1].barcode == "bipa:100631"
    assert crawler._ean_barcode_conflicts == 0


def test_invalid_nonempty_barcode_with_empty_ean_stays_published():
    # Ruling (parent, round 5): a non-GTIN value Bipa publishes in the
    # barcode column itself stays exactly as published; only the ean_barcode
    # fold is GTIN-gated (clearing published barcodes is #746, not this PR).
    product = _parse_single_row(
        "DUREX BEZ BARKODA;100699;DUREX;3;ST;4,10;NE;1,37;12345;;4,10"
    )
    assert product.barcode == "12345"


def test_net_quantity_and_unit_are_mapped():
    # net_quantity was published since 2026-12-12; pin the fixture values.
    # The per-unit prices (1,37 and 16,80) are pinned in
    # test_parse_csv_maps_the_new_columns.
    crawler = BipaCrawler()
    products = crawler.parse_csv(_read(), delimiter=";")
    assert (products[0].quantity, products[0].unit) == ("3", "ST")
    assert (products[1].quantity, products[1].unit) == ("3", "ST")
    assert (products[2].quantity, products[2].unit) == ("250", "ML")


def test_beeline_row_without_availability_fails_closed():
    # The 2026-12-12 file dropped the availability column. NULL rows survive
    # the default shopper query (service/db/psql.py: available IS DISTINCT
    # FROM FALSE), so the known-junk BEELINE branch fails closed on missing
    # availability instead of keeping every row.
    crawler = BipaCrawler()
    row = {
        "article_name": "BEELINE NARUKTICA",
        "code": "999001",
        "brand": "BEELINE",
        "retail_price": "199,00",
    }
    assert crawler.keep_row(row) is False
    # An explicitly available BEELINE row is still kept.
    row["availability"] = "dostupno"
    assert crawler.keep_row(row) is True


def test_test_article_without_availability_fails_closed():
    # Same fail-closed rule for the anchored test-article family (#845):
    # missing availability is not "available", so the row is dropped.
    crawler = BipaCrawler()
    row = {
        "article_name": "VVA TEST 1/1",
        "code": "999002",
        "brand": "BIPA",
        "retail_price": "0,99",
    }
    assert crawler.keep_row(row) is False
    row["availability"] = "dostupno"
    assert crawler.keep_row(row) is True


def test_scanner_drops_junk_rows_when_availability_column_absent():
    # End-to-end scanner path: a new-format file with no availability column
    # yields no BEELINE and no test-article products.
    content = (
        NEW_HEADER
        + "\n"
        + "BEELINE NARUKTICA;999001;BEELINE;1;ST;199,00;NE;199,00;5010232968011;;199,00\n"
        + "VVA TEST 1/1;999002;BIPA;1;ST;0,99;NE;0,99;5010232968028;;0,99\n"
        + "DUREX EXTRA SAFE 3 KOM;100628;DUREX;3;ST;4,10;NE;1,37;;5010232968028;4,10\n"
    )
    products = BipaCrawler().parse_csv(content, delimiter=";")
    assert [p.product_id for p in products] == ["100628"]


LEGACY_FIXTURE = (
    Path(__file__).parent / "fixtures" / "bipa" / "beli_manastir_legacy_20261211.csv"
)


def test_legacy_format_with_anchor_price_is_accepted():
    # Pre-2026-12-12 files start with "filiale;" and carry the reference
    # price as "anchor_price", not "base_price". They must still parse:
    # read_csv already recognises the legacy header, so a rejection here
    # comes from check_columns (base_price missing) or PRICE_MAP.
    crawler = BipaCrawler()
    text = LEGACY_FIXTURE.read_bytes().decode("iso-8859-2")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 3

    first = products[0]
    assert first.product == "DUREX EXTRA SAFE 3 KOM"
    assert first.price == Decimal("4.10")
    # anchor_price column -> anchor price field
    assert first.anchor_price == Decimal("4.10")
    assert first.barcode == "5010232968028"
    assert first.special_price is None

    promo = products[2]
    assert promo.price == Decimal("4.20")
    assert promo.special_price == Decimal("4.20")
    assert promo.anchor_price == Decimal("4.55")


def test_day_path_unchanged():
    assert BipaCrawler.DAY_PATH.format(date=datetime.date(2026, 12, 20)) == (
        "/price-list/csv/2026-12-20/"
    )
