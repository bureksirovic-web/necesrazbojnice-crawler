import datetime
import logging
import re
from typing import Generator
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from crawler.store.models import Product, Store

from .base import BaseCrawler

logger = logging.getLogger(__name__)


class HocuKnjiguCrawler(BaseCrawler):
    """
    Crawler for Hoću knjigu (bookstore chain) price lists (issue #535).

    The chain publishes one CSV per store per day on its website, linked
    from https://hocuknjigu.hr/cjenici ("Preuzmite cjenike poslovnica i
    webshopa objavljene u posljednjih 30 dana"). Until a redesign around
    2026-12-10/11 the page grouped the links into one
    <section aria-labelledby="day-YYYYMMDD"> per day; the redesigned page
    (measured 2026-12-20) instead uses one <details> per day whose
    <summary> holds an <h2 id="day-YYYYMMDD">. get_index accepts both.
    Each day holds one block per store, headed by an <h3> like
    "PRODAVAONICA: AVENIJAVHOLJEVCA62, ZAGREBSLOBOŠTINA (P07)" and a single
    "Preuzmi CSV" link (measured 2026-12-08 and 2026-12-20: 12 stores,
    ~29 days kept). The site is ungated: plain httpx with the default user
    agent gets HTTP 200 on the index and on the CSVs.

    Each CSV is UTF-8 without BOM, semicolon-separated, CRLF line endings,
    with 11 columns in two variants (~80,000 rows each). The format until
    the 2026-12-19 files (measured on the full 2026-12-01 and 2026-12-07
    files):

    Naziv proizvoda; Šifra artikla; Marka proizvoda; Jedinica mjere;
    Cijena za jedinicu mjere; Maloprodajna cijena; Posebni oblik prodaje;
    Naziv posebnog oblika prodaje; Dodatna / sidrena cijena; Barkod;
    Dostupnost

    The format from the 2026-12-19 files on (measured on the full P07 file
    of 2026-12-19, fetched 2026-12-20):

    Naziv robe; Šifra robe; Marka robe; Neto količina; Jedinica mjere;
    Maloprodajna cijena; Posebni oblik prodaje; Cijena za jedinicu mjere;
    Barkod; EAN barkod; Bazna cijena

    The column names were renamed (proizvoda→robe, artikla→robe), "Naziv
    posebnog oblika prodaje" and "Dostupnost" were dropped, "Neto količina"
    and "EAN barkod" were added (Neto količina is empty on the measured
    rows), and "Dodatna / sidrena cijena" became "Bazna cijena".

    "Maloprodajna cijena" is the price; "Cijena za jedinicu mjere" is the
    unit price (empty on every row of the measured files, kept as
    published). The anchor price ("Dodatna / sidrena cijena", now "Bazna
    cijena") is the pre-sale price under NN 101/2026; the header states no
    date, so ANCHOR_PRICE_DATE stays None. On DA rows it is the price the
    sale is measured against; on NE rows it usually equals the published
    price but is not guaranteed to (measured 2026-12-19: eight rows with
    Bazna cijena 8,99 under a price of 12,90). "Posebni oblik prodaje" is
    a DA/NE flag with the sale's name in "Naziv posebnog oblika prodaje"
    (old format only); there is no separate special price, so on DA rows
    the published price IS the sale price (as in Pevex and Emmezeta).
    "Dostupnost" (old format only) is dostupno/nedostupno.

    The first row of each file is a placeholder (Šifra 100000) carrying
    prices but not a product; it is skipped by keep_row. Its name was
    whitespace-only until the 2026-12-19 files, which name it "tian"
    (measured 2026-12-20), so the Šifra identifies the placeholder now.

    The CSV carries no store column; the store is identified by the <h3>
    heading of its block on the index page (store code in parentheses,
    e.g. "P07"), which also matches the code in the file name.
    """

    CHAIN = "hocu_knjigu"
    BASE_URL = "https://hocuknjigu.hr"
    INDEX_URL = f"{BASE_URL}/cjenici"

    # The files are ~8 MB each; be patient and polite.
    TIMEOUT = 120.0
    REQUEST_DELAY = 1.0

    PRICE_MAP = {
        "price": ("Maloprodajna cijena", False),
        "unit_price": ("Cijena za jedinicu mjere", False),
        # The anchor price ("Dodatna / sidrena cijena", renamed "Bazna
        # cijena" from the 2026-12-19 files); empty on a handful of rows
        # (9 of 79,763 on 2026-12-01), so row-optional.
        "anchor_price": (("Dodatna / sidrena cijena", "Bazna cijena"), False),
    }

    FIELD_MAP = {
        "product": (("Naziv proizvoda", "Naziv robe"), True),
        "product_id": (("Šifra artikla", "Šifra robe"), True),
        "brand": (("Marka proizvoda", "Marka robe"), False),
        "unit": ("Jedinica mjere", False),
        "barcode": (("Barkod", "EAN barkod"), False),
        # Not published by Hoću knjigu.
        "category": ("", False),
        # "Neto količina" (new in the 2026-12-19 files) is empty on the
        # measured rows; kept as published.
        "quantity": (("Neto količina",), False),
        "special_sale_type": ("Naziv posebnog oblika prodaje", False),
    }

    # DA/NE; there is no separate special price (see the class docstring).
    # "Dostupnost" exists only in the pre-2026-12-19 format; the new format
    # publishes no availability, so available stays None there.
    BOOL_MAP = {
        "on_special": ("Posebni oblik prodaje", False),
        "available": ("Dostupnost", False),
    }

    # Without the flag, sale prices would pass as regular prices; the anchor
    # price is what issues #507/#509 depend on. A file missing one of these
    # is a breaking format change.
    REQUIRED_COLUMNS = [
        ("Naziv proizvoda", "Naziv robe"),
        ("Šifra artikla", "Šifra robe"),
        "Jedinica mjere",
        "Maloprodajna cijena",
        "Posebni oblik prodaje",
        ("Dodatna / sidrena cijena", "Bazna cijena"),
        ("Barkod", "EAN barkod"),
    ]

    # Not required by NN 101/2026, or empty/variable in the measured files.
    OPTIONAL_COLUMNS = [
        ("Marka proizvoda", "Marka robe"),
        "Cijena za jedinicu mjere",
        "Naziv posebnog oblika prodaje",
        "Neto količina",
    ]

    # The header states no anchor date; leave it empty rather than guess.
    ANCHOR_PRICE_DATE = None

    # "PRODAVAONICA: AVENIJAVHOLJEVCA62, ZAGREBSLOBOŠTINA (P07)"
    STORE_HEADING = re.compile(
        r"^PRODAVAONICA:\s*(?P<name>.+?)\s*\((?P<code>[A-Z]\d{2})\)$"
    )

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def parse_csv_row(self, row: dict) -> Product:
        # From the 2026-12-19 files on the CSV carries BOTH "Barkod" and
        # "EAN barkod", and a row may leave "Barkod" empty with the barcode
        # in "EAN barkod". The base parser reads the first PRESENT column
        # name, so an empty "Barkod" would shadow "EAN barkod" and lose the
        # barcode; coalesce per row before mapping. The old format has no
        # "EAN barkod" column, so this is a no-op there.
        if (
            not (row.get("Barkod") or "").strip()
            and (row.get("EAN barkod") or "").strip()
        ):
            row = {**row, "Barkod": row["EAN barkod"]}
        return super().parse_csv_row(row)

    def keep_row(self, row: dict[str, str]) -> bool:
        # The placeholder row (Šifra 100000) carries prices but is not a
        # product. Its name was whitespace-only until the 2026-12-19 files
        # (which name it "tian"), so the Šifra identifies it. The base
        # parser strips product_id before synthesizing the barcode, so the
        # guard must compare the STRIPPED Šifra: a padded "100000 " would
        # otherwise pass and the "tian" placeholder (5,31) would be
        # imported as a product with barcode hocu_knjigu:100000.
        sifra = (row.get("Šifra artikla") or row.get("Šifra robe") or "").strip()
        if sifra == "100000":
            return False
        name = row.get("Naziv proizvoda") or row.get("Naziv robe") or ""
        return bool(name.strip())

    def get_index(self, date: datetime.date) -> list[tuple[str, str, str]]:
        """
        Return (store code, store name, URL) for each store file of the date.

        The index page carries one block per day: a <section
        aria-labelledby="day-YYYYMMDD"> until the ~2026-12-10/11 redesign,
        a <details> whose <h2 id="day-YYYYMMDD"> after it. Raises ValueError
        when the day is not listed.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        day_id = f"day-{date.strftime('%Y%m%d')}"
        section = soup.find(attrs={"aria-labelledby": day_id})
        if not isinstance(section, Tag):
            # Redesigned page: the day id sits on the <h2> inside the day's
            # <details> (measured 2026-12-20).
            heading = soup.find(id=day_id)
            if isinstance(heading, Tag):
                section = heading.find_parent("details") or heading.parent
        if not isinstance(section, Tag):
            days = sorted(
                {
                    str(s.get("aria-labelledby") or "").removeprefix("day-")
                    for s in soup.select("section[aria-labelledby]")
                }
                | {
                    str(h.get("id") or "").removeprefix("day-")
                    for h in soup.select('[id^="day-"]')
                    if len(str(h.get("id") or "")) == len(day_id)
                }
            )
            raise ValueError(
                f"No Hoću knjigu price lists listed for {date} "
                f"(available: {', '.join(d for d in days if d)})"
            )

        entries: list[tuple[str, str, str]] = []
        for heading in section.find_all("h3"):
            m = self.STORE_HEADING.match(heading.get_text(" ", strip=True))
            # Scope the link to this store's own block: find_next scans the
            # rest of the document, so a block without an anchor would
            # borrow the next store's CSV URL. Each block is the wrapper
            # holding the <h3> and its single "Preuzmi CSV" link (both
            # index shapes measured 2026-12-08 and 2026-12-20).
            block = heading.find_parent()
            link = block.find("a", href=True) if isinstance(block, Tag) else None
            if m is None or not isinstance(link, Tag):
                logger.warning(
                    f"Skipping unrecognized store block {heading.get_text()!r}"
                )
                continue
            url = urljoin(self.INDEX_URL, str(link["href"]))
            # Guard (issue #744): the published file name carries the
            # store's own code (measured on both index shapes, e.g.
            # "..._P07_ROBA_01_20261219_0730.CSV"). A block whose link
            # points at another store's file is skipped so one store never
            # gets another store's prices if the page layout changes again.
            # The code is a filename token: "_<code>_" inside the name, or
            # "<code>_" at the start of the file name itself.
            file_name = url.rsplit("/", 1)[-1]
            if f"_{m['code']}_" not in file_name and not file_name.startswith(
                f"{m['code']}_"
            ):
                logger.warning(
                    f"Skipping store block {heading.get_text(' ', strip=True)!r}: "
                    f"code {m['code']} not in URL {url}"
                )
                continue
            entries.append((m["code"], m["name"], url))

        if not entries:
            raise ValueError(f"Hoću knjigu index lists no store files for {date}")

        logger.info(f"Found {len(entries)} Hoću knjigu price list(s) for {date}")
        return entries

    def build_store(self, code: str, name: str, url: str) -> Store:
        return Store(
            chain=self.CHAIN,
            store_id=code,
            name=f"Hocu knjigu {name}",
            store_type="store",
            city="",
            street_address="",
            zipcode="",
        )

    def get_store_prices(self, code: str, name: str, url: str) -> Store | None:
        """
        Download and parse one price list CSV.

        Returns the store with its products, or None if the download or the
        CSV cannot be parsed.
        """
        try:
            text = self.fetch_text(url, encodings=["utf-8-sig", "utf-8"])
        except Exception as e:
            logger.error(f"Failed to download {url}: {e}", exc_info=True)
            return None

        header = text.splitlines()[0] if text else ""
        if ";" in header:
            delimiter = ";"
        elif "," in header:
            delimiter = ","
        else:
            logger.warning(f"Unknown delimiter in CSV: {url}; ignoring")
            return None

        try:
            products = self.parse_csv(text, delimiter=delimiter)
        except Exception as e:
            logger.error(f"Failed to parse {url}: {e}", exc_info=True)
            return None

        store = self.build_store(code, name, url)
        store.items = products
        return store

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        try:
            entries = self.get_index(date)
        except Exception as e:
            logger.error(f"Stopping the Hoću knjigu crawl: {e}")
            return

        for code, name, url in entries:
            try:
                store = self.get_store_prices(code, name, url)
            except Exception as e:
                logger.error(f"Failed {url}: {e}", exc_info=True)
                continue
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse all price lists for the date.

        Args:
            date: The date for which to fetch the price lists

        Returns:
            List with one Store per file, each with its products.
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid price list found for {date}")
        return stores


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = HocuKnjiguCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    for store in stores:
        print(store, len(store.items))
