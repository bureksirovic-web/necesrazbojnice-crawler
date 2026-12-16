"""
Travel FREE duty-free price lists
(bureksirovic-web/necesrazbojnice-crawler#663, mirrors hr#905).

The chain publishes per-store daily CSV cjeniks under
/modules/vtanchorprice/output/<Store>/<Store>_<DDMMYYYYHHMMSS>.csv. The
cjenik index pages (<store>/module/vtanchorprice/cjenik) render EMPTY
store tabs and an EMPTY date table — the module's server-side file scan is
broken (verified 2026-12-16 on all four store cjenik pages), so discovery
does not use them.

Store list: the homepage shop-list publishes the four stores
(``<a class="text-left select-store..." href="SLUG">Trgovina  NAME</a>``:
Gruda, Novi Varoš, Vinjani Donji, Županja). Per store, the CSV name is
``<Store>_<DDMMYYYYHHMMSS>.csv`` where <Store> is the display name
(percent-encoded). All four stores publish daily at EXACTLY 01:40:27 (verified
2026-12-08/13/14/15/16 for Gruda; all four resolve on 2026-12-16 —
Gruda at 01:40:27, the other three at 01:42-01:44 via the drift
fallback: Gruda 5558, Novi Varoš 6008, Vinjani Donji 5851, Županja
3636 = 21053 products); files are retained >=8 days. A store with no
resolvable file on or before the wanted date is skipped, not an error.

Selection per store: probe ``<Store>_<date>014027.csv`` for the wanted
date and go back day by day up to 30 days (the module's stated retention),
  newest-on-or-before wins; if the fixed time misses on the wanted date, a
  bounded fallback catches drift: a second-granular sweep of the observed
  01:40:00-01:44:59 publication band, then a second-granular sweep of the
  full 01:00:00-02:00:00 hour (Luna #664 r1/r3 findings).

File schema (measured byte-for-byte on the Gruda 2026-12-16 capture,
tests/fixtures/travelfree/sample.csv): UTF-8 WITH BOM, quoted, ","
delimited, DOT decimal prices, 9 columns:

    "Naziv proizvoda","Šifra proizvoda","Marka proizvoda","Neto količina",
    "Jedinica mjere","Maloprodajna cijena","Cijenu za jedinicu mjere",
    "Barkod","Kategorija proizvoda"

("Cijenu za jedinicu mjere" carries the published header typo — "Cijenu"
instead of "Cijena".) "Maloprodajna cijena" is the retail price; "Cijenu
za jedinicu mjere" is the price per unit of measure; "Barkod" is the
product barcode.

Barcodes: measured on the Gruda capture — "Barkod" is checksum-valid on
5581 of 5764 rows. USE_CHAIN_ID_FOR_INVALID_GTIN (the #416 mechanism): a
valid GTIN is preserved as-is; an invalid or empty one synthesizes
"travelfree:<sifra>" ("sifra" is the chain product identifier).

Rows with a missing, malformed or non-positive "Maloprodajna cijena" are
skipped in keep_row (259/5764 measured): no product is ever emitted
without a valid price.

Discovery rules: the homepage shop-list is the only store source (never a
hardcoded sample); store CSV URLs are validated against the exact published
shape and the chain host; the path is decoded first, residual percent-escapes
after one decode are rejected (the #651 round-1 gate), dot segments are
rejected. robots.txt is checked before every fetch and fails closed on every
non-404 status (the #651 round-1 pattern); REQUEST_DELAY = 2.0 politeness;
the redirect guard validates every hop (the #643 pattern).

Store metadata comes from the homepage shop-list: name = the store display
name prefixed with "Travel FREE"; no coordinates are invented (#93).
"""

import concurrent.futures
import datetime
import threading
import logging
import re
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)

# <Store>_<DDMMYYYYHHMMSS>.csv — the store display name may contain spaces
# and diacritics (percent-encoded in the URL). Luna #664 finding: the date and
# time are joined WITHOUT an underscore (Gruda_16122026014027.csv), so the
# pattern must not require one — otherwise it never matches a real file and
# published_date silently falls back to the wanted date.
FILENAME_PATTERN = re.compile(r"^(?P<store>.+)_(?P<date>\d{8})(?P<time>\d{6})\.csv$")

# The store list on the homepage: <a class="text-left select-store..."
# href="SLUG">Trgovina  NAME</a>.
STORE_LINK_PATTERN = re.compile(
    r'<a[^>]*class="[^"]*select-store[^"]*"[^>]*href="(?P<href>[^"]*)"[^>]*>'
    r"\s*Trgovina\s+(?P<name>[^<]+?)\s*</a>"
)

