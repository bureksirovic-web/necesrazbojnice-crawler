"""Parser tests for the Hoću knjigu price-list adapter (issue #535).

Three fixtures are real leading excerpts of the published per-store CSVs
from https://hocuknjigu.hr/cjenici: the P04 Jankomir33 Zagreb Susedgrad
file of 2026-12-01 and the P11 Putbrodarice6 Split file of 2026-12-07
(fetched 2026-12-08, header + 300 rows each), and NEW_FIXTURE, the
leading 150 rows of the P07 file of 2026-12-19 (the new CSV format) plus
its first three DA rows from further down the file (fetched 2026-12-20:
153 data rows, 152 products — not 300). See adapter-hocu-knjigu-report.md
for the trimming note and the measurements on the full files.

The import proof at the bottom uses the scratch-DB pattern
(tests/_db_provision.py): a private database + role, the upstream schema,
the real importer, and row counts read back. NEVER the live cjena DB.
"""

import asyncio
import importlib
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.hocu_knjigu import HocuKnjiguCrawler
from crawler.store.models import Store

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "hocu_knjigu"
EVIDENCE = Path(__file__).resolve().parents[3] / "evidence" / "adapter-hocu-knjigu"

P04_FIXTURE = FIXTURES / "hocu_knjigu_p04_20261201_leading.csv"
P11_FIXTURE = FIXTURES / "hocu_knjigu_p11_20261207_leading.csv"
NEW_FIXTURE = FIXTURES / "hocu_knjigu_p07_20261219_newformat.csv"
INDEX_EVIDENCE = EVIDENCE / "cjenici_index_20261208.html"
INDEX_NEW = EVIDENCE / "cjenici_index_20261220_details.html"


def load_fixture(path: Path) -> str:
    # The published files are UTF-8 without BOM, semicolon-separated, CRLF.
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def crawler() -> HocuKnjiguCrawler:
    return HocuKnjiguCrawler()


