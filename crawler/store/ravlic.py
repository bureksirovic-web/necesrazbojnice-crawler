"""
Mesnice Ravlić butcher price lists
(bureksirovic-web/necesrazbojnice-crawler#659, mirrors hr#912).

The chain (OIB 38495941444, 30 butcher stores in Slavonia + Zagreb)
publishes daily per-store CSV cjeniks in a browsable directory index at
https://ravlic.com/cjenici (840 files at probe 2026-12-16: 780 per-store
`<OIB>_mesnica_<address>_<storeid>_robe_<fileid>_<date>_<time>.csv` files
plus 30 `aktualno-proizvodi-<storeid>.csv` files that duplicate the store's
newest list), named with hyphens for spaces (no percent-encoding):

    38495941444_mesnica_Gajev-trg-Trznica-bb-OSIJEK_003_robe_000027_20261216_0400.csv

Only the `_robe_` (goods) files are loaded; the `aktualno-proizvodi` files
are skipped. The chain OIB is pinned (#658 r1 pattern). Per store, the file
with the newest date ON OR BEFORE the wanted date wins, tie-breaking
same-day files by the filename timestamp (#658 r1 pattern).

File schema (measured byte-for-byte on the Gajev trg Osijek 2026-12-16
capture, tests/fixtures/ravlic/sample.csv): UTF-8, ";" delimited, DOT
decimal prices, 11 lowercase columns:

    naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;
    posebni_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;
    bazna_cijena

"maloprodajna_cijena" is the retail price (every keepable row carries a
valid positive figure); "cijena_za_jedinicu_mjere" is the price per unit of
measure; "bazna_cijena" is the NN 132/2026 anchor price; "posebni_oblik_prodaje"
is the NN 101 special-form-of-sale flag (NE/DA, recorded as published).

Barcodes: measured on the Gajev trg capture — "ean_barkod" carries the
product barcode; checksum-valid on 469 of 1047 rows ("barkod" is mostly
empty or 7-digit chain codes and is ignored). USE_CHAIN_ID_FOR_INVALID_GTIN
(the #416 mechanism): a valid GTIN is preserved as-is; an invalid or empty
one synthesizes "ravlic:<sifra>" ("sifra" is the chain product identifier).

Rows with a missing, malformed or non-positive "maloprodajna_cijena" are
skipped in keep_row (the Aromatica/Skupnjak pattern): no product is ever
emitted without a valid price.

Discovery rules: the directory index is the only source of file names (never
a hardcoded sample); links are validated against the exact published shape
and the chain host; the path is decoded first, residual percent-escapes after
one decode are rejected (the #651 round-1 gate), dot segments are rejected.
robots.txt is checked before every fetch and fails closed on every non-404
status (the #651 round-1 pattern); REQUEST_DELAY = 2.0 politeness; the
redirect guard validates every hop (the #643 pattern).

Store metadata comes from the file name: store_id is the 3-digit token; the
address and city are parsed from the filename (hyphens are spaces, the city
is the last token); store_type maps from MESNICA→butcher; name =
"Mesnice Ravlić <city>". No coordinates are invented (#93).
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

# <OIB>_mesnica_<address>_<storeid>_robe_<fileid>_<date>_<time>.csv
FILENAME_PATTERN = re.compile(
    r"^(?P<oib>\d+)_mesnica_(?P<addr>[^_]+)_(?P<store_id>\d{3})_robe_"
    r"(?P<fileid>\d+)_(?P<date>\d{8})_(?P<time>\d{4})\.csv$"
)

STORE_TYPE_MAP = {
    "MESNICA": "butcher",
    "PRODAVAONICA": "supermarket",
    "TRGOVINA": "supermarket",
    "SUPERMARKET": "supermarket",
}


class RavlicCrawler(BaseCrawler):
    """Crawler for Mesnice Ravlić butcher store price lists."""

    CHAIN = "ravlic"
    OIB = "38495941444"
    BASE_URL = "https://ravlic.com"
    INDEX_URL = f"{BASE_URL}/cjenici"

    USER_AGENT = (
        "cjena-hr-crawler/1.0 "
        "(+https://github.com/bureksirovic-web/necesrazbojnice-crawler; "
        "grocery price-list research, issue #659)"
    )

    REQUEST_DELAY = 2.0

    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    ALLOWED_HOSTS = {"ravlic.com", "www.ravlic.com"}

    STORE_NAME_PREFIX = "Mesnice Ravlić"

    # The exact published path shape: the index is /cjenici, the files sit
    # directly under it.
    PATH_PATTERN = re.compile(
        r"^/cjenici/\d+_mesnica_[^_]+_\d{3}_robe_\d+_\d{8}_\d{4}\.csv$"
    )

    PRICE_MAP = {
        # "maloprodajna_cijena" is the retail price;
        # "cijena_za_jedinicu_mjere" is the price per unit of measure;
        # "bazna_cijena" is the NN 132/2026 anchor.
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        "anchor_price": ("bazna_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        # "ean_barkod" carries the product barcode; "barkod" is mostly
        # empty or 7-digit chain codes and is ignored.
        "barcode": ("ean_barkod", False),
        "category": ("", False),  # not published
        # posebni_oblik_prodaje (NE/DA) is the special-form-of-sale flag;
        # the published token is recorded as published.
        "special_sale_type": ("posebni_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "ean_barkod",
        "cijena_za_jedinicu_mjere",
        "bazna_cijena",
        "neto_kolicina",
        "jedinica_mjere",
        "posebni_oblik_prodaje",
    ]

    OPTIONAL_COLUMNS = [
        "marka",
        "barkod",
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
        """Select one file PER STORE: the newest date on or before the
        wanted date, tie-breaking same-day files by the filename timestamp
        (#658 r1 pattern)."""
        soup = BeautifulSoup(html, "html.parser")
        best: dict[str, tuple[tuple[datetime.datetime, int], str, str]] = {}
        for link in soup.select("a[href]"):
            href = str(link["href"]).strip()
            if not href:
                continue
            if ".." in unquote(href).replace("\\", "/").split("/"):
                logger.debug(f"Skipping index link with path traversal: {href}")
                continue
            url = urljoin(self.INDEX_URL + "/", href)
            # Luna FIX round 1 (PR #660): host validated FIRST (scheme,
            # exact allowlisted host, no credentials, default port), then
            # the exact /cjenici/ path shape, then the file name and OIB —
            # a foreign-host link with a matching path never reaches
            # selection.
            if not self._is_chain_url(url):
                continue
            parts = urlsplit(url)
            # The published hrefs are plain (hyphens for spaces), but decode
            # first anyway and reject residual escapes after one decode
            # (#651 r1).
            decoded_path = unquote(parts.path)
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
            m = FILENAME_PATTERN.match(file_name)
            if m is None:
                # aktualno-proizvodi-<storeid>.csv and anything else that
                # is not a _robe_ file: skipped.
                continue
            # Pin the chain OIB (#658 r1 pattern).
            if m.group("oib") != self.OIB:
                continue
            try:
                published = datetime.datetime.strptime(
                    m.group("date") + m.group("time"), "%Y%m%d%H%M"
                )
            except ValueError:
                logger.warning(
                    f"{self.CHAIN}: skipping {file_name!r}: invalid date {m.group('date')}"
                )
                continue
            if published.date() > date:
                continue
            # Luna FIX round 1 (PR #660): deterministic tie-break — when
            # date AND time are equal, the higher file id wins (never the
            # first index link).
            key = m.group("store_id")
            stamp = (published, int(m.group("fileid")))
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
        # The address is hyphen-separated; the city is the last token.
        addr_tokens = m.group("addr").split("-")
        city = addr_tokens[-1].replace("-", " ").title()
        address = " ".join(addr_tokens[:-1]).replace("-", " ").strip()
        return Store(
            chain=self.CHAIN,
            store_id=m.group("store_id"),
            name=f"{self.STORE_NAME_PREFIX} {city}",
            store_type=STORE_TYPE_MAP.get("MESNICA", "butcher"),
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
            (
                v
                for k, v in row.items()
                if k and k.strip().lower() == "maloprodajna_cijena"
            ),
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
        # The published files carry no BOM, but strip one defensively; the
        # header is already lowercase.
        content = content.lstrip("\ufeff")
        return super().parse_csv(content, delimiter=delimiter)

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
    crawler = RavlicCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    if not stores:
        print("No stores returned.")
    elif not stores[0].items:
        print(stores[0])
        print("No products in the first store.")
    else:
        print(stores[0])
        print(stores[0].items[0])
