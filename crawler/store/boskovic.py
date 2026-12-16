"""
Slavonija-Bošković grocery price lists
(bureksirovic-web/necesrazbojnice-crawler#651, mirrors hr#903).

The chain publishes daily per-store CSV cjeniks in a browsable directory
index at https://slavonija-boskovic.hr/wp-content/uploads/cjenici/. The
index lists EVERY published file (1445 links / 145 distinct stores at
probe 2026-12-16), named

    Cjenik_<PJnn> <address>_<CITY>_<YYYYMMDD>.CSV

with spaces and diacritics percent-encoded in the href (e.g.
``Cjenik_PJ03%20Vinkovci,Vinkovci,%20Kraji%c5%a1ka_VINKOVCI_20261126.CSV``).
Per-store recency varies — the newest published date at probe was
20261126 — so the adapter picks, PER STORE, the file with the newest
date on or before the wanted date.

File schema (measured byte-for-byte on the PJ03 Vinkovci 2026-12-16
capture, tests/fixtures/boskovic/sample.csv): UTF-8 without BOM, CRLF
line endings, ";" delimited, comma decimal prices, header

    Naziv_proizvoda;Šifra_proizvoda;Marka_proizvoda;Jm;Cijena_za_Jm;
    MPC_Cijena;Posebni_oblik_prodaje;Naziv_posebno_oblika_prodaje;
    Sidrena_cijena;Barkod_robe; Status

"MPC_Cijena" is the retail price (every keepable row carries a valid
positive figure); "Cijena_za_Jm" is the price per unit of measure ("Jm"
is the unit); "Sidrena_cijena" is the NN 132/2026 anchor price;
"Status" is the NN 101/2026 availability flag (Dostupno/Nedostupno);
"Posebni_oblik_prodaje"/"Naziv_posebno_oblika_prodaje" are the NN 101
special-form-of-sale flag and name (NE/DA; the name column is published
empty on the measured rows).

Barcodes: measured on the PJ03 capture — 4584 of 4903 rows carry a
valid EAN-13 in "Barkod_robe"; the rest are 5-digit chain codes, 6-digit
store codes or short garbage. USE_CHAIN_ID_FOR_INVALID_GTIN (the #416
mechanism): a valid GTIN is preserved as-is; an invalid one synthesizes
"boskovic:<sifra>" ("Šifra_proizvoda" is the chain product identifier).

Rows with a missing, malformed or non-positive "MPC_Cijena" are skipped
in keep_row (the Aromatica/Skupnjak pattern): no product is ever emitted
without a valid price.

Discovery rules: the directory index is the only source of file names
(never a hardcoded sample); links are validated against the exact
published shape and the chain host; the RAW path must equal its own
unquoted form (no percent-escapes survive into the fetch — the #643
Luna round-4 gate); dot segments are rejected. robots.txt is checked
before every fetch and fails closed; REQUEST_DELAY = 2.0 politeness;
the redirect guard validates every hop (the #643 rounds 2-3 pattern).

Store metadata comes from the file name: store_id is the PJ token, the
city is the last underscore-separated token (uppercase), the address is
the middle tokens; store_type="supermarket" (physical branches — the
chain runs 150+ stores, site claim). No coordinates are invented (#93).
"""

