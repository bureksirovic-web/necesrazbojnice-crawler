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
