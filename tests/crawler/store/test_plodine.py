"""Regression tests for the plodine file-name change of 2026-12-18.

From the 2026-12-18 price-list ZIP on, Plodine renamed the CSVs inside the
daily ZIP:

  - a numeric prefix "92510683607_" was added in front of the store type,
  - the publication timestamp at the end changed from DDMMYYYYHHMMSS
    ("_20052025014212.csv") to YYYYMMDD_HHMM ("_20261220_0333.csv"),
  - a "ROBA_<n>" marker was inserted before the timestamp,
  - the ZIP also carries KAFIC (coffee bar) files, which have no postcode
    and repeat the city label before the store id.

Before the fix, FILE_TIMESTAMP_PATTERN matched no file ("no timestamp in
filename") and every CSV was skipped, so the daily run logged
"plodine: exit 0, no data, discarded" from 2026-12-18 on (issue: shoppers
saw pre-2026-12-18 prices). The CSV column layout itself did not change:
the verbatim header and rows below are from the 2026-12-20 ZIP.
"""

import datetime
import io
import logging
from decimal import Decimal
from zipfile import ZipFile

from crawler.store.plodine import PlodineCrawler

# Verbatim from cjenici_20_12_2026_07_00_01.zip,
# 92510683607_HIPERMARKET_MARINICI_182A_51216_VISKOVO_001_ROBA_586_20261220_0330.csv
CSV_HEADER = (
    "Naziv proizvoda;Sifra proizvoda;Marka proizvoda;Neto kolicina;"
    "Jedinica mjere;MPC;Poseban oblik prodaje;Naziv posebnog oblika prodaje;"
    "Cijena po JM;Barkod;EAN barkod;Bazna cijena;Dostupno nedostupno;"
)
CSV_ROW = (
    "VODA DONAT 1 L POV.BOCA;010101;DONAT;1 L;KOM;1,11;NE;;1,11;;"
    "3838600253420;1,11;NEDOSTUPNO;"
)
CSV = CSV_HEADER + "\n" + CSV_ROW + "\n"

# Previous-day sentinel edition of the same store: distinct product id,
# price and availability, so selecting it instead of the requested date's
# file is detectable in the parsed products.
CSV_PREV_DAY = (
    CSV_HEADER
    + "\n"
    + (
        "VODA DONAT 1 L POV.BOCA;010199;DONAT;1 L;KOM;9,99;NE;;9,99;;"
        "3838600253420;9,99;DOSTUPNO;"
    )
    + "\n"
)

# Newer same-day edition of the supermarket 152 file, carrying the
# promotional-price column: distinct from the verbatim CSV above in price,
# unit price, special price and availability.
CSV_NEWER = (
    "Naziv proizvoda;Sifra proizvoda;Marka proizvoda;Neto kolicina;"
    "Jedinica mjere;MPC;Poseban oblik prodaje;Naziv posebnog oblika prodaje;"
    "MPC za vrijeme posebnog oblika prodaje;Cijena po JM;Barkod;EAN barkod;"
    "Bazna cijena;Dostupno nedostupno;\n"
    "VODA DONAT 1 L POV.BOCA;010101;DONAT;1 L;KOM;1,29;DA;AKCIJA;0,99;1,29;;"
    "3838600253420;1,29;DOSTUPNO;\n"
)

# Lower-sequence same-minute edition of the supermarket 152 file: distinct
# product id, price and availability from CSV_NEWER, so selecting it over
# the higher-sequence edition is detectable in the parsed products.
CSV_LOWER_SEQ = (
    CSV_HEADER
    + "\n"
    + (
        "VODA DONAT 1 L POV.BOCA;010158;DONAT;1 L;KOM;1,11;NE;;1,11;;"
        "3838600253420;1,11;NEDOSTUPNO;"
    )
    + "\n"
)

