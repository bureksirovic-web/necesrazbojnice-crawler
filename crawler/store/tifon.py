"""
Tifon (MOL group fuel stations) NN 101/2026 retail price lists
(bureksirovic-web/necesrazbojnice-crawler#685, mirrors hr#906, coverage
sweep #884).

Tifon publishes daily per-station goods CSVs listed on an index page at
https://tifon.hr/hr/vozite-se-s-nama/popis-maloprodajnih-cijena/ (54
station files at probe 2026-12-17; only the wanted date's folder is
listed, links are site-relative):

    /images/tifon/price-lists/20261217/products/benzinska-postaja-<slug>-<code>-<sub>-<DD-MM-YYYY>-<HHMM>.csv

e.g. .../benzinska-postaja-banici-slano-054t-000-17-12-2026-0600.csv.
Per store, the file with the newest date ON OR BEFORE the wanted date
wins, tie-breaking same-day files by the filename time; an exact
date+time tie resolves by the lexicographically greatest
(file_name, url), independent of index order.

File schema (measured byte-for-byte on the Banići-Slano 2026-12-17
capture, tests/fixtures/tifon/sample.csv): UTF-8 WITH BOM, CRLF, ";"
delimited, COMMA decimals ("99,29"), 12 columns:

    Naziv proizvoda;Šifra;Marka;Neto količina;Jedinica mjere;
    Cijena za jedinicu mjere (ako je primjenjivo);Maloprodajna cijena;
    Poseban oblik prodaje (DA / NE);Naziv posebnog oblika prodaje;
    Bazna cijena;Barkod (ako ima);Dostupnost (dostupan ili nedostupan)

"Maloprodajna cijena" is the retail price (all 1279 measured rows carry
a valid positive figure); "Cijena za jedinicu mjere (ako je primjenjivo)"
is the price per unit of measure; "Bazna cijena" is the NN 132/2026
anchor price. The NN 101 special form of sale is split per
docs/crawler.md: the "Poseban oblik prodaje (DA / NE)" flag is
BOOL_MAP on_special, "Naziv posebnog oblika prodaje" is the sale name
(special_sale_type), and on explicit DA rows the published price is the
sale price and is mirrored into special_price in fix_product_data
(Konzum/Ekupi pattern). "Dostupnost" is the NN 101/2026 availability
flag (dostupan/nedostupan).

Barcodes: measured on the Banići-Slano capture — "Barkod (ako ima)"
carries the product barcode; checksum-valid on 1271 of 1279 rows.
USE_CHAIN_ID_FOR_INVALID_GTIN (the #416 mechanism): a valid GTIN is
preserved as-is; an invalid or empty one synthesizes "tifon:<šifra>"
("Šifra" is the chain product identifier).

Rows with a missing, malformed or non-positive "Maloprodajna cijena"
are skipped in keep_row (the Ravlic/Skupnjak pattern): no product is
ever emitted without a valid price.

Quantity reconciliation (#690 review round 2): "Neto količina" is mapped
to quantity, but the feed sometimes contradicts the pack size written in
the product name (a "RAKIJA TRAVARICA 0,1 L" published as 0,0100 L, a
144-count "NUTELLA&GO T1x144" tray published as 1,0000 KOM). Before the
quantity is stored it is reconciled name-first through the #482
canonicalise_pack rule: a measured-size contradiction in the same
dimension is rewritten to the name's size in the feed's unit; a
contradicting piece count (a "<n>x<m>" multipack token, never a
dimension triple like "32x16x40") is omitted (empty string) rather than
published as a wrong package size. Consistent rows pass through
byte-identical.

Discovery rules: the index page is the only source of file names (never
a hardcoded sample); links are validated against the exact published
shape and the chain host; raw paths must be plain ASCII with no percent
escapes (a stronger form of the #651 round-1 gate), and dot segments are
rejected. robots.txt is checked before every fetch and
fails closed on every status other than 200 (an explicit 404 allows all;
the #651 round-1 pattern);
REQUEST_DELAY = 2.0 politeness; the redirect guard validates every hop
(the #643 pattern). The index URL without the trailing slash 301s to
it; the same-host redirect is followed by the guard.

Store metadata comes from the file name: store_id is "<code>-<sub>"
(e.g. "054t-000"); name = "Tifon <City>"; city is the last slug token
title-cased (ravlic precedent; no gazetteer); street_address is the
remaining slug tokens joined by spaces; store_type is the existing
generic physical type "store". No coordinates are invented (#93);
geocoding is a later ticket.

The feed carries station goods only, no fuel rows: tifon stays OUT of
FUEL_SEARCH_CHAINS (parent DECISION on #685).
"""

