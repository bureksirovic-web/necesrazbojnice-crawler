import datetime
import logging
import re
from csv import DictReader
from typing import Generator
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup

from common.barcodes import is_valid_ean
from common.test_articles import BIPA_TEST_ARTICLE_RE
from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


# Real GTIN lengths. is_valid_ean (common/barcodes.py) also passes 9-11 digit
# numbers whose check digit validates on the zero-extended form (e.g.
# 100000009 -> 00000100000009, payload sum 1, required check digit 9), which
# are not GTINs; folding them would put two distinct products on one global
# barcode key (parent ruling, round 5 of #721).
GTIN_LENGTHS = (8, 12, 13, 14)


def _is_gtin(value: str) -> bool:
    """Whether ``value`` is ASCII digits of a real GTIN length with a valid
    GS1 check digit (stricter than is_valid_ean, which also accepts 9-11
    digit numbers)."""
    return (
        len(value) in GTIN_LENGTHS
        and value.isascii()
        and value.isdigit()
        and is_valid_ean(value)
    )


class BipaCrawler(BaseCrawler):
    """
    Crawler for Bipa (drugstores).

    One index page links a CSV per store for each day still online. The file
    names carry the store's city and street without diacritics and without a
    separator between them, so the store details come from
    enrichment/stores.csv, keyed by the store code in the file name.

    Each CSV has a Croatian header line, then an English one. The Croatian
    header is ISO-8859-2 and the data rows are ISO-8859-2, so UTF-8 decoding
    fails and the file is decoded as ISO-8859-2. UTF-8 is tried first because
    rulebook 1584 (NN 132/2026) requires it. Rows are read from the English
    header, which is ASCII and so the same in both encodings.

    Since 2026-12-12 the English header starts with "article_name;" instead
    of "filiale;" (the store column was dropped; the store code lives only in
    the file name), "anchor_price" became "base_price", promo_name,
    anchor_date and availability were dropped, and net_quantity and
    ean_barcode were added. The pre-2026-12-12 header is still accepted.
    """

    CHAIN = "bipa"
    BASE_URL = "https://bipa.hr"
    INDEX_URL = BASE_URL + "/cjenici/"
    DAY_PATH = "/price-list/csv/{date:%Y-%m-%d}/"

    # [66498917936]_ProdavaonicaBeliManastirTrgSlobode39_P-7205_ROBA_18_20261125_0401.csv
    # "ROBA" is the goods list; a services list ("USLUGE") would not match.
    FILE_PATTERN = re.compile(r"_(P-\d+)_ROBA_(\d+)_\d{8}_(\d{4})\.csv$")

    ENGLISH_HEADER = "article_name;"
    # Pre-2026-12-12 format: the English header started with the store column.
    LEGACY_ENGLISH_HEADER = "filiale;"

    PRICE_MAP = {
        "price": ("retail_price", False),
        "unit_price": ("price_per_uom", False),
        # "Bazna cijena" (base price) is the reference price; it is
        # published as "base_price" since 2026-12-12 and as "anchor_price"
        # before. Both names map to the same field.
        "anchor_price": (["base_price", "anchor_price"], False),
    }

    FIELD_MAP = {
        "product": ("article_name", True),
        "product_id": ("code", True),
        "brand": ("brand", False),
        "quantity": ("net_quantity", False),  # published since 2026-12-12
        "unit": ("unit_of_measure", False),
        "barcode": ("barcode", False),
        # Not a Product field; folded into the barcode in fix_product_data
        # only when the barcode is empty or not a real GTIN, and the
        # ean_barcode itself is a real GTIN (_is_gtin). Published since
        # 2026-12-12.
        "ean_barcode": ("ean_barcode", False),
        "category": ("", False),
        "special_sale_type": ("promo_name", False),
        "anchor_price_date": ("anchor_date", False),
    }

    # promo_active is DA/NE. There is no separate special price.
    BOOL_MAP = {
        "on_special": ("promo_active", False),
        "available": ("availability", False),
    }

    # Without promo_active, sale prices would pass as regular prices.
    REQUIRED_COLUMNS = [
        "code",
        "article_name",
        "brand",
        "unit_of_measure",
        "retail_price",
        "promo_active",
        # "anchor_price" before 2026-12-12, "base_price" since
        ["base_price", "anchor_price"],
        "barcode",
    ]

    # Rulebook 1584 (NN 132/2026) requires neither availability nor the sale
    # name, and the unit price only "ako je primjenjivo".
    OPTIONAL_COLUMNS = [
        "price_per_uom",
        "promo_name",
        "anchor_date",
        "availability",
    ]

    # The "Sidrena cijena" header states no date; each row has one in anchor_date
    ANCHOR_PRICE_DATE = None

    # Beeline jewellery is listed in every store but was never available
    # (2026-11-17 to 11-25), and is half of all rows.
    NEVER_AVAILABLE_BRAND = "BEELINE"

    # cjena-hr#845 (S2, data): Bipa's internal point-of-sale test articles.
    # The anchored pattern and its measured evidence live in
    # common.test_articles (single source of truth, shared with the importer
    # chokepoint). keep_row adds the row-level safety signal: a real product
    # with a test-sounding name that Bipa marks dostupno survives.
    TEST_ARTICLE_RE = BIPA_TEST_ARTICLE_RE

    def __init__(self):
        super().__init__()
        self._skipped_zero_price = 0
        self._skipped_never_available = 0
        self._kept_never_available = 0
        self._skipped_test_article = 0
        self._ean_barcode_conflicts = 0

    def get_store_urls(self, date: datetime.date) -> dict[str, str]:
        """
        Find the CSV of each store for the date on the index page.

        Args:
            date: The date of the price lists

        Returns:
            CSV URL by store code; empty if the date has no price lists
        """
        content = self.fetch_text(self.INDEX_URL)
        day_path = self.DAY_PATH.format(date=date)

        latest: dict[str, tuple[tuple[str, int], str]] = {}
        soup = BeautifulSoup(content, "html.parser")
        for link in soup.select('a[href$=".csv"]'):
            url = urljoin(self.INDEX_URL, str(link["href"]))
            if day_path not in url:
                continue

            filename = unquote(url.rsplit("/", 1)[-1])
            m = self.FILE_PATTERN.search(filename)
            if not m:
                logger.warning(f"Skipping {filename}: unexpected file name")
                continue

            store_id, number, time = m.groups()
            version = (time, int(number))

            # A changed price list for the same day replaces the earlier one
            if store_id in latest:
                logger.info(f"Bipa {store_id} has more than one file for {date}")
                if version < latest[store_id][0]:
                    continue
            latest[store_id] = (version, url)

        return {store_id: url for store_id, (_, url) in latest.items()}

    def read_csv(self, text: str, delimiter: str = ",") -> DictReader:
        # Start at the English header. Without one, the header check in
        # parse_csv reports the missing columns.
        lines = text.splitlines()
        start = next(
            (
                i
                for i, line in enumerate(lines)
                if line.startswith((self.ENGLISH_HEADER, self.LEGACY_ENGLISH_HEADER))
            ),
            0,
        )
        return DictReader(lines[start:], delimiter=delimiter)

    def keep_row(self, row: dict[str, str]) -> bool:
        # Testers, coupons, free items
        if self.parse_price(row.get("retail_price"), required=False) == 0:
            self._skipped_zero_price += 1
            return False

        # cjena-hr#845: Bipa's internal POS test articles (see TEST_ARTICLE_RE).
        # Both conditions must hold: the name matches an anchored test-article
        # family AND the row is not explicitly marked available. Since
        # 2026-12-12 the file has no availability column, and missing
        # availability fails closed for these known-junk rows (NULL rows
        # survive the default shopper query, service/db/psql.py). Real
        # products with test-sounding names that Bipa marks dostupno are kept.
        name = (row.get("article_name") or "").strip()
        if (
            name
            and self.TEST_ARTICLE_RE.match(name)
            and self.parse_bool(row.get("availability")) is not True
        ):
            self._skipped_test_article += 1
            return False

        if (row.get("brand") or "").strip() == self.NEVER_AVAILABLE_BRAND:
            # Fail closed on missing availability, for the same reason.
            if self.parse_bool(row.get("availability")) is not True:
                self._skipped_never_available += 1
                return False
            self._kept_never_available += 1

        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)

        # Fold ean_barcode into barcode only when the barcode is empty or
        # not a real GTIN (short/internal code), and the ean_barcode itself
        # is a real GTIN (_is_gtin: GTIN length, ASCII digits, check digit);
        # a non-GTIN ean_barcode is ignored. When both are real GTINs and
        # differ, the row's own barcode wins (the importer
        # keys products by bare EAN globally, so overwriting would make two
        # products share one scanner identity) and the row is counted in
        # _ean_barcode_conflicts. An empty barcode falls through to the
        # synthesized chain code (base contract). The chain publishes
        # ean_barcode since 2026-12-12.
        ean = data.pop("ean_barcode", "")
        if ean and _is_gtin(ean):
            barcode = data["barcode"]
            if not barcode:
                data["barcode"] = ean
            elif not _is_gtin(barcode):
                data["barcode"] = ean
            elif barcode != ean:
                self._ean_barcode_conflicts += 1

        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published price
        # is the sale price, and the regular price is not published.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        store_urls = self.get_store_urls(date)
        if not store_urls:
            logger.info(f"No Bipa price list for {date}")
            return

        stores_never_available = 0
        for store_id, url in sorted(store_urls.items()):
            kept_before = self._kept_never_available
            try:
                content = self.fetch_text(url, encodings=["utf-8", "iso-8859-2"])
                products = self.parse_csv(content, delimiter=";")
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Error processing {url}: {e}", exc_info=True)
                continue

            if self._kept_never_available > kept_before:
                stores_never_available += 1

            store = self.get_mapped_store(store_id, f"Bipa {store_id}")
            store.items = products
            yield store

        logger.info(
            f"Bipa: skipped {self._skipped_zero_price} rows with price 0 "
            f"(testers, coupons, free items), {self._skipped_test_article} "
            f"internal test articles (cjena-hr#845) and "
            f"{self._skipped_never_available} unavailable "
            f"{self.NEVER_AVAILABLE_BRAND} rows; {self._ean_barcode_conflicts} "
            f"row(s) had a valid barcode and a different valid ean_barcode "
            f"(barcode kept)"
        )
        if self._kept_never_available:
            logger.warning(
                f"Bipa: {self._kept_never_available} {self.NEVER_AVAILABLE_BRAND} "
                f"row(s) in {stores_never_available} store(s) are explicitly "
                f"marked available and were kept. The crawler keeps only "
                f"available {self.NEVER_AVAILABLE_BRAND} rows (fail closed on "
                "missing availability) because the brand was never "
                "available; check whether that still holds."
            )


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = BipaCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