NEW_SUPERMARKET = (
    "92510683607_SUPERMARKET_ALOJZIJA_STEPINCA_201_32100_VINKOVCI_152"
    "_ROBA_584_20261220_0335.csv"
)
NEW_HIPERMARKET = (
    "92510683607_HIPERMARKET_MARINICI_182A_51216_VISKOVO_001_ROBA_586_20261220_0330.csv"
)
NEW_KAFIC = (
    "92510683607_KAFIC_BJELOVAR_KAFIC_PAKRACKA_ULICA_7_BJELOVAR_26"
    "_ROBA_33_20261220_0335.csv"
)
NEW_KAFIC_NO_ID = "92510683607_KAFIC_PRELOG_KAFIC_PRELOG_K128_ROBA_33_20261220_0335.csv"
# Supermarket 128 (Prelog), the store the KAFIC K128 id collided with.
NEW_SUPERMARKET_128 = (
    "92510683607_SUPERMARKET_DR_ZRINSKOG_10_42230_PRELOG_128_ROBA_33_20261220_0335.csv"
)
OLD_SUPERMARKET = (
    "SUPERMARKET_SJEVERNA_VEZNA_CESTA_31_35000_SLAVONSKI_BROD_022_6_20052025014212.csv"
)


def test_new_format_supermarket_filename():
    store = PlodineCrawler().parse_store_from_filename(NEW_SUPERMARKET)
    assert store is not None
    assert store.store_id == "152"
    assert store.store_type == "supermarket"
    assert store.city == "Vinkovci"
    assert store.zipcode == "32100"
    assert store.street_address == "Alojzija Stepinca 201"
    assert store.name == "Plodine Vinkovci"


def test_new_format_hipermarket_filename():
    store = PlodineCrawler().parse_store_from_filename(NEW_HIPERMARKET)
    assert store is not None
    assert store.store_id == "001"
    assert store.store_type == "hipermarket"
    assert store.city == "Viskovo"
    assert store.zipcode == "51216"
    assert store.street_address == "Marinici 182A"


def test_kafic_filenames_skipped(caplog):
    """Cafe (KAFIC) price lists are not imported: each verbatim KAFIC file
    name is skipped with no Store, and exactly one INFO line names it."""
    crawler = PlodineCrawler()
    with caplog.at_level(logging.INFO, logger="crawler.store.plodine"):
        assert crawler.parse_store_from_filename(NEW_KAFIC) is None
        assert crawler.parse_store_from_filename(NEW_KAFIC_NO_ID) is None
    skipped = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and "KAFIC" in record.getMessage()
    ]
    assert len(skipped) == 2
    assert any(NEW_KAFIC in message for message in skipped)
    assert any(NEW_KAFIC_NO_ID in message for message in skipped)


def test_kafic_k128_does_not_collide_with_supermarket_128():
    """A listing holding the supermarket 128 (Prelog) file and the KAFIC
    K128 file yields exactly one group, store 128, holding the supermarket
    file only."""
    crawler = PlodineCrawler()
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zip_fp:
        zip_fp.writestr(NEW_SUPERMARKET_128, CSV)
        zip_fp.writestr(NEW_KAFIC_NO_ID, CSV)
    buf.seek(0)
    with ZipFile(buf) as zip_fp:
        groups = crawler.select_files(zip_fp, datetime.date(2026, 12, 20))
        assert list(groups) == ["128"]
        assert len(groups["128"]) == 1
        assert groups["128"][0].info.filename == NEW_SUPERMARKET_128
        store = crawler.parse_store_files(zip_fp, groups["128"])
    assert store is not None
    assert store.store_id == "128"
    assert store.store_type == "supermarket"
    assert store.city == "Prelog"


def test_old_format_filename_still_parses():
    store = PlodineCrawler().parse_store_from_filename(OLD_SUPERMARKET)
    assert store is not None
    assert store.store_id == "022"
    assert store.city == "Slavonski Brod"
    assert store.zipcode == "35000"


def test_timestamp_new_and_old_formats():
    crawler = PlodineCrawler()
    assert crawler.parse_file_timestamp(NEW_HIPERMARKET) == datetime.datetime(
        2026, 12, 20, 3, 30
    )
    assert crawler.parse_file_timestamp(OLD_SUPERMARKET) == datetime.datetime(
        2025, 5, 20, 1, 42, 12
    )