import datetime
import logging
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from crawler.store.models import Store
from service.pack_size import (
    QuantityFamily,
    _named_piece_multipack,
    _normalise_unit,
    canonicalise_pack,
)

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)

# benzinska-postaja-<slug>-<code>-<sub>-<DD-MM-YYYY>-<HHMM>.csv
FILENAME_PATTERN = re.compile(
    r"^benzinska-postaja-(?P<slug>[a-z0-9-]+)-(?P<code>\d{3}[a-z])-"
    r"(?P<sub>\d{3})-(?P<date>\d{2}-\d{2}-\d{4})-(?P<time>\d{4})\.csv\Z"
)


class TifonCrawler(BaseCrawler):
    """Crawler for Tifon (MOL group) fuel-station goods price lists."""

    CHAIN = "tifon"
    BASE_URL = "https://tifon.hr"
    # The URL without the trailing slash 301s to this one; the same-host
    # redirect is followed by the guard.
    INDEX_URL = f"{BASE_URL}/hr/vozite-se-s-nama/popis-maloprodajnih-cijena/"

    USER_AGENT = (
        "cjena-hr-crawler/1.0 "
        "(+https://github.com/bureksirovic-web/necesrazbojnice-crawler; "
        "grocery price-list research, issue #685)"
    )

    REQUEST_DELAY = 2.0
    MAX_REDIRECTS = 20

    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    ALLOWED_HOSTS = {"tifon.hr", "www.tifon.hr"}

    STORE_NAME_PREFIX = "Tifon"

    # The exact published path shape: the files sit under
    # /images/tifon/price-lists/<YYYYMMDD>/products/.
    PATH_PATTERN = re.compile(
        r"^/images/tifon/price-lists/(?P<folder>\d{8})/products/"
        r"benzinska-postaja-(?P<slug>[a-z0-9-]+)-(?P<code>\d{3}[a-z])-"
        r"(?P<sub>\d{3})-(?P<date>\d{2}-\d{2}-\d{4})-(?P<time>\d{4})\.csv\Z"
    )

    PRICE_MAP = {
        # "Maloprodajna cijena" is the retail price;
        # "Cijena za jedinicu mjere (ako je primjenjivo)" is the price
        # per unit of measure; "Bazna cijena" is the NN 132/2026 anchor.
        "price": ("Maloprodajna cijena", False),
        "unit_price": ("Cijena za jedinicu mjere (ako je primjenjivo)", False),
        "anchor_price": ("Bazna cijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv proizvoda", True),
        "product_id": ("Šifra", True),
        "brand": ("Marka", False),
        "quantity": ("Neto količina", False),
        "unit": ("Jedinica mjere", False),
        # "Barkod (ako ima)" carries the product barcode; empty/invalid
        # values are synthesized by the base
        # (USE_CHAIN_ID_FOR_INVALID_GTIN).
        "barcode": ("Barkod (ako ima)", False),
        "category": ("", False),  # not published
        # The sale NAME column per docs/crawler.md:578; the DA/NE flag
        # itself is BOOL_MAP on_special.
        "special_sale_type": ("Naziv posebnog oblika prodaje", False),
    }

    BOOL_MAP = {
        # NN 101/2026 availability flag (dostupan/nedostupan); an
        # unrecognized token yields None (absence must not be read as
        # "unavailable").
        "available": ("Dostupnost (dostupan ili nedostupan)", False),
        # NN 101/2026 special-form-of-sale DA/NE flag; on explicit DA
        # rows the published price is the sale price (mirrored into
        # special_price in fix_product_data).
        "on_special": ("Poseban oblik prodaje (DA / NE)", False),
    }

    REQUIRED_COLUMNS = [
        "Naziv proizvoda",
        "Šifra",
        "Maloprodajna cijena",
        "Barkod (ako ima)",
        "Cijena za jedinicu mjere (ako je primjenjivo)",
        "Bazna cijena",
        "Neto količina",
        "Jedinica mjere",
        "Poseban oblik prodaje (DA / NE)",
        "Dostupnost (dostupan ili nedostupan)",
    ]

    OPTIONAL_COLUMNS = [
        "Marka",
        "Naziv posebnog oblika prodaje",
    ]

    def __init__(self):
        super().__init__()
        self.client.headers["User-Agent"] = self.USER_AGENT
        self._install_redirect_guard(self.client)
        self._robots: dict[str, RobotFileParser | None] = {}

    @staticmethod
    def _has_dot_segments(path: str) -> bool:
        """Inspect literal and backslash-separated dot segments."""
        normalized = path.replace("\\", "/")
        return any(segment in {".", ".."} for segment in normalized.split("/"))

    @staticmethod
    def _has_unsafe_url_characters(value: str) -> bool:
        return any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value
        )

    @staticmethod
    def _published_timestamp(
        folder: str, date: str, time: str
    ) -> datetime.datetime | None:
        """Require a real folder date matching the file's publication date."""
        try:
            folder_date = datetime.datetime.strptime(folder, "%Y%m%d").date()
            published = datetime.datetime.strptime(date + time, "%d-%m-%Y%H%M")
        except ValueError:
            return None
        return published if folder_date == published.date() else None

    def _validated_path(self, url: str) -> str | None:
        """Return the exact raw path, rejecting every percent escape.

        Published Tifon paths are plain ASCII. Rejecting escapes before
        decoding keeps the exact-path decision and robots.txt evaluation
        on the same URL (encoded separators must not become a bypass).
        """
        if not url or self._has_unsafe_url_characters(url) or "?" in url or "#" in url:
            return None
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        if parts.query or parts.fragment:
            return None
        raw_path = parts.path
        if not raw_path.isascii() or "%" in raw_path:
            return None
        if self._has_dot_segments(raw_path):
            return None
        return raw_path

    def _is_safe_href(self, href: str) -> bool:
        """Check a raw href before urljoin can normalize dot segments."""
        if (
            not href
            or self._has_unsafe_url_characters(href)
            or "?" in href
            or "#" in href
        ):
            return False
        try:
            raw_path = urlsplit(href).path
        except ValueError:
            return False
        if not raw_path.isascii() or "%" in raw_path:
            return False
        return not self._has_dot_segments(raw_path)

    def _is_allowed_request_url(self, url: str, *, allow_robots: bool = False) -> bool:
        """Allow only the index (either slash form) or exact CSVs."""
        if not self._is_chain_url(url):
            return False
        path = self._validated_path(url)
        if path is None:
            return False
        index_path = urlsplit(self.INDEX_URL).path
        if path in {index_path, index_path.rstrip("/")}:
            return True
        if allow_robots and path == "/robots.txt":
            return True
        match = self.PATH_PATTERN.fullmatch(path)
        if match is None:
            return False
        return (
            self._published_timestamp(
                match.group("folder"), match.group("date"), match.group("time")
            )
            is not None
        )

    @staticmethod
    def _resource_key(url: str) -> tuple[str, str, int, str] | None:
        """Canonical identity used for both redirects and loop detection."""
        try:
            parts = urlsplit(url)
            port = parts.port if parts.port is not None else 443
            return (
                parts.scheme.lower(),
                (parts.hostname or "").lower(),
                port,
                parts.path,
            )
        except (ValueError, UnicodeError):
            return None

    def _is_same_resource_redirect(self, current: str, target: str) -> bool:
        """Keep CSV provenance pinned; allow only index slash normalization."""
        current_key = self._resource_key(current)
        target_key = self._resource_key(target)
        if current_key is None or target_key is None:
            return False
        if current_key[:3] != target_key[:3]:
            return False
        current_path = current_key[3]
        target_path = target_key[3]
        if current_path == target_path:
            return True
        index_path = urlsplit(self.INDEX_URL).path
        return {current_path, target_path} == {
            index_path,
            index_path.rstrip("/"),
        }

    def _install_redirect_guard(self, client: httpx.Client) -> None:
        """Backstop every request, including redirect hops, with the exact
        host and URL-shape allowlist. ``fetch_text`` also checks robots for
        every manually followed hop before sending it."""

        def _guard_hop(request: httpx.Request) -> None:
            # The internal robots fetch is the sole reason robots.txt is
            # allowed by the request-hook backstop. fetch_text itself uses
            # the stricter default and can never redirect to robots.txt.
            if not self._is_allowed_request_url(str(request.url), allow_robots=True):
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: request outside the exact URL allowlist: "
                    f"{request.url}"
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
        # Follow redirects ourselves. HTTPX's automatic redirect handling
        # would otherwise normalize a dot-segment target before the request
        # hook sees it and would skip this crawler's per-hop robots check.
        current = url
        seen_resources: set[tuple[str, str, int, str]] = set()
        for _ in range(self.MAX_REDIRECTS + 1):
            # Validate the ORIGINAL url first: canonicalization drops
            # userinfo (and folds host aliases), so checking only the
            # canonical form would let https://user:pass@tifon.hr/... slip
            # past _is_chain_url's userinfo rejection (#690 Nano finding).
            if not self._is_allowed_request_url(current):
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: request outside the exact URL allowlist: {current}"
                )
            # Canonicalize the authority (lowercase host, default port
            # dropped) so base pacing and the 429 cooldown see ONE bucket
            # per host, not one per alias spelling.
            current = self._canonical_url(current)
            resource_key = self._resource_key(current)
            if resource_key is None:
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: invalid resource URL: {current}")
            if resource_key in seen_resources:
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: redirect loop at {current}")
            seen_resources.add(resource_key)
            self._ensure_robots(current)
            if not self._robots_allow(current):
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {current}")

            def send() -> httpx.Response:
                response = self.client.get(current, follow_redirects=False)
                # Preserve BaseCrawler's retry/block handling for final
                # responses while allowing redirect responses to reach the
                # explicit hop loop below.
                if not response.is_redirect or not response.headers.get("location"):
                    response.raise_for_status()
                return response

            response = self._with_retry(current, send, attempts=attempts)
            location = response.headers.get("location")
            if response.is_redirect and location:
                if not self._is_safe_href(location):
                    self.blocked = True
                    raise CrawlerBlocked(
                        f"{self.CHAIN}: unsafe redirect location: {location}"
                    )
                target = urljoin(current, location)
                if not self._is_allowed_request_url(target):
                    self.blocked = True
                    raise CrawlerBlocked(
                        f"{self.CHAIN}: redirect outside the exact URL allowlist: "
                        f"{target}"
                    )
                if not self._is_same_resource_redirect(current, target):
                    self.blocked = True
                    raise CrawlerBlocked(
                        f"{self.CHAIN}: redirect changed the requested resource: "
                        f"{current} -> {target}"
                    )
                current = target
                continue

            if encodings:
                for encoding in encodings:
                    try:
                        text = response.content.decode(encoding)
                    except UnicodeDecodeError:
                        continue
                    if not prefix or text.startswith(prefix):
                        return text
                raise ValueError(f"Error decoding {current} - tried: {encodings}")
            return response.text

        self.blocked = True
        raise CrawlerBlocked(f"{self.CHAIN}: too many redirects fetching {url}")

    # Schemes whose default port the canonical authority drops (see
    # _canonical_authority); any other scheme keeps its explicit port.
    _ROBOTS_DEFAULT_PORTS = {"http": 80, "https": 443}

    @staticmethod
    def _canonical_authority(url: str) -> str:
        """
        Adapter-local canonical authority for the robots cache keys.

        Lowercase hostname with the effective port; an explicit default port
        (443 for https, 80 for http) is dropped, so "tifon.hr", "TIFON.HR"
        and "tifon.hr:443" share one entry, while a non-default port stays
        distinct. Userinfo is dropped (hostname/port never carry it).
        """
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            port = parts.port
        except ValueError:
            # A malformed port makes .port raise; fall back to the raw
            # (lowercased) authority so nothing is conflated with it.
            return urlsplit(url).netloc.lower()
        default = TifonCrawler._ROBOTS_DEFAULT_PORTS.get(parts.scheme.lower())
        if port is None or port == default:
            return host
        return f"{host}:{port}"

    @staticmethod
    def _robots_key(url: str) -> str:
        """Canonical authority for the robots cache (see
        _canonical_authority: lowercase hostname, default port omitted)."""
        return TifonCrawler._canonical_authority(url)

    @classmethod
    def _canonical_url(cls, url: str) -> str:
        """Fold host aliases (uppercase, explicit default port) into one
        URL, keeping scheme/path/query/fragment.

        base.py keys pacing (_throttle) and the 429 Retry-After cooldown
        on the raw urlsplit().netloc, so an allowed alias hop (TIFON.HR,
        tifon.hr:443) would otherwise mint a fresh bucket and skip
        REQUEST_DELAY and the cooldown. The adapter canonicalizes every
        request URL before it reaches _with_retry.
        """
        parts = urlsplit(url)
        key = cls._canonical_authority(url)
        if key == parts.netloc:
            return url
        return urlunsplit((parts.scheme, key, parts.path, parts.query, parts.fragment))

    def _ensure_robots(self, url: str) -> None:
        key = self._robots_key(url)
        if key in self._robots:
            return
        # Fetch robots from the canonical authority so an uppercase host
        # or explicit :443 alias cannot create a second cache entry.
        robots_url = f"{urlsplit(url).scheme}://{key}/robots.txt"

        def send() -> httpx.Response | None:
            # A robots redirect is not an implicit allow rule: handle it as
            # a non-404 failure and fail closed rather than following it
            # without another robots/path decision.
            resp = self.client.get(robots_url, follow_redirects=False)
            if resp.status_code == 404:
                logger.info(
                    f"{self.CHAIN}: robots.txt not published (404); allowing all"
                )
                return None
            if resp.status_code != 200:
                # Only HTTP 200 is a usable robots.txt. Every other status —
                # empty 2xx (201/204/205/206/226), 3xx redirects, 4xx, 5xx —
                # fails closed instead of being parsed as an (empty) allow-all
                # file; raise_for_status() alone would pass 2xx/3xx through.
                raise httpx.HTTPStatusError(
                    f"robots.txt returned HTTP {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            return resp

        parser: RobotFileParser | None
        try:
            resp = self._with_retry(robots_url, send)
        except httpx.HTTPStatusError as err:
            # Only an explicit 404 (handled in send() above) allows crawling;
            # every other status — non-200 2xx/3xx, 401, 403, 429, 5xx — fails
            # closed (disallow all).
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
        self._robots[key] = parser

    def _robots_allow(self, url: str) -> bool:
        parser = self._robots.get(self._robots_key(url))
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
        wanted date, tie-breaking same-day files by the filename time; an
        exact date+time tie resolves by the lexicographically greatest
        (file_name, url), independent of HTML index order."""
        soup = BeautifulSoup(html, "html.parser")
        best: dict[str, tuple[datetime.datetime, str, str]] = {}
        for link in soup.select("a[href]"):
            href = str(link["href"])
            if not href:
                continue
            # Reject dot segments and percent escapes BEFORE urljoin. In
            # particular, urljoin would otherwise fold /./ or /../ into a
            # valid-looking path and hide the original non-exact href.
            if not self._is_safe_href(href):
                logger.debug(f"Skipping unsafe index link: {href}")
                continue
            url = urljoin(self.INDEX_URL, href)
            # Host validated FIRST (scheme, exact allowlisted host, no
            # credentials, default port), then the exact published path
            # shape and file name — a foreign-host link with a matching
            # path never reaches selection.
            if not self._is_chain_url(url):
                continue
            validated_path = self._validated_path(url)
            if validated_path is None:
                logger.debug(f"Skipping non-exact index URL: {href}")
                continue
            m = self.PATH_PATTERN.fullmatch(validated_path)
            if m is None:
                logger.debug(f"Skipping index link outside the price-list path: {href}")
                continue
            file_name = validated_path.rsplit("/", 1)[-1]
            published = self._published_timestamp(
                m.group("folder"), m.group("date"), m.group("time")
            )
            if published is None:
                logger.warning(
                    f"{self.CHAIN}: skipping {file_name!r}: invalid or "
                    "mismatched folder/publication date"
                )
                continue
            if published.date() > date:
                continue
            # Deterministic TOTAL tie-break: when date AND time are equal the
            # lexicographically greatest (file_name, url) stands, never the
            # arbitrary HTML index order — the same input set always selects
            # the same URL regardless of link order.
            key = f"{m.group('code')}-{m.group('sub')}"
            candidate = (published, file_name, url)
            current = best.get(key)
            if current is None or candidate > current:
                best[key] = candidate
        if not best:
            raise ValueError(
                f"{self.CHAIN}: no price-list files on or before {date} in {self.INDEX_URL}"
            )
        return [(url, file_name) for _, file_name, url in best.values()]

    def parse_store_from_file_name(self, file_name: str) -> Store | None:
        m = FILENAME_PATTERN.match(file_name)
        if m is None:
            return None
        # The slug tokens are hyphen-separated; the city is the last
        # token title-cased (ravlic precedent; no gazetteer).
        slug_tokens = m.group("slug").split("-")
        city = slug_tokens[-1].title()
        address = " ".join(slug_tokens[:-1])
        return Store(
            chain=self.CHAIN,
            store_id=f"{m.group('code')}-{m.group('sub')}",
            name=f"{self.STORE_NAME_PREFIX} {city}",
            store_type="store",
            city=city,
            street_address=address,
            zipcode="",
            lat=None,
            lon=None,
        )

    def _is_chain_url(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            if parts.scheme != "https" or host not in self.ALLOWED_HOSTS:
                return False
            if parts.username is not None or parts.password is not None:
                return False
            port = parts.port
        except (ValueError, UnicodeError):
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
        # The published files carry a UTF-8 BOM; strip it so the first
        # column name stays intact.
        content = content.lstrip("\ufeff")
        return super().parse_csv(content, delimiter=delimiter)

    def fix_product_data(self, data: dict) -> dict:
        """Mirror the sale price for DA rows; reconcile the quantity."""
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # #690 review round 2: never store a feed quantity that contradicts
        # the pack size written in the product name.
        data["quantity"] = self._resolve_quantity_contradiction(
            data.get("product") or "",
            data.get("quantity") or "",
            data.get("unit") or "",
        )

        # One price column plus a DA/NE flag and the name of the sale
        # (docs/crawler.md "Prices"): on explicit DA rows the published
        # price is the sale price and the regular pre-promo price is not
        # published, so mirror it into special_price. An explicit NE row
        # is NOT a sale even when the sale-name column carries a value;
        # the sale name itself is preserved by the base normalization.
        if on_special is True and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    #: A dimension triple ("32x16x40" cm on a bag) is never a multipack
    #: count; only a single "<n>x<m>" token feeds the piece rule.
    _DIMENSION_TRIPLE_RE = re.compile(r"\d+\s*[x×]\s*\d+\s*[x×]\s*\d+")

    def _resolve_quantity_contradiction(
        self, name: str, quantity: str, unit: str
    ) -> str:
        """Reconcile "Neto količina" with the pack size in the name (#690).

        Name-first (#482 canonicalise_pack): when the name carries a
        trusted measured size and the feed disagrees in the same
        dimension, rewrite the quantity to the name's size expressed in
        the feed's unit; when the name implies a different piece count,
        omit the contradictory quantity (empty string). Consistent rows
        pass through unchanged.
        """
        if not quantity:
            return quantity
        canonical = canonicalise_pack(name, quantity, unit, chain_code=self.CHAIN)
        declared = _normalise_unit(unit)
        if (
            canonical.disagreement
            and canonical.trusted
            and canonical.source == "name"
            and canonical.size is not None
        ):
            if declared is not None and declared[0] is canonical.family:
                size = canonical.size / declared[1]
                return f"{size:.4f}".replace(".", ",")
            return ""
        if (
            declared is not None
            and declared[0] is QuantityFamily.PIECE
            and not self._DIMENSION_TRIPLE_RE.search(name)
        ):
            pieces = _named_piece_multipack(name)
            if pieces:
                count, inner = pieces
                try:
                    feed = Decimal(quantity.replace(",", "."))
                except InvalidOperation:
                    feed = None
                if feed is not None and feed != count * inner:
                    return ""
        return quantity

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
                # docs/crawler.md "Store failures": one bad store must not
                # fail the chain — log it and continue with the next entry.
                logger.error(
                    f"{self.CHAIN}: {store.name} file unusable, skipping store: {e}",
                    exc_info=True,
                )
                continue

            # Per-price provenance (#581): the file name carries the
            # publication date; recorded as-is, never guessed.
            m = FILENAME_PATTERN.match(file_name)
            published = (
                datetime.datetime.strptime(m.group("date"), "%d-%m-%Y").date()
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
    crawler = TifonCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    if not stores:
        print("No stores returned.")
    elif not stores[0].items:
        print(stores[0])
        print("No products in the first store.")
    else:
        print(stores[0])
        print(stores[0].items[0])
