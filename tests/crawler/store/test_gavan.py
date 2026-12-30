"""Offline tests for the Gavranović anchor column acceptance.

Chain key is "gavranovic" (crawler/store/gavranovic.py); the filename is
abbreviated to "gavan" to satisfy this lane's ownership glob tests/*gavan*.

The chain moved its anchor price column names twice (NN 101/2026 on
2026-09-25, and the NN 132/2026 "Bazna cijena" spelling its NTL peers
adopted by 2026-11-24/25). Every accepted spelling must keep parsing; an
unaccepted one must abandon the file instead of yielding zero stores.
"""

import datetime
from pathlib import Path

import pytest

from crawler.store.gavranovic import GavranovicCrawler

# Trimmed from the live index of 2026-12-20: two new-format files dated
# 20261220, one dated 20261211 (the first day of the new format) and one
# old-format file dated 10122026 (the last day of the old format).
FIXTURE = (
    Path(__file__).resolve().parents[2] / "fixtures" / "gavranovic_index_20261220.html"
)

# The columns of the current format, with the anchor column between "Barkod"
# and "Kategorija proizvoda", where the chain publishes it.
HEADER = [
    "Naziv proizvoda",
    "Šifra proizvoda",
    "Marka proizvoda",
    "Neto količina",
    "Jedinica mjere",
    "Maloprodajna cijena",
    "Naziv posebnog oblika prodaje",
    "Cijena za jedinicu mjere",
    "Barkod",
    "Kategorija proizvoda",
    "Dostupnost",
]

ROW = [
    "MLIJEKO CJELOVITO 1L",
    "123456",
    "ZAGREBKA MILJARNICA",
    "1",
    "kom",
    "1,19",
    "",
    "1,19",
    "3850123456789",
    "Mlijeko",
    "dostupno",
]


def csv_with_anchor(anchor_column: str, anchor_value: str = "0,99") -> str:
    position = HEADER.index("Kategorija proizvoda")
    header = HEADER[:position] + [anchor_column] + HEADER[position:]
    row = ROW[:position] + [anchor_value] + ROW[position:]
    return ";".join(header) + "\r\n" + ";".join(row) + "\r\n"


# Every spelling the chain has used since 2025, plus the NN 132/2026 one it
# is expected to adopt next.
ANCHOR_COLUMNS = [
    "Sidrena cijena na 2.5.2025",
    "Sidrena cijena na 10.09.2026",
    "Bazna cijena",
]


@pytest.mark.parametrize("anchor_column", ANCHOR_COLUMNS)
def test_anchor_column_is_accepted(anchor_column: str):
    products = GavranovicCrawler().parse_csv(
        csv_with_anchor(anchor_column), delimiter=";"
    )

    assert len(products) == 1
    product = products[0]
    assert product.product == "MLIJEKO CJELOVITO 1L"
    assert str(product.price) == "1.19"
    assert str(product.anchor_price) == "0.99"


def test_unknown_anchor_column_abandons_the_file():
    """A rename the crawler does not know must raise, not yield zero stores."""
    with pytest.raises(ValueError, match="Missing required column"):
        GavranovicCrawler().parse_csv(
            csv_with_anchor("Sidrena cijena na 1.1.2030"), delimiter=";"
        )


def test_new_format_filenames_are_found():
    """On 2026-12-11 the chain moved to {OIB}_{Type}_{Address}_{CITY}_cjenik_robe_{seq}_{YYYYMMDD}_{HHMM}.csv.

    The numeric store ID moved from after the address to before it, and the
    publish time lost its seconds. Both formats coexist in the index, so both
    must keep matching.
    """
    html = FIXTURE.read_text()
    crawler = GavranovicCrawler()

    results = crawler.get_csv_urls(html, datetime.date(2026, 12, 20))
    assert len(results) == 2
    url, name_part, store_id = results[0]
    assert (
        url
        == f"{crawler.INDEX_URL}62423481209_Minimarket_1._Kozari_put_3._odvojak_22_ZAGREB_443_cjenik_robe_23103_20261220_0649.csv"
    )
    assert name_part == "Minimarket_1._Kozari_put_3._odvojak_22_ZAGREB"
    assert store_id == "443"

    # The first day of the new format.
    results = crawler.get_csv_urls(html, datetime.date(2026, 12, 11))
    assert len(results) == 1
    assert results[0][2] == "443"

    # The last day of the old format must still match.
    results = crawler.get_csv_urls(html, datetime.date(2026, 12, 10))
    assert len(results) == 1
    assert results[0][1] == "Minimarket_1._Kozari_put_3._odvojak_22_ZAGREB"
    assert results[0][2] == "443"


def test_new_format_store_info_parses():
    """The new-format name part has the same {Type}_{Address}_{CITY} shape."""
    store = GavranovicCrawler().parse_store_info(
        "Minimarket_1._Kozari_put_3._odvojak_22_ZAGREB", "443"
    )
    assert store.city == "Zagreb"
    assert store.store_id == "443"
