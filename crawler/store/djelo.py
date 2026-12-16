"""
Djelo grocery price lists
(bureksirovic-web/necesrazbojnice-crawler#657, mirrors hr#916).

The chain (OIB 62613135937, ~39 shops in the Šibenik hinterland) publishes
daily per-store CSV cjeniks in a browsable directory index at
https://cjenik.djelo.hr/ (a rolling ~15-day archive; 589 files at probe
2026-12-16), named

    <OIB>#<store_type>#<address>_<zip>_<city>#<store_id>#<kind>#<fileid>#<date>_<time>.csv

with diacritics and spaces percent-encoded in the href (e.g.
``62613135937%23PRODAVAONICA%23%c4%8cISTA_VELIKA_1-3_22214_%c4%8cISTA_VELIKA%2302022%23ROBA%2326342%2320261208_0306.csv``).
Per-store recency varies, so the adapter picks, PER STORE (keyed by OIB +
store id), the file with the newest date ON OR BEFORE the wanted date. Only
``kind=ROBA`` (goods) files are loaded; ``USLUGA`` (services) is skipped.

This is the same NN filename convention as the already-covered djelo_vodice
chain, but a DISTINCT legal entity: djelo's OIB is 62613135937 while
djelo_vodice's fixtures carry OIBs 32497003047/38967655335/85031837779. Both
brands are "Djelo" but they are separate companies, so both load as separate
chains (hr#916 dedupe requirement).

File schema (measured byte-for-byte on the Čista Velika 2026-12-08 capture,
tests/fixtures/djelo/sample.csv): UTF-8 WITH BOM, ";" delimited, comma
decimal prices, header

    Naziv artikla;Šifra artikla;Marka;Neto količina;Jedinica mjere;MP cijena;
    Akcija;Cijena za jedinicu mj.;Barkod;EAN barkod;Bazna cijena

"MP cijena" is the retail price (every keepable row carries a valid positive
figure); "Cijena za jedinicu mj." is the price per unit of measure;
"Bazna cijena" is the NN 132/2026 anchor price; "Akcija" is the promotion
flag (Da/Ne); "Barkod" and "EAN barkod" carry the product barcode.

Barcodes: measured on the Čista Velika capture — "Barkod"/"EAN barkod" carry
valid EAN-13s on the sampled rows. USE_CHAIN_ID_FOR_INVALID_GTIN (the #416
mechanism): a valid GTIN is preserved as-is; an invalid one synthesizes
"djelo:<sifra>" ("Šifra artikla" is the chain product identifier).

Rows with a missing, malformed or non-positive "MP cijena" are skipped in
keep_row (the Aromatica/Skupnjak pattern): no product is ever emitted without
a valid price.

Discovery rules: the directory index is the only source of file names (never
a hardcoded sample); links are validated against the exact published shape and
the chain host; the path is decoded first, residual percent-escapes after one
decode are rejected (the #651 round-1 gate), dot segments are rejected.
robots.txt is checked before every fetch and fails closed on every non-404
status (the #651 round-1 pattern); REQUEST_DELAY = 2.0 politeness; the
redirect guard validates every hop (the #643 pattern).

Store metadata comes from the file name: store_id is the store-id field, OIB
is the leading field, city/zip/address are parsed from the place field
(``<address>_<zip>_<city>``, spaces are "_"); store_type maps from the
store-type field (PRODAVAONICA→supermarket); name = "Djelo <city>". No
coordinates are invented (#93).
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

# <OIB>#<store_type>#<place>#<store_id>#<kind>#<fileid>#<date>_<time>.csv
FILENAME_PATTERN = re.compile(
    r"^(?P<oib>\d+)#(?P<store_type>[^#]*)#(?P<place>[^#]*)#(?P<store_id>\d+)#"
    r"(?P<kind>[^#]*)#(?P<fileid>\d+)#(?P<date>\d{8})_(?P<time>\d{4})\.csv$"
)

# place = "<address>_<zip>_<city>"; the address itself may contain
# underscores, so the zip is the 5-digit token and the city is everything
# after it (the djelo_vodice ADDRESS_PLACE_PATTERN shape).
ADDRESS_PLACE_PATTERN = re.compile(
    r"^(?P<address>.*?)_(?P<zipcode>\d{5})_(?P<city>.+)$"
)

STORE_TYPE_MAP = {
    "PRODAVAONICA": "supermarket",
    "TRGOVINA": "supermarket",
    "SUPERMARKET": "supermarket",
    "HIPERMARKET": "hipermarket",
    "DISKONT": "discont",
}


class DjeloCrawler(BaseCrawler):
    """Crawler for Djelo grocery store price lists (OIB 62613135937)."""

    CHAIN = "djelo"
    OIB = "62613135937"
    BASE_URL = "https://cjenik.djelo.hr"
    INDEX_URL = f"{BASE_URL}/"

    USER_AGENT = (
        "cjena-hr-crawler/1.0 "
        "(+https://github.com/bureksirovic-web/necesrazbojnice-crawler; "
        "grocery price-list research, issue #657)"
    )

    REQUEST_DELAY = 2.0

    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    ALLOWED_HOSTS = {
        "cjenik.djelo.hr",
        "www.cjenik.djelo.hr",
        "djelo.hr",
        "www.djelo.hr",
    }

    STORE_NAME_PREFIX = "Djelo"

    # The exact published path shape: the index is at the site root, so the
    # decoded path is "/<filename>".
    PATH_PATTERN = re.compile(r"^/\d+#.+#.+#\d+#ROBA#\d+#\d{8}_\d{4}\.csv$")

    PRICE_MAP = {
        # "MP cijena" is the retail price; "Cijena za jedinicu mj." is the
        # price per unit of measure; "Bazna cijena" is the NN 132/2026 anchor.
        "price": ("MP cijena", False),
        "unit_price": ("Cijena za jedinicu mj.", False),
        "anchor_price": ("Bazna cijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv artikla", True),
        "product_id": ("Šifra artikla", True),
        "brand": ("Marka", False),
        "quantity": ("Neto količina", False),
        "unit": ("Jedinica mjere", False),
        "barcode": ("Barkod", False),
        "category": ("", False),  # not published
        # "Akcija" (Da/Ne) is the promotion flag; the published token is
        # recorded as the special-form-of-sale name.
        "special_sale_type": ("Akcija", False),
    }

    REQUIRED_COLUMNS = [
        "Naziv artikla",
        "Šifra artikla",
        "MP cijena",
        "Barkod",
        "Cijena za jedinicu mj.",
        "Bazna cijena",
        "Neto količina",
        "Jedinica mjere",
        "Akcija",
    ]

    OPTIONAL_COLUMNS = [
        "Marka",
        "EAN barkod",
    ]

    def __init__(self):
        super().__init__()
        self.client.headers["User-Agent"] = self.USER_AGENT
        self._install_redirect_guard(self.client)
        self._robots: dict[str, RobotFileParser | None] = {}

    def _install_redirect_guard(self, client: httpx.Client) -> None:
        """Every hop httpx sends (redirects included) must stay on the
        allowlisted host over HTTPS, default port, no credentials; an
        off-host hop fails closed (#643 pattern)."""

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
            # Only an explicit 404 (handled in send() above) allows crawling;
            # every other status — 401, 403, 429, 5xx — fails closed.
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
        content = self.fetch_text(self.INDEX_URL, encodings=["utf-8", "latin-1"])
        return self.get_index_page(content, date)

    def get_index_page(self, html: str, date: datetime.date) -> list[tuple[str, str]]:
        """Select one file PER STORE (keyed by OIB + store id): the newest
        date on or before the wanted date (per-store recency varies)."""
        soup = BeautifulSoup(html, "html.parser")
        best: dict[tuple[str, str], tuple[datetime.date, str, str]] = {}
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
            # The published hrefs are percent-encoded (diacritics, spaces);
            # decode the path FIRST, then validate the decoded shape.
            decoded_path = unquote(parts.path)
            # Reject residual escapes after one decode — a double-encoded
            # path would otherwise pass the decoded pattern (#651 r1).
            if unquote(decoded_path) != decoded_path:
                logger.debug(f"Skipping index link with residual escapes: {href}")
                continue
            if ".." in decoded_path.split("/"):
                logger.debug(f"Skipping index link with dot segments: {href}")
                continue
            if self.PATH_PATTERN.match(decoded_path) is None:
                logger.debug(f"Skipping index link outside the cjenik path: {href}")
                continue
            file_name = decoded_path.rsplit("/", 1)[-1]
            m = FILENAME_PATTERN.match(file_name)
            if m is None:
                logger.debug(f"Skipping file name outside the pattern: {file_name}")
                continue
            if m.group("kind") != "ROBA":
                continue  # services (USLUGA) are not goods price lists
            # Luna FIX round 1 (PR #658): pin the chain OIB — the index is
            # a shared cjenik host, so another entity's files must not be
            # imported under this chain.
            if m.group("oib") != self.OIB:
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
            # Luna FIX round 1 (PR #658): tie-break same-day files by the
            # filename timestamp, so the newest publication of the day wins
            # (date alone leaves the first index link to win ties).
            stamp = datetime.datetime.strptime(
                m.group("date") + m.group("time"), "%Y%m%d%H%M"
            )
            key = (m.group("oib"), m.group("store_id"))
            current = best.get(key)
            if current is None or stamp > current[0]:
                best[key] = (stamp, url, file_name)
        if not best:
            raise ValueError(
                f"{self.CHAIN}: no price-list files on or before {date} in {self.INDEX_URL}"
            )
        return [(url, file_name) for _, url, file_name in best.values()]

    def parse_store_from_file_name(self, file_name: str) -> Store | None:
        m = FILENAME_PATTERN.match(file_name)
        if m is None:
            return None
        place = m.group("place")
        ap = ADDRESS_PLACE_PATTERN.match(place)
        if ap is None:
            city = place.replace("_", " ").title()
            address = ""
            zipcode = ""
        else:
            city = ap.group("city").replace("_", " ").title()
            address = ap.group("address").replace("_", " ").strip()
            zipcode = ap.group("zipcode")
        store_type_raw = m.group("store_type").strip().upper()
        store_type = STORE_TYPE_MAP.get(store_type_raw, "supermarket")
        return Store(
            chain=self.CHAIN,
            store_id=m.group("store_id"),
            name=f"{self.STORE_NAME_PREFIX} {city}",
            store_type=store_type,
            city=city,
            street_address=address,
            zipcode=zipcode,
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
            (v for k, v in row.items() if k and k.strip().lower() == "mp cijena"),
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
        # The published file carries a UTF-8 BOM; strip it (and any header
        # padding) before the base parses.
        content = content.lstrip("\ufeff")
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
                # The published files are UTF-8 with BOM.
                text = self.fetch_text(url, encodings=["utf-8-sig"])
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
            m = FILENAME_PATTERN.match(file_name)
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
    crawler = DjeloCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    if not stores:
        print("No stores returned.")
    elif not stores[0].items:
        print(stores[0])
        print("No products in the first store.")
    else:
        print(stores[0])
        print(stores[0].items[0])