import datetime
import logging
import re
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class BoskovicCrawler(BaseCrawler):
    """Crawler for Slavonija-Bošković grocery store price lists."""

    CHAIN = "boskovic"
    BASE_URL = "https://slavonija-boskovic.hr"
    INDEX_URL = f"{BASE_URL}/wp-content/uploads/cjenici/"

    USER_AGENT = (
        "cjena-hr-crawler/1.0 "
        "(+https://github.com/bureksirovic-web/necesrazbojnice-crawler; "
        "grocery price-list research, issue #651)"
    )

    REQUEST_DELAY = 2.0

    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    ALLOWED_HOSTS = {"slavonija-boskovic.hr", "www.slavonija-boskovic.hr"}

    STORE_NAME_PREFIX = "Slavonija-Bošković"

    # Cjenik_<PJnn> <address>_<CITY>_<YYYYMMDD>.CSV — the address is
    # everything between the store token and the LAST underscore before
    # the city (addresses carry commas and spaces, never underscores).
    FILE_NAME_PATTERN = re.compile(
        r"^Cjenik_(?P<store>PJ\d+) (?P<addr>.+)_(?P<city>[^_]+)_"
        r"(?P<date>\d{8})\.CSV$"
    )

    # The exact published path shape (#643 round-1/4 pattern): the raw
    # path must be the cjenici directory + the file name.
    PATH_PATTERN = re.compile(
        r"^/wp-content/uploads/cjenici/Cjenik_PJ\d+ .+_[^_]+_\d{8}\.CSV$"
    )

    PRICE_MAP = {
        # "MPC_Cijena" is the retail price; "Cijena_za_Jm" is the price
        # per unit of measure; "Sidrena_cijena" is the NN 132/2026 anchor.
        "price": ("MPC_Cijena", False),
        "unit_price": ("Cijena_za_Jm", False),
        "anchor_price": ("Sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv_proizvoda", True),
        "product_id": ("Šifra_proizvoda", True),
        "brand": ("Marka_proizvoda", False),
        "quantity": ("", False),  # not published separately
        "unit": ("Jm", False),
        "barcode": ("Barkod_robe", False),
        "category": ("", False),  # not published
    }

    BOOL_MAP = {
        # NN 101/2026 availability flag (Dostupno/Nedostupno). An
        # unrecognized token yields None (absence is not "unavailable").
        "available": ("Status", False),
    }

    REQUIRED_COLUMNS = [
        "Naziv_proizvoda",
        "Šifra_proizvoda",
        "MPC_Cijena",
        "Barkod_robe",
        "Status",
        "Sidrena_cijena",
        "Jm",
        "Cijena_za_Jm",
    ]

    OPTIONAL_COLUMNS = [
        "Marka_proizvoda",
        "Posebni_oblik_prodaje",
        "Naziv_posebno_oblika_prodaje",
    ]

    def __init__(self):
        super().__init__()
        self.client.headers["User-Agent"] = self.USER_AGENT
        self._install_redirect_guard(self.client)
        self._robots: dict[str, RobotFileParser | None] = {}

    def _install_redirect_guard(self, client: httpx.Client) -> None:
        """Every hop httpx sends (redirects included) must stay on the
        allowlisted host over HTTPS, default port, no credentials; an
        off-host hop fails closed (#643 rounds 2-3 pattern)."""

        def _guard_hop(request: httpx.Request) -> None:
            if not self._is_chain_url(str(request.url)):
                raise CrawlerBlocked(
                    f"{self.CHAIN}: request off the allowlisted host: {request.url}"
                )

        client.event_hooks["request"].append(_guard_hop)

    # -- robots.txt (RFC 9309) ------------------------------------------------

    def fetch_text(
        self,
        url: str,
        encodings: list[str] | None = None,
        prefix: str | None = None,
        attempts: int | None = None,
    ) -> str:
        self._ensure_robots(url)
        if not self._robots_allow(url):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
        return super().fetch_text(
            url, encodings=encodings, prefix=prefix, attempts=attempts
        )

    def _ensure_robots(self, url: str) -> None:
        parts = urlsplit(url)
        host = parts.netloc
        if host in self._robots:
            return
        robots_url = f"{parts.scheme}://{host}/robots.txt"

        def send() -> httpx.Response | None:
            resp = self.client.get(robots_url)
            if resp.status_code == 404:
                logger.info(
                    f"{self.CHAIN}: robots.txt not published (404); allowing all"
                )
                return None
            resp.raise_for_status()
            return resp

        parser: RobotFileParser | None
        try:
            resp = self._with_retry(robots_url, send)
        except httpx.HTTPStatusError as err:
            # Luna FIX round 1 (PR #654): only an explicit 404 (handled in
            # send() above) allows crawling; every other status — 401,
            # 403, 429, 5xx — fails closed (disallow all).
            status = err.response.status_code
            logger.warning(
                f"{self.CHAIN}: robots.txt unavailable (HTTP {status}); failing closed (disallow all)"
            )
            parser = RobotFileParser()
            parser.parse(["User-agent: *", "Disallow: /"])
        except httpx.HTTPError as exc:
            logger.warning(
                f"{self.CHAIN}: robots.txt unavailable ({exc}); failing closed (disallow all)"
            )
            parser = RobotFileParser()
            parser.parse(["User-agent: *", "Disallow: /"])
        else:
            parser = None if resp is None else RobotFileParser()
            if parser is not None and resp is not None:
                parser.parse(resp.text.lstrip("\ufeff").splitlines())
        self._robots[host] = parser

    def _robots_allow(self, url: str) -> bool:
        parser = self._robots.get(urlsplit(url).netloc)
        if parser is None:
            return True
        user_agent = self.client.headers.get("User-Agent") or "*"
        return parser.can_fetch(user_agent, url)

    # -- index ----------------------------------------------------------------

    def get_index(self, date: datetime.date) -> list[tuple[str, str]]:
        # The index page is UTF-8 per its file bytes but carries stray
        # non-UTF-8 bytes (measured 2026-12-16: \xc5 and \x90 sequences
        # in link labels; the server itself declares ISO-8859-1); the
        # hrefs are pure ASCII percent-escapes, so a latin-1 fallback
        # decodes the page without touching links.
        content = self.fetch_text(self.INDEX_URL, encodings=["utf-8", "latin-1"])
        return self.get_index_page(content, date)

    def get_index_page(self, html: str, date: datetime.date) -> list[tuple[str, str]]:
        """Select one file PER STORE: the newest date on or before the
        wanted date (per-store recency varies)."""
        soup = BeautifulSoup(html, "html.parser")
        best: dict[str, tuple[datetime.date, str, str]] = {}
        for link in soup.select("a[href]"):
            href = str(link["href"]).strip()
            if not href:
                continue
            if ".." in unquote(href).replace("\\", "/").split("/"):
                logger.debug(f"Skipping index link with path traversal: {href}")
                continue
            url = urljoin(self.INDEX_URL, href)
            if not self._is_chain_url(url):
                continue
            parts = urlsplit(url)
            # The published hrefs are percent-encoded (spaces, diacritics);
            # decode the path FIRST, then validate the decoded shape: dot
            # segments are rejected, the exact cjenici path pattern is
            # enforced, and only then is the file fetched (#643 rounds
            # 1/4 pattern adapted: boskovic hrefs legitimately carry
            # escapes, so the identity check is on the DECODED path).
            decoded_path = unquote(parts.path)
            # Luna FIX round 1 (PR #654): reject residual escapes after one
            # decode — a double-encoded path (%252e%252e%252f) would
            # otherwise pass the decoded pattern after a single unquote.
            if unquote(decoded_path) != decoded_path:
                logger.debug(f"Skipping index link with residual escapes: {href}")
                continue
            if ".." in decoded_path.split("/"):
                logger.debug(f"Skipping index link with dot segments: {href}")
                continue
            if self.PATH_PATTERN.match(decoded_path) is None:
                logger.debug(f"Skipping index link outside the cjenici path: {href}")
                continue
            file_name = decoded_path.rsplit("/", 1)[-1]
            m = self.FILE_NAME_PATTERN.match(file_name)
            if m is None:
                logger.debug(f"Skipping file name outside the pattern: {file_name}")
                continue
            try:
                published = datetime.datetime.strptime(m.group("date"), "%Y%m%d").date()
            except ValueError:
                logger.warning(
                    f"{self.CHAIN}: skipping {file_name!r}: invalid date {m.group('date')}"
                )
                continue
            if published > date:
                continue
            store = m.group("store")
            current = best.get(store)
            if current is None or published > current[0]:
                best[store] = (published, url, file_name)
        if not best:
            raise ValueError(
                f"{self.CHAIN}: no price-list files on or before {date} in {self.INDEX_URL}"
            )
        return [(url, file_name) for _, url, file_name in best.values()]

    def parse_store_from_file_name(self, file_name: str) -> Store | None:
        m = self.FILE_NAME_PATTERN.match(file_name)
        if m is None:
            return None
        city = m.group("city").strip().title()
        address = m.group("addr").replace(",", " ").strip()
        return Store(
            chain=self.CHAIN,
            store_id=m.group("store"),
            name=f"{self.STORE_NAME_PREFIX} {city}",
            store_type="supermarket",
            city=city,
            street_address=address,
            zipcode="",
            lat=None,
            lon=None,
        )

    def _is_chain_url(self, url: str) -> bool:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or host not in self.ALLOWED_HOSTS:
            return False
        if parts.username is not None or parts.password is not None:
            return False
        try:
            port = parts.port
        except ValueError:
            return False
        return port in (None, 443)

    # -- row handling ---------------------------------------------------------

    def keep_row(self, row: dict[str, str]) -> bool:
        price_value = next(
            (v for k, v in row.items() if k and k.strip().lower() == "mpc_cijena"),
            None,
        )
        price = self.parse_price(price_value, required=False)
        if price is None:
            logger.warning(f"Row has no valid price, skipping: {price_value!r}")
            return False
        if price <= 0:
            return False
        return True

    def parse_csv_row(self, row: dict):
        row = {k.strip().lower(): v for k, v in row.items() if k is not None}
        return super().parse_csv_row(row)

    def parse_csv(self, content: str, delimiter: str = ",") -> list:
        # The published header carries padded column names (" Status ");
        # strip the padding from every field before the base parses.
        lines = content.splitlines()
        if not lines:
            return []
        lines[0] = ";".join(c.strip() for c in lines[0].split(";"))
        return super().parse_csv("\n".join(lines), delimiter=delimiter)

    # -- store iteration --------------------------------------------------------

    def iter_stores(self, date: datetime.date):
        try:
            entries = self.get_index(date)
        except CrawlerBlocked:
            self.blocked = True
            raise
        except Exception as e:
            logger.error(f"{self.CHAIN}: index unusable for {date}: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: chain incomplete — no price lists for {date}"
            ) from e

        for url, file_name in entries:
            store = self.parse_store_from_file_name(file_name)
            if store is None:
                logger.warning(f"{self.CHAIN}: cannot parse store from {file_name}")
                continue
            try:
                # The published files are UTF-8 without BOM, CRLF.
                text = self.fetch_text(url, encodings=["utf-8"])
                store.items = self.parse_csv(text, delimiter=";")
            except CrawlerBlocked:
                self.blocked = True
                raise
            except Exception as e:
                logger.error(
                    f"{self.CHAIN}: {store.name} file unusable: {e}", exc_info=True
                )
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: chain incomplete — price list failed"
                ) from e

            # Per-price provenance (#581): the file name carries the
            # publication date; recorded as-is, never guessed.
            m = self.FILE_NAME_PATTERN.match(file_name)
            published = (
                datetime.datetime.strptime(m.group("date"), "%Y%m%d").date()
                if m
                else date
            )
            for item in store.items:
                item.source_file = file_name
                item.source_url = url
                item.published_date = published

            logger.info(f"{self.CHAIN} {store.store_id}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = BoskovicCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    if not stores:
        print("No stores returned.")
    elif not stores[0].items:
        print(stores[0])
        print("No products in the first store.")
    else:
        print(stores[0])
        print(stores[0].items[0])