@pytest.mark.parametrize("fixture", [P04_FIXTURE, P11_FIXTURE], ids=["p04", "p11"])
def test_parse_fixture(crawler: HocuKnjiguCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")

    # The excerpt keeps the file's first 300 rows; the placeholder row
    # (whitespace-only name, Šifra 100000) is skipped by keep_row.
    assert len(products) == 299
    for product in products:
        assert product.product_id
        assert product.product.strip()
        assert product.unit == "KOM"
        # Every published row has a price and an anchor price (measured on
        # the full files: blanks only in a handful of rows, never price).
        assert product.price is not None and product.price > 0
        # No anchor date is stated anywhere in the file, so it stays empty.
        assert product.anchor_price_date is None
        # The file publishes availability on every row (dostupno/nedostupno).
        assert product.available is True or product.available is False


@pytest.mark.parametrize("fixture", [P04_FIXTURE, P11_FIXTURE], ids=["p04", "p11"])
def test_availability_flags(crawler: HocuKnjiguCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    # The full files publish both values; the excerpts must contain both too.
    assert any(p.available is True for p in products)
    assert any(p.available is False for p in products)
    assert all(p.available is not None for p in products)


@pytest.mark.parametrize("fixture", [P04_FIXTURE, P11_FIXTURE], ids=["p04", "p11"])
def test_unit_price_falls_back_to_price(crawler: HocuKnjiguCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    # "Cijena za jedinicu mjere" is empty on every row of the measured
    # files, so unit_price falls back to the published price (base class).
    for product in products:
        assert product.unit_price == product.price


def test_known_row_values(crawler: HocuKnjiguCrawler):
    """Exact values of rows present in both real files."""
    products = crawler.parse_csv(load_fixture(P04_FIXTURE), delimiter=";")
    by_id = {p.product_id: p for p in products}

    # A regular, unavailable row (the first named row of the file).
    regular = by_id["100001"]
    assert regular.product == "Boka Kotorska od kampanela do kampanela !!"
    assert regular.brand == "AGM d.o.o."
    assert regular.price == Decimal("35.84")
    assert regular.anchor_price == Decimal("35.84")
    assert regular.barcode == "9789531743983"
    assert regular.available is False
    assert regular.special_price is None
    assert regular.special_sale_type is None


def test_sale_rows_mirror_price(crawler: HocuKnjiguCrawler):
    # One price column plus a DA/NE flag: on DA rows the published price is
    # the sale price (same handling as Pevex and Emmezeta). The excerpt's
    # first 300 rows contain no DA row (measured), so the flag is exercised
    # on a row shaped exactly like the real DA rows of the full files.
    row = {
        "Naziv proizvoda": "Šalica For him set",
        "Šifra artikla": "101752",
        "Marka proizvoda": "",
        "Jedinica mjere": "KOM",
        "Cijena za jedinicu mjere": "",
        "Maloprodajna cijena": "6,37",
        "Posebni oblik prodaje": "DA",
        "Naziv posebnog oblika prodaje": "Trajno sniženje-igračke i dar",
        "Dodatna / sidrena cijena": "10,62",
        "Barkod": "3856005148233",
        "Dostupnost": "nedostupno",
    }
    header = ";".join(row)
    values = ";".join(str(v) for v in row.values())
    products = crawler.parse_csv(f"{header}\n{values}\n", delimiter=";")
    assert len(products) == 1
    product = products[0]
    assert product.price == Decimal("6.37")
    assert product.special_price == Decimal("6.37")
    assert product.anchor_price == Decimal("10.62")
    assert product.special_sale_type == "Trajno sniženje-igračke i dar"
    assert product.available is False


def test_keep_row_skips_nameless_placeholder(crawler: HocuKnjiguCrawler):
    # The full files carry a placeholder row (Šifra 100000) whose name is
    # whitespace; it is dropped before parsing.
    row = {"Naziv proizvoda": "   ", "Šifra artikla": "100000"}
    assert crawler.keep_row(row) is False
    assert crawler.keep_row({"Naziv proizvoda": "Boka", "Šifra artikla": "1"}) is True


def test_keep_row_new_format(crawler: HocuKnjiguCrawler):
    # The 2026-12-19 files renamed the columns and the placeholder row:
    # the placeholder keeps Šifra 100000 but its name is no longer
    # whitespace (measured 2026-12-20: "tian"), so the Šifra identifies it.
    assert crawler.keep_row({"Naziv robe": "   ", "Šifra robe": "100000"}) is False
    assert crawler.keep_row({"Naziv robe": "tian", "Šifra robe": "100000"}) is False
    assert (
        crawler.keep_row({"Naziv robe": "Boka Kotorska", "Šifra robe": "100001"})
        is True
    )


def test_keep_row_padded_placeholder(crawler: HocuKnjiguCrawler):
    # The base parser strips product_id before barcode synthesis
    # (base.py _field_specs), so keep_row must compare the STRIPPED Šifra:
    # a padded "100000 " otherwise passes the guard and the "tian"
    # placeholder (5,31) is imported as a product with the synthesized
    # barcode hocu_knjigu:100000.
    assert crawler.keep_row({"Naziv robe": "tian", "Šifra robe": "100000 "}) is False
    assert crawler.keep_row({"Naziv robe": "tian", "Šifra artikla": " 100000"}) is False
    # A padded real ID is not the placeholder.
    assert crawler.keep_row({"Naziv robe": "Boka", "Šifra robe": "100001 "}) is True


def test_padded_placeholder_row_not_parsed(crawler: HocuKnjiguCrawler):
    # End-to-end: padding the placeholder row's Šifra in the real new-format
    # fixture must not add the "tian" row to the parsed products.
    text = load_fixture(NEW_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(";")
    sifra_at = columns.index("Šifra robe")
    padded = rows[0].split(";")
    padded[sifra_at] = f"{padded[sifra_at]} "
    rows[0] = ";".join(padded)
    products = crawler.parse_csv("\n".join([header, *rows]), delimiter=";")
    assert len(products) == 152
    assert all(p.product != "tian" for p in products)


def test_parse_new_format_fixture(crawler: HocuKnjiguCrawler):
    """The 2026-12-19 format: renamed columns, Bazna cijena, no Dostupnost.

    Fixture: leading 150 rows of the live P07 file of 2026-12-19 (fetched
    2026-12-20) plus its first three DA rows from further down the file.
    """
    products = crawler.parse_csv(load_fixture(NEW_FIXTURE), delimiter=";")

    # 153 data rows minus the Šifra-100000 placeholder row.
    assert len(products) == 152

    first = products[0]
    assert first.product_id == "100001"
    assert first.product == "Boka Kotorska od kampanela do kampanela !!"
    assert first.price == Decimal("35.84")
    assert first.barcode == "9789531743983"
    assert first.unit == "KOM"
    # On a NE row the new "Bazna cijena" equals the published price.
    assert first.anchor_price == Decimal("35.84")
    # The new format publishes no availability column.
    assert first.available is None
    # Brand and quantity pins (issue #744): the fixture's first product row
    # is "Boka Kotorska ...;100001;AGM d.o.o.;;KOM;..." — the brand comes
    # from "Marka robe", and "Neto količina" is empty on all 152 product
    # rows (measured 2026-12-20), so the parsed quantity stays empty.
    assert first.brand == "AGM d.o.o."
    assert first.quantity == ""
    # "Cijena za jedinicu mjere" is empty on every row of the fixture
    # (measured), so unit_price must equal the published price.
    for product in products:
        assert product.unit_price == product.price

    da = [p for p in products if p.special_price is not None]
    assert len(da) == 3
    # As before: on a DA row the published price IS the sale price.
    assert all(p.special_price == p.price for p in da)
    # The exact published DA prices, so an incorrect price mapping fails.
    assert [p.price for p in da] == [
        Decimal("6.37"),
        Decimal("1.22"),
        Decimal("5.04"),
    ]
    # "Bazna cijena" carries the pre-sale price on DA rows.
    assert [p.anchor_price for p in da] == [
        Decimal("10.62"),
        Decimal("6.09"),
        Decimal("25.20"),
    ]


def test_parse_quantity_new_format(crawler: HocuKnjiguCrawler):
    # "Neto količina" is empty on the measured rows of the 2026-12-19
    # files (pinned empty above); a row publishing a quantity must keep it
    # as published. Row shaped like the new-format file (issue #744).
    row = {
        "Naziv robe": "Boka Kotorska od kampanela do kampanela !!",
        "Šifra robe": "100001",
        "Marka robe": "AGM d.o.o.",
        "Neto količina": "0,5 L",
        "Jedinica mjere": "KOM",
        "Maloprodajna cijena": "35,84",
        "Posebni oblik prodaje": "NE",
        "Cijena za jedinicu mjere": "",
        "Barkod": "9789531743983",
        "EAN barkod": "9789531743983",
        "Bazna cijena": "35,84",
    }
    header = ";".join(row)
    values = ";".join(str(v) for v in row.values())
    products = crawler.parse_csv(f"{header}\n{values}\n", delimiter=";")
    assert len(products) == 1
    assert products[0].quantity == "0,5 L"


def test_index_details_markup(crawler: HocuKnjiguCrawler, monkeypatch):
    # The redesigned index (measured 2026-12-20) puts the day id on the
    # <h2> inside a <details>, not on a section[aria-labelledby]. The
    # evidence page carries the full blocks of 2026-12-19 and 2026-12-18.
    html = INDEX_NEW.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    entries = crawler.get_index(date(2026, 12, 19))
    assert len(entries) == 12
    # Exact code -> URL pairing for every entry (review #737 follow-up):
    # the codes alone and a common filename suffix do not pin which store
    # gets which file. URLs read off the evidence page above.
    assert {code: url for code, _name, url in entries} == {
        "P02": "https://hocuknjigu.hr/getmedia/8090757f-23c6-48a6-a00d-f8426b7c791f/"
        "97838993800_PRODAVAONICA_SVETIDUH6_ZAGREB_P02_ROBA_01_20261219_0730.CSV",
        "P04": "https://hocuknjigu.hr/getmedia/bc9dc159-ad84-4c72-a2be-b665a4582889/"
        "97838993800_PRODAVAONICA_JANKOMIR33_ZAGREBSUSEDGRAD_P04_ROBA_01_20261219_0730.CSV",
        "P05": "https://hocuknjigu.hr/getmedia/7667cee6-2a71-4b61-b467-c2697972fa1b/"
        "97838993800_PRODAVAONICA_SLAVONSKAAVENIJA11D_ZAGREB_P05_ROBA_01_20261219_0730.CSV",
        "P06": "https://hocuknjigu.hr/getmedia/83752789-11b2-4944-a343-44ea43fe4af1/"
        "97838993800_PRODAVAONICA_VICEVUKOVA6_ZAGREB_P06_ROBA_01_20261219_0730.CSV",
        "P07": "https://hocuknjigu.hr/HocuKnjigu/media/Cjenici/cjenici/2026-12-19/"
        "97838993800_PRODAVAONICA_AVENIJAVHOLJEVCA62_ZAGREBSLOBO%c5%a0TINA_"
        "P07_ROBA_01_20261219_0730.CSV",
        "P08": "https://hocuknjigu.hr/HocuKnjigu/media/Cjenici/cjenici/2026-12-19/"
        "97838993800_PRODAVAONICA_GAJEVA17_VARA%c5%bdDIN_P08_ROBA_01_20261219_0730.CSV",
        "P09": "https://hocuknjigu.hr/getmedia/493fb3b1-89ce-4cee-b8c9-6cf179fded99/"
        "97838993800_PRODAVAONICA_JPKAMOVA81A_RIJEKA_P09_ROBA_01_20261219_0730.CSV",
        "P10": "https://hocuknjigu.hr/getmedia/43bf3785-bc4d-4911-b4b7-500aba3e27bc/"
        "97838993800_PRODAVAONICA_ULICAAKCIJEMASLENICA1_ZADAR_P10_ROBA_01_20261219_0730.CSV",
        "P11": "https://hocuknjigu.hr/getmedia/27d96518-c04f-4b43-9e9b-7ab6aae45978/"
        "97838993800_PRODAVAONICA_PUTBRODARICE6_SPLIT_P11_ROBA_01_20261219_0730.CSV",
        "P12": "https://hocuknjigu.hr/getmedia/74781f7b-6910-47fb-ad6a-1f72561b6d34/"
        "97838993800_PRODAVAONICA_VUKOVARSKAULICA207_SPLIT_P12_ROBA_01_20261219_0730.CSV",
        "P13": "https://hocuknjigu.hr/getmedia/3c61bc3e-6cd0-4bdf-b7e7-4d70f1416fc8/"
        "97838993800_PRODAVAONICA_STOJA14A_PULA(POLA)_P13_ROBA_01_20261219_0730.CSV",
        "P14": "https://hocuknjigu.hr/getmedia/98efa99e-bcfc-4a91-aa73-2b373d574225/"
        "97838993800_PRODAVAONICA_NOVAVES17_ZAGREB_P14_ROBA_01_20261219_0730.CSV",
    }
    # The day before is on the page too and must not leak in.
    prev = crawler.get_index(date(2026, 12, 18))
    assert len(prev) == 12
    # Pin (issue #744): every 2026-12-18 URL carries its own date and its
    # own store code (measured on the evidence page), and the day carries
    # the same 12 store codes as 2026-12-19.
    for code, _name, url in prev:
        assert "_20261218_" in url
        assert f"_{code}_" in url
    assert {code for code, _n, _u in prev} == {code for code, _n, _u in entries}
    with pytest.raises(ValueError, match="No Hoću knjigu price lists listed"):
        crawler.get_index(date(2026, 12, 20))


def test_index_link_scoped_to_store_block(crawler: HocuKnjiguCrawler, monkeypatch):
    # A store block without an anchor must not borrow the NEXT block's CSV
    # URL: find_next("a") scans the rest of the document, so P07 would be
    # assigned P08's file and get_store_prices would give P08's prices to
    # P07. Blocks are the per-store <div> wrappers of the evidence page.
    html = (
        "<html><body><details><summary>"
        '<h2 id="day-20261219">2026-12-19</h2></summary><div>'
        '<div class="py-4">'
        "<h3>PRODAVAONICA: AVENIJAVHOLJEVCA62, "
        "ZAGREBSLOBO&#x160;TINA (P07)</h3>"
        "<ul><li><span>P07_ROBA_01_20261219_0730.CSV</span></li></ul>"
        "</div>"
        '<div class="py-4">'
        "<h3>PRODAVAONICA: GAJEVA17, VARA&#x17D;DIN (P08)</h3>"
        '<ul><li><a href="/HocuKnjigu/media/Cjenici/cjenici/2026-12-19/'
        'P08_ROBA_01_20261219_0730.CSV">Preuzmi CSV</a></li></ul>'
        "</div>"
        "</div></details></body></html>"
    )
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    entries = crawler.get_index(date(2026, 12, 19))
    # P07 (no anchor in its own block) is skipped, not given P08's URL.
    assert [code for code, _, _ in entries] == ["P08"]
    assert entries[0][2] == (
        "https://hocuknjigu.hr/HocuKnjigu/media/Cjenici/cjenici/"
        "2026-12-19/P08_ROBA_01_20261219_0730.CSV"
    )


def test_index_guard_skips_block_whose_link_has_foreign_store_code(
    crawler: HocuKnjiguCrawler, monkeypatch
):
    # Guard (issue #744): the file name carries the store's own code. If
    # the page layout changes again and a block's link points at another
    # store's file, the block is skipped with a warning instead of getting
    # the foreign file — here P07's own anchor points at a P08 file.
    html = (
        "<html><body><details><summary>"
        '<h2 id="day-20261219">2026-12-19</h2></summary><div>'
        '<div class="py-4">'
        "<h3>PRODAVAONICA: AVENIJAVHOLJEVCA62, "
        "ZAGREBSLOBO&#x160;TINA (P07)</h3>"
        '<ul><li><a href="/HocuKnjigu/media/Cjenici/cjenici/2026-12-19/'
        'P08_ROBA_01_20261219_0730.CSV">Preuzmi CSV</a></li></ul>'
        "</div>"
        '<div class="py-4">'
        "<h3>PRODAVAONICA: GAJEVA17, VARA&#x17D;DIN (P08)</h3>"
        '<ul><li><a href="/HocuKnjigu/media/Cjenici/cjenici/2026-12-19/'
        'P08_ROBA_01_20261219_0730.CSV">Preuzmi CSV</a></li></ul>'
        "</div>"
        "</div></details></body></html>"
    )
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    entries = crawler.get_index(date(2026, 12, 19))
    # P07 is skipped (its link carries P08's code), not given P08's file.
    assert [code for code, _, _ in entries] == ["P08"]


def test_index_guard_checks_file_name_not_url_path(
    crawler: HocuKnjiguCrawler, monkeypatch
):
    # Review #763 round 1: the guard checks the FILE NAME for _<code>_,
    # not the whole URL. A P07 block whose link runs through a _P07_
    # directory path to a P08 file must be skipped, not import P08's
    # prices as P07.
    html = (
        "<html><body><details><summary>"
        '<h2 id="day-20261219">2026-12-19</h2></summary><div>'
        '<div class="py-4">'
        "<h3>PRODAVAONICA: AVENIJAVHOLJEVCA62, "
        "ZAGREBSLOBO&#x160;TINA (P07)</h3>"
        '<ul><li><a href="/HocuKnjigu/media/Cjenici/_P07_/2026-12-19/'
        'P08_ROBA_01_20261219_0730.CSV">Preuzmi CSV</a></li></ul>'
        "</div>"
        '<div class="py-4">'
        "<h3>PRODAVAONICA: GAJEVA17, VARA&#x17D;DIN (P08)</h3>"
        '<ul><li><a href="/HocuKnjigu/media/Cjenici/cjenici/2026-12-19/'
        'P08_ROBA_01_20261219_0730.CSV">Preuzmi CSV</a></li></ul>'
        "</div>"
        "</div></details></body></html>"
    )
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    entries = crawler.get_index(date(2026, 12, 19))
    # P07 is skipped: _P07_ is only in the directory path, its FILE is P08's.
    assert [code for code, _, _ in entries] == ["P08"]


def test_barcode_fallback_for_unnamed_barcode_rows(crawler: HocuKnjiguCrawler):
    # A named row with an empty barcode gets "hocu_knjigu:<product_id>".
    # The full files have 4 such rows (measured), e.g. "Poklon bon Hoću
    # knjigu" (POKLON BON); the excerpt's first 300 rows contain none, so
    # the fallback is exercised on a row shaped like them.
    text = load_fixture(P04_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(";")
    barcode_at = columns.index("Barkod")
    rows[1] = ";".join(
        "" if i == barcode_at else v for i, v in enumerate(rows[1].split(";"))
    )
    products = crawler.parse_csv("\n".join([header, *rows]), delimiter=";")
    assert products[0].barcode == f"hocu_knjigu:{products[0].product_id}"


def test_barcode_falls_back_to_ean_barkod(crawler: HocuKnjiguCrawler):
    # From the 2026-12-19 files on, the CSV carries BOTH "Barkod" and
    # "EAN barkod"; a row may leave "Barkod" empty with the barcode in
    # "EAN barkod". The base parser stops at the first present column name,
    # so the adapter coalesces per row. Row shaped like the new-format file.
    row = {
        "Naziv robe": "Boka Kotorska od kampanela do kampanela !!",
        "Šifra robe": "100001",
        "Marka robe": "AGM d.o.o.",
        "Neto količina": "",
        "Jedinica mjere": "KOM",
        "Maloprodajna cijena": "35,84",
        "Posebni oblik prodaje": "NE",
        "Cijena za jedinicu mjere": "",
        "Barkod": "",
        "EAN barkod": "9789531743983",
        "Bazna cijena": "35,84",
    }
    header = ";".join(row)
    values = ";".join(str(v) for v in row.values())
    products = crawler.parse_csv(f"{header}\n{values}\n", delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "9789531743983"


def test_missing_required_column_abandons_file(crawler: HocuKnjiguCrawler):
    # A file without the anchor price column is a breaking format change.
    text = load_fixture(P04_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(";")
    kept = [c for c in columns if c != "Dodatna / sidrena cijena"]
    broken = ";".join(kept) + "\n" + "\n".join(rows)

    with pytest.raises(ValueError, match="sidrena"):
        crawler.parse_csv(broken, delimiter=";")


def test_index_lists_files_for_the_date(crawler: HocuKnjiguCrawler, monkeypatch):
    # The real index page fetched 2026-12-08 (evidence file); get_index is
    # fed it without network.
    content = INDEX_EVIDENCE.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: content)

    entries = crawler.get_index(date(2026, 12, 7))
    assert len(entries) == 12  # 12 stores listed for the day
    codes = {code for code, _name, _url in entries}
    assert codes == {
        "P02",
        "P04",
        "P05",
        "P06",
        "P07",
        "P08",
        "P09",
        "P10",
        "P11",
        "P12",
        "P13",
        "P14",
    }
    # Pin (issue #744): every entry's URL carries its own store code and
    # the DDMMYYYY date of the file (measured on the evidence page: all 12
    # URLs of the day, e.g. "..._P07_01_07122026_0730.CSV").
    for code, _name, url in entries:
        assert f"_{code}_" in url
        assert "07122026" in url

    with pytest.raises(ValueError, match="No Hoću knjigu price lists"):
        crawler.get_index(date(2026, 1, 1))


def test_build_store(crawler: HocuKnjiguCrawler):
    store = crawler.build_store(
        "P04", "JANKOMIR33, ZAGREBSUSEDGRAD", "https://example.invalid/x.CSV"
    )
    assert store == Store(
        chain="hocu_knjigu",
        store_id="P04",
        name="Hocu knjigu JANKOMIR33, ZAGREBSUSEDGRAD",
        store_type="store",
        city="",
        street_address="",
        zipcode="",
        items=[],
    )


# --- Import proof on a scratch DB (never the live cjena DB) ---


def _su(sql: str, database: str) -> str:
    """Run SQL as the postgres superuser (same pattern as the sibling
    adapter lanes' scratch import proofs, e.g. tests/crawler/store/
    test_bauhaus.py). With CJENA_CI_DSN set (the CI mode of
    tests/_db_provision.py), psql talks to that DSN instead of
    sudo -u postgres on the unix socket."""
    import os
    import subprocess
    from urllib.parse import urlsplit, urlunsplit

    admin = os.environ.get("CJENA_CI_DSN", "").strip()
    if admin:
        parts = urlsplit(admin)
        cmd = [
            "psql",
            urlunsplit(parts._replace(path=f"/{database}")),
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ]
    else:
        cmd = [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ]
    r = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError(f"psql failed: {r.stderr.strip()}")
    return r.stdout.strip()


def test_import_into_scratch_db(tmp_path, crawler, monkeypatch):
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase
    from crawler.store.output import ChainWriter, create_archive

    p04_products = crawler.parse_csv(load_fixture(P04_FIXTURE), delimiter=";")
    p11_products = crawler.parse_csv(load_fixture(P11_FIXTURE), delimiter=";")
    # The third store (issue #744): the 2026-12-19 new-format fixture, so
    # the importer proof covers both CSV formats.
    new_products = crawler.parse_csv(load_fixture(NEW_FIXTURE), delimiter=";")

    prov = provision_scratch(with_schema=True)
    try:
        # The private role needs DML on the tables the superuser created,
        # and the minimal cjena.fold_runs mirror the importer's freshness
        # gate (#129) writes to (same prep as the sibling adapter proofs).
        _su(f"GRANT USAGE ON SCHEMA public TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su(
            f"GRANT USAGE, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su("CREATE SCHEMA IF NOT EXISTS cjena", prov.database)
        _su(
            "CREATE TABLE IF NOT EXISTS cjena.fold_runs ("
            "chain_id INTEGER NOT NULL REFERENCES chains(id), "
            "price_date DATE NOT NULL, "
            "folded_at TIMESTAMPTZ NOT NULL, "
            "verdict TEXT NOT NULL, "
            "gate_reason TEXT, "
            "prices_in INTEGER, "
            "n_stores INTEGER, "
            "PRIMARY KEY (chain_id, price_date))",
            prov.database,
        )
        _su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA cjena "
            f"TO {prov.role}",
            prov.database,
        )

        db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
        # Point the real importer at the scratch DSN, never the live DB.
        monkeypatch.setattr(importer, "db", db)

        # Build the archive the crawler would write for the two files.
        day = tmp_path / "2026-12-07"
        writer = ChainWriter(day / "hocu_knjigu")
        writer.add(
            Store(
                chain="hocu_knjigu",
                store_id="P04",
                name="Hocu knjigu JANKOMIR33, ZAGREBSUSEDGRAD",
                store_type="store",
                city="",
                street_address="",
                zipcode="",
                items=p04_products,
            )
        )
        writer.add(
            Store(
                chain="hocu_knjigu",
                store_id="P11",
                name="Hocu knjigu PUTBRODARICE6, SPLIT",
                store_type="store",
                city="",
                street_address="",
                zipcode="",
                items=p11_products,
            )
        )
        writer.add(
            Store(
                chain="hocu_knjigu",
                store_id="P07",
                name="Hocu knjigu AVENIJAVHOLJEVCA62, ZAGREBSLOBOŠTINA",
                store_type="store",
                city="",
                street_address="",
                zipcode="",
                items=new_products,
            )
        )
        writer.finish()

        archive = tmp_path / "2026-12-07.zip"
        create_archive(day, archive)

        async def _go():
            await db.connect()
            try:
                failed = await importer.import_archive(
                    archive, compute_stats_flag=False
                )
                assert failed == []

                async with db._get_conn() as conn:
                    n_prices = await conn.fetchval("SELECT count(*) FROM prices")
                    n_stores = await conn.fetchval("SELECT count(*) FROM stores")
                    n_products = await conn.fetchval(
                        "SELECT count(*) FROM chain_products WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'hocu_knjigu')"
                    )
                    n_fresh = await conn.fetchval(
                        "SELECT count(*) FROM cjena.fold_runs WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'hocu_knjigu')"
                    )
                return n_prices, n_stores, n_products, n_fresh
            finally:
                await db.close()

        n_prices, n_stores, n_products, n_fresh = asyncio.run(_go())

        # 299 + 299 + 152 rows per file, all named; no row is lost on the
        # way in (measured 2026-12-21 on the three fixtures).
        assert n_prices == 750
        assert n_stores == 3
        # chain_products is distinct per chain: the three excerpts share
        # the national catalogue (measured: the two 2026-12-07 excerpts
        # carry identical product IDs and the 2026-12-19 excerpt adds
        # three more), so it dedupes to 302.
        assert n_products == 302
        assert n_fresh == 1
    finally:
        deprovision(prov)