def test_select_files_and_parse_new_format_zip():
    """The 2026-12-20 shape end to end: only the requested date's file is
    used, and its rows parse into products."""
    crawler = PlodineCrawler()
    prev_day_name = NEW_SUPERMARKET.replace("20261220_0335", "20261219_0335")
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zip_fp:
        zip_fp.writestr(NEW_SUPERMARKET, CSV)
        # Previous-day file of the same store, distinct content: must be skipped.
        zip_fp.writestr(prev_day_name, CSV_PREV_DAY)
    buf.seek(0)
    with ZipFile(buf) as zip_fp:
        groups = crawler.select_files(zip_fp, datetime.date(2026, 12, 20))
        assert list(groups) == ["152"]
        assert [f.info.filename for f in groups["152"]] == [NEW_SUPERMARKET]
        store = crawler.parse_store_files(zip_fp, groups["152"])
        # Requesting the previous day selects only the previous-day file:
        # a removed date filter would keep the newer 12-20 file too.
        groups_19 = crawler.select_files(zip_fp, datetime.date(2026, 12, 19))
        assert [f.info.filename for f in groups_19["152"]] == [prev_day_name]
    assert store is not None
    assert store.store_id == "152"
    assert len(store.items) == 1
    product = store.items[0]
    # The requested date's sentinel row (010101, 1,11, NEDOSTUPNO), not the
    # previous-day one (010199, 9,99, DOSTUPNO).
    assert product.product == "VODA DONAT 1 L POV.BOCA"
    assert product.product_id == "010101"
    assert product.price == Decimal("1.11")
    assert product.unit_price == Decimal("1.11")
    assert product.available is False


def test_same_day_newest_edition_wins():
    """Two editions of the same store on the requested date (the ZIP also
    carries intra-day updates): the group keeps both, newest first, and the
    newer edition's rows are the ones parsed."""
    crawler = PlodineCrawler()
    older_name = NEW_SUPERMARKET  # _20261220_0335
    newer_name = NEW_SUPERMARKET.replace("20261220_0335", "20261220_0915")
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zip_fp:
        # Written oldest first on purpose: the group order must come from the
        # timestamps, not the ZIP order.
        zip_fp.writestr(older_name, CSV)
        zip_fp.writestr(newer_name, CSV_NEWER)
    buf.seek(0)
    with ZipFile(buf) as zip_fp:
        groups = crawler.select_files(zip_fp, datetime.date(2026, 12, 20))
        assert [f.info.filename for f in groups["152"]] == [newer_name, older_name]
        store = crawler.parse_store_files(zip_fp, groups["152"])
    assert store is not None
    assert store.store_id == "152"
    assert len(store.items) == 1
    product = store.items[0]
    # The newer edition's row (1,29 / 0,99 / DOSTUPNO); the older one would
    # give 1,11 / no special price / NEDOSTUPNO.
    assert product.product == "VODA DONAT 1 L POV.BOCA"
    assert product.product_id == "010101"
    assert product.price == Decimal("1.29")
    assert product.unit_price == Decimal("1.29")
    assert product.special_price == Decimal("0.99")
    assert product.available is True


def test_same_minute_higher_roba_sequence_wins():
    """Two editions of the same store within the same minute (new-format
    timestamps carry minute resolution only): the numeric ROBA sequence
    orders them, the higher sequence being the newer edition — even when
    the lower sequence was written first in the ZIP."""
    crawler = PlodineCrawler()
    lower_name = NEW_SUPERMARKET  # _ROBA_584_20261220_0335
    higher_name = NEW_SUPERMARKET.replace("_ROBA_584_", "_ROBA_585_")
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zip_fp:
        # Lower sequence written first: minute-only sorting would keep it
        # as the newest (stable sort preserves ZIP order on ties).
        zip_fp.writestr(lower_name, CSV_LOWER_SEQ)
        zip_fp.writestr(higher_name, CSV_NEWER)
    buf.seek(0)
    with ZipFile(buf) as zip_fp:
        groups = crawler.select_files(zip_fp, datetime.date(2026, 12, 20))
        assert [f.info.filename for f in groups["152"]] == [higher_name, lower_name]
        store = crawler.parse_store_files(zip_fp, groups["152"])
    assert store is not None
    assert store.store_id == "152"
    assert len(store.items) == 1
    product = store.items[0]
    # The higher-sequence edition's row (010101, 1,29 / 0,99 / DOSTUPNO);
    # the lower-sequence one would give 010158, 1,11 / no special price /
    # NEDOSTUPNO.
    assert product.product_id == "010101"
    assert product.price == Decimal("1.29")
    assert product.unit_price == Decimal("1.29")
    assert product.special_price == Decimal("0.99")
    assert product.available is True
