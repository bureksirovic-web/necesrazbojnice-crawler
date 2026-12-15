"""
Bio& bio (biobio.hr) organic grocery price list
(bureksirovic-web/necesrazbojnice-crawler#642, mirrors hr#902).

The chain publishes one daily CSV cjenik on the public page
https://www.biobio.hr/cjenik-proizvoda/. The page lists the recent
publications as absolute links under

    /upload_data/digital_pricelists/web/<hash>/proizvodi-web-webshop-web-<N>-<YYYYMMDD>T<HHMMSS>.csv

(e.g. ``.../eab1afb7.../proizvodi-web-webshop-web-80-20261215T010954.csv``,
captured 2026-12-15). The trailing ``<N>`` is a per-publication counter
that moves day to day (65 → 80 across the six files listed at probe
time), so it is NOT a store identity: the chain is a single webshop and
the store is ``store_id="web"``, ``store_type="webshop"`` (the
Aromatica/Bauhaus pattern). The publication date and time come from the
file name; for the wanted date the newest file published ON OR BEFORE
that date wins (a file published after the wanted date is skipped).

File schema (measured byte-for-byte on the 2026-12-15 capture,
tests/fixtures/biobio/sample.csv): UTF-8 WITH BOM, LF line endings,
";" delimited, dot decimal prices, header

    naziv;sifra;marka;jedinica_mjere;cijena_za_jedinicu_mjere;
    maloprodajna_cijena;poseban_oblik_prodaje;
    naziv_posebnog_oblika_prodaje;sidrena_cijena;barkod;dostupnost

"maloprodajna_cijena" is the retail price (every measured row carries a
valid positive price); "cijena_za_jedinicu_mjere" and "sidrena_cijena"
are published empty (the base falls unit_price back to the retail price;
no anchor is invented). "dostupnost" is the NN 101/2026 availability
flag (dostupno/nedostupno). "poseban_oblik_prodaje" is the yes/no
special-sale flag and "naziv_posebnog_oblika_prodaje" its name (empty
on every measured row).

MEASURED CORRECTION (hr#902 premise): the feed carries NO EANs — 0 of
3046 measured rows have a non-empty "barkod". The chain joins the
no-EAN chains (Aromatica pattern): rows synthesize "biobio:<sifra>"
through USE_CHAIN_ID_FOR_INVALID_GTIN (the #416 mechanism); "sifra" is
the chain product identifier (distinct on every measured row) and is
used as product_id. A valid GTIN that ever appears in "barkod" is
preserved as-is by the base. Comparison across chains therefore relies
on name/brand matching, not EAN.

Rows with a missing, malformed or non-positive price are skipped in
keep_row (the Aromatica/Skupnjak pattern): no product is ever emitted
without a valid price. The store carries the chain display name; the
file publishes no address, so street/city/zipcode stay empty and no
coordinate is invented (#93).

Politeness (Aromatica pattern): REQUEST_DELAY = 2.0, robots.txt checked
before every fetch and fails closed, descriptive User-Agent. A file
that fails to download or parse — or an index with no recognized price
lists — marks the chain incomplete (blocked flag + CrawlerBlocked);
CrawlerBlocked is propagated, never swallowed.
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


class BiobioCrawler(BaseCrawler):
    """Crawler for Bio& bio (biobio.hr) organic grocery prices."""

    CHAIN = "biobio"
    BASE_URL = "https://www.biobio.hr"
    INDEX_URL = f"{BASE_URL}/cjenik-proizvoda/"

    USER_AGENT = (
        "cjena-hr-crawler/1.0 "
        "(+https://github.com/bureksirovic-web/necesrazbojnice-crawler; "
        "grocery price-list research, issue #642)"
    )

    REQUEST_DELAY = 2.0

    # The barkod column is published empty on every measured row (the
    # chain publishes no EANs); when it carries no valid GTIN the row
    # synthesizes "biobio:<sifra>" through the #416 mechanism.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    ALLOWED_HOSTS = {"www.biobio.hr"}

    STORE_NAME = "Bio& bio"

    # The published file name shape:
    #   proizvodi-web-webshop-web-<N>-<YYYYMMDD>T<HHMMSS>.csv
    # <N> is a per-publication counter, not a store identity.
    FILE_NAME_PATTERN = re.compile(
        r"proizvodi-web-webshop-web-(?P<file>\d+)-"
        r"(?P<date>\d{8})T(?P<time>\d{6})\.csv$"
    )

    # The full published path shape (Luna FIX, PR #643 round 1): a link
    # is accepted only when its path is EXACTLY
    # /upload_data/digital_pricelists/web/<64 hex>/<file name>. The
    # encoded-separator traversal (%2e%2e%2f, double-encoded variants)
    # cannot survive an exact-shape match: any deviation — extra
    # segments, "..", a foreign prefix — fails the pattern and the link
    # is rejected before fetch_text ever sees it.
    PATH_PATTERN = re.compile(
        r"^/upload_data/digital_pricelists/web/[0-9a-f]{64}/"
        r"proizvodi-web-webshop-web-\d+-\d{8}T\d{6}\.csv$"
    )

    PRICE_MAP = {
        # "maloprodajna_cijena" is the retail price;
        # "cijena_za_jedinicu_mjere" is empty on every measured row (the
        # base falls it back to the retail price); "sidrena_cijena" is
        # the NN 132/2026 anchor price (empty on every measured row).
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        # "sifra" is the chain product identifier (binding decision);
        # it also feeds the synthesized barcode (USE_CHAIN_ID...).
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("", False),  # not published, part of the name
        "unit": ("jedinica_mjere", False),
        # The barcode column; empty on every measured row, synthesized
        # by the base (USE_CHAIN_ID_FOR_INVALID_GTIN).
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        # The NN 101/2026 special-form-of-sale name; empty on every
        # measured row (stays None: no promotion).
        "special_sale_type": ("naziv_posebnog_oblika_prodaje", False),
    }

    BOOL_MAP = {
        # NN 101/2026 availability flag (dostupno/nedostupno). An
        # unrecognized token yields None (absence is not "unavailable").
        "available": ("dostupnost", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "barkod",
        "dostupnost",
        "sidrena_cijena",
    ]

    OPTIONAL_COLUMNS = [
        "marka",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "poseban_oblik_prodaje",
        "naziv_posebnog_oblika_prodaje",
    ]

    def __init__(self):
        super().__init__()
        self.client.headers["User-Agent"] = self.USER_AGENT
        self._install_redirect_guard(self.client)
        self._robots: dict[str, RobotFileParser | None] = {}

    def _install_redirect_guard(self, client: httpx.Client) -> None:
        """Luna FIX round 2 (PR #643): the base client follows redirects,
        and _is_chain_url validates only the INITIAL URL — an accepted
        biobio.hr link could redirect the fetch to another host. Every
        hop must stay on the allowlisted host over HTTPS, default port,
        no credentials; a redirect elsewhere fails closed. The event
        hook fires on EVERY request httpx sends, redirects included, so
        the check covers the whole chain (the response-event path only
        sees hops httpx already resolved).

        Luna FIX round 3: the installer is a method so the tests exercise
        the PRODUCTION wiring — they swap in a MockTransport client and
        call this exact installer, so removing or breaking the hook from
        __init__ fails the tests.
        """

        def _guard_hop(request: httpx.Request) -> None:
            if not self._is_chain_url(str(request.url)):
                raise CrawlerBlocked(
                    f"{self.CHAIN}: request off the allowlisted host: {request.url}"
                )

        client.event_hooks["request"].append(_guard_hop)

    # -- robots.txt (RFC 9309, Aromatica pattern) ----------------------------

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
            status = err.response.status_code
            if status < 500 and status not in (403, 429):
                logger.info(
                    f"{self.CHAIN}: robots.txt returned HTTP {status}; allowing all"
                )
                parser = None
            else:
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
        """Download the index page and select the price-list file.

        Returns:
            List of (file URL, file name) for the winning publication:
            the newest file published on or before the wanted date.

        Raises:
            ValueError: No recognized price list on or before the date.
            CrawlerBlocked: The index download is refused.
        """
        content = self.fetch_text(self.INDEX_URL, encodings=["utf-8-sig"])
        return self.get_index_page(content, date)

    def get_index_page(self, html: str, date: datetime.date) -> list[tuple[str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        best: tuple[tuple[int, int], str, str] | None = None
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
            # Exact published path shape (Luna FIX round 1): the raw path
            # must be the price-list directory + the file name. Luna FIX
            # round 4: the raw path must ALSO equal its own decoded form
            # (no percent-escapes at all) — a server-side decode of
            # %2e%2e / %2f / %30-style escapes can reshape the path after
            # validation, so any escape in the raw path is rejected before
            # the join, and dot segments never survive either.
            raw_path = parts.path
            if unquote(raw_path) != raw_path or ".." in raw_path.split("/"):
                logger.debug(f"Skipping index link with encoded path: {href}")
                continue
            if self.PATH_PATTERN.match(raw_path) is None:
                logger.debug(f"Skipping index link outside the price-list path: {href}")
                continue
            file_name = raw_path.rsplit("/", 1)[-1]
            m = self.FILE_NAME_PATTERN.search(file_name)
            if m is None:
                continue
            try:
                published = datetime.datetime.strptime(m.group("date"), "%Y%m%d").date()
            except ValueError:
                logger.warning(
                    f"{self.CHAIN}: skipping {file_name!r}: invalid date {m.group('date')}"
                )
                continue
            if published > date:
                logger.debug(f"Skipping file published after {date}: {file_name}")
                continue
            key = (int(m.group("date")), int(m.group("time")))
            if best is None or key > (best[0][0], best[0][1]):
                best = (key, url, file_name)
        if best is None:
            raise ValueError(
                f"{self.CHAIN}: no price-list links on or before {date} in {self.INDEX_URL}"
            )
        return [(best[1], best[2])]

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
            (v for k, v in row.items() if k and k.lower() == "maloprodajna_cijena"),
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
        row = {k.lower(): v for k, v in row.items() if k is not None}
        return super().parse_csv_row(row)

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
            try:
                # The published file is UTF-8 WITH BOM; utf-8-sig strips it.
                text = self.fetch_text(url, encodings=["utf-8-sig"])
                store = Store(
                    chain=self.CHAIN,
                    store_id="web",
                    name=self.STORE_NAME,
                    store_type="webshop",
                    city="",
                    street_address="",
                    zipcode="",
                    lat=None,
                    lon=None,
                )
                store.items = self.parse_csv(text, delimiter=";")
            except CrawlerBlocked:
                self.blocked = True
                raise
            except Exception as e:
                logger.error(f"{self.CHAIN}: webshop file unusable: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: chain incomplete — price list failed"
                ) from e

            # Per-price provenance (#581): the file name carries the
            # publication date; recorded as-is, never guessed.
            m = self.FILE_NAME_PATTERN.search(file_name)
            published = (
                datetime.datetime.strptime(m.group("date"), "%Y%m%d").date()
                if m
                else date
            )
            for item in store.items:
                item.source_file = file_name
                item.source_url = url
                item.published_date = published

            logger.info(f"{self.CHAIN} web: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = BiobioCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    if not stores:
        print("No stores returned.")
    elif not stores[0].items:
        print(stores[0])
        print("No products in the first store.")
    else:
        print(stores[0])
        print(stores[0].items[0])