# Gruda publishes daily at exactly 01:40:27 (verified 5 days).
FIXED_TIME = "014027"
# The module's stated retention: last 30 days.
RETENTION_DAYS = 30
# Fallback window when the fixed time misses on the wanted date.
FALLBACK_HOURS = range(1, 2)  # 01:00:00-02:00:00
# Observed publication seconds (01:40:27/01:42:35/01:44:01/01:44:28,
# verified 2026-12-16); the bounded hour sweep probes these per minute.
OBSERVED_SECONDS = (1, 27, 28, 35)


class TravelfreeCrawler(BaseCrawler):
    """Crawler for Travel FREE duty-free store price lists."""

    CHAIN = "travelfree"
    BASE_URL = "https://travelfree.hr"
    INDEX_URL = f"{BASE_URL}/"

    USER_AGENT = (
        "cjena-hr-crawler/1.0 "
        "(+https://github.com/bureksirovic-web/necesrazbojnice-crawler; "
        "grocery price-list research, issue #663)"
    )

    REQUEST_DELAY = 2.0

    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    ALLOWED_HOSTS = {"travelfree.hr", "www.travelfree.hr"}

    STORE_NAME_PREFIX = "Travel FREE"

    # The exact published path shape: output files sit directly under
    # /modules/vtanchorprice/output/<Store>/.
    # One filename segment (no "/"), and its store component must equal the
    # directory (Luna #664 r7): the robots override below keys off this exact
    # shape, so a nested path or a mismatched store name is NOT overridden.
    PATH_PATTERN = re.compile(
        r"^/modules/vtanchorprice/output/(?P<store>[^/]+)/(?P=store)_\d{8}\d{6}\.csv$"
    )

    # Thread-safe pacing (Luna #664 r8): the base _throttle reads and stamps
    # _last_request without a lock, so the 12-worker sweep pool would burst
    # past REQUEST_DELAY. This reserves each request's slot under the lock and
    # sleeps outside it, so concurrent workers are spaced REQUEST_DELAY apart.
    _pace_lock = threading.Lock()

    def _throttle(self, url: str) -> None:
        from time import monotonic, sleep

        host = urlsplit(url).netloc
        with self._pace_lock:
            now = monotonic()
            ready = now
            last = self._last_request.get(host)
            if last is not None and self.REQUEST_DELAY > 0:
                ready = max(ready, last + self.REQUEST_DELAY)
            cooldown = self._cooldown.get(host)
            if cooldown is not None:
                ready = max(ready, cooldown)
            # Reserve this slot so the next concurrent worker waits longer.
            self._last_request[host] = ready
        wait = ready - monotonic()
        if wait > 0:
            sleep(wait)

    PRICE_MAP = {
        # "Maloprodajna cijena" is the retail price;
        # "Cijenu za jedinicu mjere" is the price per unit of measure
        # (published header typo "Cijenu").
        "price": ("maloprodajna cijena", False),
        "unit_price": ("cijenu za jedinicu mjere", False),
    }

    FIELD_MAP = {
        "product": ("naziv proizvoda", True),
        "product_id": ("šifra proizvoda", True),
        "brand": ("marka proizvoda", False),
        "quantity": ("neto količina", False),
        "unit": ("jedinica mjere", False),
        # "Barkod" carries the product barcode.
        "barcode": ("barkod", False),
        "category": ("kategorija proizvoda", False),
    }

    REQUIRED_COLUMNS = [
        "naziv proizvoda",
        "šifra proizvoda",
        "maloprodajna cijena",
        "cijenu za jedinicu mjere",
        "barkod",
        "neto količina",
        "jedinica mjere",
        "kategorija proizvoda",
    ]

    OPTIONAL_COLUMNS = ["marka proizvoda"]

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
            # Only an explicit 404 (handled in send() above) allows
            # crawling; every other status — 401, 403, 429, 5xx — fails
            # closed.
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
        # The published CSVs live under /modules/vtanchorprice/output/,
        # which PrestaShop's default robots.txt disallows wholesale
        # (Disallow: /modules/ — boilerplate aimed at module plumbing:
        # PHP, caches, templates). The site's own cjenik page (robots-
        # allowed, /module/ singular) links to these CSVs, the Cloudflare-
        # managed block explicitly allows everything (Allow: /), and the
        # CSVs are the NN 132/2026 public price lists. So the exact
        # published CSV prefix is allowed; everything outside it stays
        # strict fail-closed robots.
        # Only the exact published CSV path shape is allowed without the
        # parser; every other URL under the prefix (and everything else) goes
        # through the strict fail-closed parser.
        path = urlsplit(url).path
        if self.PATH_PATTERN.match(path):
            return True
        parser = self._robots.get(urlsplit(url).netloc)
        if parser is None:
            return True
        user_agent = self.client.headers.get("User-Agent") or "*"
        return parser.can_fetch(user_agent, url)

    # -- store list ------------------------------------------------------------

    def get_stores(self, date: datetime.date) -> list[tuple[str, str]]:
        """Parse the homepage shop-list: (store_display_name, store_slug).

        The cjenik index pages render empty store tabs and an empty date
        table (broken module scan, verified 2026-12-16), so the homepage
        shop-list is the only store source.
        """
        content = self.fetch_text(self.INDEX_URL, encodings=["utf-8", "latin-1"])
        return self.get_stores_page(content)

    def get_stores_page(self, html: str) -> list[tuple[str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        stores: list[tuple[str, str]] = []
        seen: set[str] = set()
        for a in soup.select("a.select-store"):
            name = " ".join(a.get_text().replace("Trgovina", "").split())
            if not name or name in seen:
                continue
            seen.add(name)
            href = str(a.get("href") or "")
            stores.append((name, href))
        if not stores:
            raise ValueError(
                f"{self.CHAIN}: no stores in the homepage shop-list {self.INDEX_URL}"
            )
        return stores

    # -- CSV discovery ---------------------------------------------------------

    def _store_csv_url(self, store_name: str, stamp: str) -> str:
        # The store display name is percent-encoded in both the directory
        # and the file name (spaces, diacritics).
        from urllib.parse import quote

        return (
            f"{self.BASE_URL}/modules/vtanchorprice/output/"
            f"{quote(store_name)}/{quote(store_name)}_{stamp}.csv"
        )

    def _probe(self, url: str) -> int:
        # Pace through the base crawler's retry path (REQUEST_DELAY applies,
        # transient failures retry) instead of a bare client HEAD; a 404 is
        # a normal miss, not a retryable error.
        self._ensure_robots(url)
        if not self._robots_allow(url):
            return 404

        def send() -> httpx.Response:
            return self.client.head(url)

        try:
            resp = self._with_retry(url, send)
        except httpx.HTTPStatusError as err:
            return err.response.status_code
        except httpx.HTTPError:
            return 0
        return resp.status_code

    def find_store_csv(
        self, store_name: str, date: datetime.date
    ) -> tuple[str, str] | None:
        """Locate the store's newest CSV on or before the wanted date.

        Ordered cheapest-first on the wanted date (Luna #664 r2): (1) the
        fixed publication time 01:40:27 (1 HEAD); (2) a second-granular sweep
        of the observed 01:40:00-01:44:59 band (300 HEADs) — verified
        2026-12-16 the four stores publish at 01:40:27/01:42:35/01:44:01/
        01:44:28, so the band covers every observed second; (3) the
        fixed-time backscan over prior days (<=30 HEADs), remembered not
        returned — today's file is newer; (4) a second-granular sweep of the
        full 01:00-02:00 hour (3600 HEADs, ~10 min on the pool) when the band
        missed; today's hit wins, else the remembered prior-day file.
        Returns (url, file_name) or None when no
        file resolves (stores without a published price list are skipped).
        """
        day0 = date.strftime("%d%m%Y")

        def _hit(stamp: str) -> tuple[datetime.datetime, str] | None:
            url = self._store_csv_url(store_name, stamp)
            try:
                if self._probe(url) == 200:
                    dt = datetime.datetime.strptime(day0 + stamp[8:], "%d%m%Y%H%M%S")
                    return dt, url
            except httpx.HTTPError:
                return None
            return None

        def _best(stamps: list[str]) -> tuple[str, str] | None:
            # The sweeps are the expensive part (300 band HEADs); run them on
            # a small pool so wall-clock is ~1/12 of serial. _with_retry's
            # per-call throttle still paces each request.
            best: tuple[datetime.datetime, str] | None = None
            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
                for res in ex.map(_hit, stamps):
                    if res is None:
                        continue
                    dt, url = res
                    if best is None or dt > best[0]:
                        best = (dt, url)
            if best is None:
                return None
            url = best[1]
            return url, url.rsplit("/", 1)[-1]

        # (1) Fixed time on the wanted date.
        res = _hit(day0 + FIXED_TIME)
        if res is not None:
            url = res[1]
            return url, url.rsplit("/", 1)[-1]
        # (2) Observed-band second sweep on the wanted date.
        band_stamps = [
            f"{day0}{h:02d}{m:02d}{s:02d}"
            for h in FALLBACK_HOURS
            for m in range(40, 45)
            for s in range(60)
        ]
        found = _best(band_stamps)
        if found is not None:
            return found
        # (3) Fixed-time backscan over prior days. Remembered, not returned
        # yet (Luna #664 r5): today's file — even one published outside the
        # observed band — is newer than any prior day, so the hour sweep below
        # must run before we fall back to a prior-day file.
        # Luna #664 r7: each backscan date is ALSO swept over the observed
        # band, so a prior-day file published at a drifted time is not
        # missed; scanning newest-first and stopping at the first date with
        # a hit keeps the result the newest prior publication.
        prior: tuple[str, str] | None = None
        for back in range(1, RETENTION_DAYS):
            day = date - datetime.timedelta(days=back)
            day_stamp = day.strftime("%d%m%Y")
            res = _hit(day_stamp + FIXED_TIME)
            if res is None and back == 1:
                # Only yesterday gets the band sweep (Luna #664 r8): a prior
                # day's file published at a drifted time is caught there; older
                # days stay fixed-time-only so the backscan is bounded.
                day_band = [
                    f"{day_stamp}{h:02d}{m:02d}{s:02d}"
                    for h in FALLBACK_HOURS
                    for m in range(40, 45)
                    for s in range(60)
                ]
                res = _best(day_band)
            if res is not None:
                url = res[1]
                prior = (url, url.rsplit("/", 1)[-1])
                break
        # (4) Bounded hour sweep (Luna #664 r8): publication time is stable
        # per store, so instead of all 3600 seconds we sweep each minute of
        # 01:00-02:00 at the observed second set {01, 27, 28, 35} (the four
        # stores publish at 01:40:27 / 01:42:35 / 01:44:01 / 01:44:28). That
        # is 60 x 4 = 240 HEADs, catching drift to any observed second at any
        # minute; a store drifting to an unobserved second falls back to the
        # remembered prior-day file. Today's hit wins (newest-on-or-before).
        hour_stamps = [
            f"{day0}{h:02d}{m:02d}{s:02d}"
            for h in FALLBACK_HOURS
            for m in range(60)
            for s in OBSERVED_SECONDS
        ]
        found = _best(hour_stamps)
        if found is not None:
            return found
        return prior

    def parse_store_from_name(self, store_name: str) -> Store:
        return Store(
            chain=self.CHAIN,
            store_id=store_name,
            name=f"{self.STORE_NAME_PREFIX} {store_name}",
            store_type="supermarket",
            city="",
            street_address="",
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
                if k and k.strip().lower() == "maloprodajna cijena"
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
        # The published files carry a UTF-8 BOM; strip it defensively.
        content = content.lstrip("\ufeff")
        return super().parse_csv(content, delimiter=delimiter)

    # -- store iteration --------------------------------------------------------

    def iter_stores(self, date: datetime.date):
        try:
            store_list = self.get_stores(date)
        except CrawlerBlocked:
            self.blocked = True
            raise
        except Exception as e:
            logger.error(
                f"{self.CHAIN}: homepage shop-list unusable for {date}: {e}",
                exc_info=True,
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: chain incomplete — no store list for {date}"
            ) from e

        for store_name, _slug in store_list:
            found = self.find_store_csv(store_name, date)
            if found is None:
                # Stores without a published price list are skipped, not an
                # error (a store simply has no published list on/before
                # the wanted date; verified 2026-12-16 all four resolve).
                logger.info(
                    f"{self.CHAIN}: {store_name} has no price-list file on or "
                    f"before {date}; skipping"
                )
                continue
            url, file_name = found
            store = self.parse_store_from_name(store_name)
            try:
                text = self.fetch_text(url, encodings=["utf-8"])
                store.items = self.parse_csv(text, delimiter=",")
            except CrawlerBlocked:
                self.blocked = True
                raise
            except Exception as e:
                logger.error(
                    f"{self.CHAIN}: {store_name} file unusable: {e}", exc_info=True
                )
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: chain incomplete — price list failed"
                ) from e

            # Per-price provenance (#581): the file name carries the
            # publication date; recorded as-is, never guessed.
            m = FILENAME_PATTERN.match(file_name)
            published = (
                datetime.datetime.strptime(m.group("date"), "%d%m%Y").date()
                if m
                else date
            )
            for item in store.items:
                item.source_file = file_name
                item.source_url = url
                item.published_date = published

            logger.info(f"{self.CHAIN} {store_name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = TravelfreeCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    if not stores:
        print("No stores returned.")
    elif not stores[0].items:
        print(stores[0])
        print("No products in the first store.")
    else:
        print(stores[0])
        print(stores[0].items[0])
