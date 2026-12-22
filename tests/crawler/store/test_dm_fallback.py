"""The dm fallback (issue #722).

When no list is dated exactly the target day, the newest published list
dated on or before the target day and within 3 days of it is imported
under THAT LIST'S OWN DATE, never under the target day. The fixture is a
trimmed copy of the real dm index of 2026-12-20: the newest list is the
Friday one of 2026-12-18.
"""

import datetime
import json
import logging
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

import pytest

import crawler.crawl as crawler_crawl
from crawler.crawl import crawl
from crawler.store.dm import DmCrawler
from crawler.store.models import Product, Store
from crawler.store.output import create_archive

FIXTURE = Path(__file__).parent / "fixtures" / "dm_index_2026-12.json"


@pytest.fixture
def index_json() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def list_url(index_json: str, yyyymmdd: str) -> str:
    data = json.loads(index_json)
    for item in data["mainData"]:
        if yyyymmdd in item["data"]["headline"]:
            link = item["data"]["linkTarget"]
            if link.startswith(("http://", "https://")):
                return link
            return f"{DmCrawler.CONTENT_BASE_URL}{link}"
    raise AssertionError(f"no fixture entry for {yyyymmdd}")


def test_weekend_case_falls_back_to_the_friday_list(index_json: str):
    """Sunday 2026-12-20 has no list; the newest is Friday 2026-12-18, 2 days old."""
    url, list_date = DmCrawler().find_price_list(
        index_json, datetime.date(2026, 12, 20)
    )
    assert list_date == datetime.date(2026, 12, 18)
    assert url == list_url(index_json, "20261218")


def test_late_publish_case_uses_the_previous_lists_date(index_json: str):
    """The list of 2026-12-12 is published late; at run time the newest is the one of 2026-12-11."""
    url, list_date = DmCrawler().find_price_list(
        index_json, datetime.date(2026, 12, 12)
    )
    assert list_date == datetime.date(2026, 12, 11)
    assert url == list_url(index_json, "20261211")


def test_exact_date_still_wins(index_json: str):
    url, list_date = DmCrawler().find_price_list(
        index_json, datetime.date(2026, 12, 18)
    )
    assert list_date == datetime.date(2026, 12, 18)
    assert url == list_url(index_json, "20261218")


def test_list_older_than_three_days_is_not_imported(index_json: str):
    """Target 2026-12-09: the newest list on or before it is the one of 2026-12-04, 5 days old."""
    with pytest.raises(ValueError, match="within 3 days"):
        DmCrawler().find_price_list(index_json, datetime.date(2026, 12, 9))


# --- the direct crawl() path stores dm under the list's own date (review
# of #724): `crawler.cli.crawl` -> `crawler.crawl.crawl()` must not discard
# the resolved list date the way the daily runner does.

TARGET_DAY = datetime.date(2026, 12, 20)  # Sunday, no dm list for this date
LIST_DAY = datetime.date(2026, 12, 18)  # Friday list, 2 days old


def _product() -> Product:
    return Product(
        product="Test",
        product_id="1",
        brand="Test brand",
        quantity="1",
        unit="kom",
        price=Decimal("1.99"),
        unit_price=Decimal("1.99"),
        barcode="1234567890123",
        category="Test",
    )


class FakeDmCrawler:
    CHAIN = "dm"
    FALLBACK_WINDOW_DAYS = 3
    resolved: datetime.date | None = LIST_DAY
    error: Exception | None = None

    def __init__(self):
        self.blocked = False

    def resolve_list_date(self, target: datetime.date):
        if self.error is not None:
            raise self.error
        return self.resolved

    def iter_stores(self, target: datetime.date):
        yield Store(
            chain=self.CHAIN,
            store_id="all",
            name="DM",
            store_type="store",
            street_address="",
            city="",
            zipcode="",
            items=[_product()],
        )


@pytest.fixture
def fake_dm(monkeypatch: pytest.MonkeyPatch) -> type:
    monkeypatch.setitem(crawler_crawl.CRAWLERS, "dm", FakeDmCrawler)
    FakeDmCrawler.resolved = LIST_DAY
    FakeDmCrawler.error = None
    return FakeDmCrawler


def _fake_plain(monkeypatch: pytest.MonkeyPatch, chain: str) -> None:
    class FakePlain(FakeDmCrawler):
        CHAIN = chain
        FALLBACK_WINDOW_DAYS = 0

    monkeypatch.setitem(crawler_crawl.CRAWLERS, chain, FakePlain)


def test_direct_crawl_stores_dm_under_the_list_date(tmp_path, fake_dm):
    """Sunday target with only the Friday list: dm lands under Friday."""
    crawl(tmp_path, TARGET_DAY, chains=["dm"], createzip=True)

    assert (tmp_path / "2026-12-18" / "dm" / "prices.csv").is_file()
    with ZipFile(tmp_path / "2026-12-18.zip") as zf:
        assert "dm/prices.csv" in zf.namelist()
    assert not (tmp_path / "2026-12-20" / "dm").exists()


def test_direct_crawl_mixed_dates_get_one_zip_per_date(tmp_path, fake_dm, monkeypatch):
    """dm under Friday, a plain chain under the target: both ZIPs exist."""
    _fake_plain(monkeypatch, "lidl")

    crawl(tmp_path, TARGET_DAY, chains=["dm", "lidl"], createzip=True)

    assert (tmp_path / "2026-12-18" / "dm" / "prices.csv").is_file()
    assert (tmp_path / "2026-12-20" / "lidl" / "prices.csv").is_file()
    with ZipFile(tmp_path / "2026-12-18.zip") as zf:
        assert "dm/prices.csv" in zf.namelist()
        assert not any(n.startswith("lidl/") for n in zf.namelist())
    with ZipFile(tmp_path / "2026-12-20.zip") as zf:
        assert "lidl/prices.csv" in zf.namelist()
        assert not any(n.startswith("dm/") for n in zf.namelist())


def test_direct_crawl_non_fallback_chain_keeps_the_target_date(tmp_path, monkeypatch):
    """A chain without a fallback window crawls and stores the target day."""
    _fake_plain(monkeypatch, "lidl")

    crawl(tmp_path, TARGET_DAY, chains=["lidl"], createzip=True)

    assert (tmp_path / "2026-12-20" / "lidl" / "prices.csv").is_file()
    assert (tmp_path / "2026-12-20.zip").is_file()


def _seed_chain(directory: Path, chain: str) -> dict[str, bytes]:
    """Write a chain directory with fixed bytes; return {zip name: bytes}."""
    chain_dir = directory / chain
    chain_dir.mkdir(parents=True)
    files = {
        f"{chain}/stores.csv": b"store_id,type,address,city,zipcode\r\n1,store,X,str,10000\r\n",
        f"{chain}/products.csv": b"product_id,barcode,name,brand,category,unit,quantity\r\n1,1234567890123,Old,Old brand,Old,kom,1\r\n",
        f"{chain}/prices.csv": b"store_id,product_id,price,unit_price,best_price_30\r\n1,1,2.99,2.99,2.99\r\n",
    }
    for name, data in files.items():
        (directory / name).write_bytes(data)
    return files


def test_fallback_crawl_keeps_other_chains_of_existing_zip(tmp_path, fake_dm):
    """
    The Friday ZIP holds dm and lidl and there is no 2026-12-18/ directory;
    a direct Sunday crawl with only dm resolves to Friday and must keep
    every lidl entry byte for byte while replacing only the dm entries
    (review of #724, round 4: the date ZIP was reopened with "w" and
    dropped the chains the run did not crawl).
    """
    source = tmp_path / "source"
    lidl_files = _seed_chain(source, "lidl")
    _seed_chain(source, "dm")  # old dm content, replaced by this run
    create_archive(source, tmp_path / "2026-12-18.zip")

    crawl(tmp_path, TARGET_DAY, chains=["dm"], createzip=True)

    assert not (tmp_path / "2026-12-20" / "dm").exists()
    with ZipFile(tmp_path / "2026-12-18.zip") as zf:
        for name, data in lidl_files.items():
            assert zf.read(name) == data
        assert zf.namelist().count("dm/prices.csv") == 1
        assert (
            zf.read("dm/prices.csv")
            == (tmp_path / "2026-12-18" / "dm" / "prices.csv").read_bytes()
        )
    # the archive is written via a temp file in the same directory and
    # moved into place: no half-written or leftover temp file remains
    assert list(tmp_path.glob("*.tmp*")) == []


def test_own_date_all_chains_still_one_zip(tmp_path, fake_dm, monkeypatch):
    """A run on the list's own date with all chains behaves as before."""
    _fake_plain(monkeypatch, "lidl")

    crawl(tmp_path, LIST_DAY, chains=["dm", "lidl"], createzip=True)

    with ZipFile(tmp_path / "2026-12-18.zip") as zf:
        names = zf.namelist()
        assert names.count("dm/prices.csv") == 1
        assert names.count("lidl/prices.csv") == 1
    assert not (tmp_path / "2026-12-20.zip").exists()


def test_zero_store_chain_leaves_existing_zip_untouched(tmp_path, monkeypatch):
    """
    A zero-store attempt replaces nothing (issue #756): the Friday ZIP
    already holds dm and lidl; a dm attempt that imports no store leaves
    that ZIP byte for byte untouched, keeping the old dm entries.
    """
    source = tmp_path / "source"
    lidl_files = _seed_chain(source, "lidl")
    _seed_chain(source, "dm")
    create_archive(source, tmp_path / "2026-12-18.zip")

    before = (tmp_path / "2026-12-18.zip").read_bytes()

    class ZeroStoreDm(FakeDmCrawler):
        # pin the inherited state: a preceding test may have set
        # FakeDmCrawler.error/resolved, which would skip the crawl and
        # pass this test vacuously under another test order
        resolved = LIST_DAY
        error = None

        def iter_stores(self, target: datetime.date):
            yield from ()

    monkeypatch.setitem(crawler_crawl.CRAWLERS, "dm", ZeroStoreDm)

    crawl(tmp_path, TARGET_DAY, chains=["dm"], createzip=True)

    assert (tmp_path / "2026-12-18.zip").read_bytes() == before
    with ZipFile(tmp_path / "2026-12-18.zip") as zf:
        assert zf.namelist().count("dm/prices.csv") == 1
        assert zf.read("lidl/prices.csv") == lidl_files["lidl/prices.csv"]


def test_mixed_run_zero_store_dm_adds_no_duplicate_zip_entries(
    tmp_path, fake_dm, monkeypatch
):
    """
    Issue #756 review round 1: on a persistent output directory a zero-store
    dm attempt leaves the chain's old CSVs on disk; when another chain
    succeeds on the same date the existing ZIP is rewritten with only that
    chain in `replaced`, so the old dm directory must not be added a second
    time on top of the kept dm entries — one dm/prices.csv entry (the kept
    one), the fresh lidl entries and exactly one archive-info.txt
    (ops/backfill_provenance.py iterates every prices.csv entry of the ZIP).
    """
    day_dir = tmp_path / "2026-12-18"
    day_dir.mkdir()
    dm_seed = _seed_chain(day_dir, "dm")  # old dm CSVs in the persistent dir
    source = tmp_path / "source"
    _seed_chain(source, "dm")
    _seed_chain(source, "lidl")
    create_archive(source, tmp_path / "2026-12-18.zip")

    class ZeroStoreDm(FakeDmCrawler):
        def iter_stores(self, target: datetime.date):
            yield from ()

    _fake_plain(monkeypatch, "lidl")
    monkeypatch.setitem(crawler_crawl.CRAWLERS, "dm", ZeroStoreDm)

    crawl(tmp_path, LIST_DAY, chains=["dm", "lidl"], createzip=True)

    with ZipFile(tmp_path / "2026-12-18.zip") as zf:
        names = zf.namelist()
        assert names.count("dm/prices.csv") == 1
        # the kept entry is the old seeded dm content, byte for byte
        assert zf.read("dm/prices.csv") == dm_seed["dm/prices.csv"]
        # the chain that succeeded carries its fresh CSVs
        assert names.count("lidl/prices.csv") == 1
        assert (
            zf.read("lidl/prices.csv") == (day_dir / "lidl" / "prices.csv").read_bytes()
        )
        assert names.count("archive-info.txt") == 1
    # the zero-store attempt leaves the old dm CSVs on disk untouched
    assert (day_dir / "dm" / "prices.csv").read_bytes() == dm_seed["dm/prices.csv"]


def test_repeated_single_chain_crawl_keeps_one_archive_info(
    tmp_path, fake_dm, monkeypatch
):
    """
    Issue #756 review round 2, finding 1: crawling the same date twice on
    a persistent root (dm+lidl first, then dm only) rewrites the existing
    ZIP; the kept old root archive-info.txt and the fresh append would
    otherwise both land in the ZIP (two archive-info.txt entries).
    """
    _fake_plain(monkeypatch, "lidl")

    crawl(tmp_path, LIST_DAY, chains=["dm", "lidl"], createzip=True)
    crawl(tmp_path, LIST_DAY, chains=["dm"], createzip=True)

    with ZipFile(tmp_path / "2026-12-18.zip") as zf:
        names = zf.namelist()
        assert names.count("archive-info.txt") == 1
        assert names.count("dm/prices.csv") == 1
        # the chain the second run did not crawl keeps its first-run entry
        assert names.count("lidl/prices.csv") == 1


def test_repeated_full_archive_call_archives_fresh_chain_csvs(tmp_path):
    """
    Issue #756 review round 2, finding 2: callers that pass no `replaced`
    (the evidence scratch-import scripts, the daily publisher) rebuild the
    whole archive from the current directory. On a second run for the same
    date the existing ZIP must carry the fresh ChainWriter output, not the
    kept old entries.
    """
    day = tmp_path / "2026-12-18"
    _seed_chain(day, "links")
    zip_path = tmp_path / "2026-12-18.zip"
    create_archive(day, zip_path)

    # second run: ChainWriter rewrote the chain's CSVs and added a file
    fresh_prices = (
        b"store_id,product_id,price,unit_price,best_price_30\r\n2,2,1.99,1.99,1.99\r\n"
    )
    (day / "links" / "prices.csv").write_bytes(fresh_prices)
    (day / "links" / "extra.csv").write_bytes(b"x\r\n")
    create_archive(day, zip_path)

    with ZipFile(zip_path) as zf:
        assert zf.read("links/prices.csv") == fresh_prices
        assert zf.namelist().count("links/prices.csv") == 1
        assert "links/extra.csv" in zf.namelist()


def test_direct_crawl_resolution_failure_skips_dm(
    tmp_path, fake_dm, caplog: pytest.LogCaptureFixture
):
    """A failed list resolution skips dm, never stores it under Sunday."""
    caplog.set_level(logging.INFO, logger="crawler.crawl")
    fake_dm.error = RuntimeError("list feed down")

    crawl(tmp_path, TARGET_DAY, chains=["dm"], createzip=True)

    assert "list resolution failed" in caplog.text
    assert not (tmp_path / "2026-12-20" / "dm").exists()
    assert not (tmp_path / "2026-12-18" / "dm").exists()


def test_direct_crawl_no_recent_list_skips_dm(tmp_path, fake_dm, monkeypatch):
    """
    resolve_list_date returning None (no list within the window) skips dm
    before any second fetch: no crawl_chain call, no Sunday directory, no
    Sunday ZIP (review of #724: `or date` used to fall back to the run
    date and store the Friday list under Sunday).
    """
    fake_dm.resolved = None
    calls: list[tuple[str, datetime.date]] = []
    monkeypatch.setattr(
        crawler_crawl,
        "crawl_chain",
        lambda chain, day, path: calls.append((chain, day))
        or crawler_crawl.CrawlResult(),
    )

    crawl(tmp_path, TARGET_DAY, chains=["dm"], createzip=True)

    assert calls == []
    assert not (tmp_path / "2026-12-20").exists()
    assert not (tmp_path / "2026-12-20.zip").exists()
    assert not (tmp_path / "2026-12-18.zip").exists()


def test_get_all_products_refuses_a_list_dated_other_than_target(
    index_json: str, monkeypatch: pytest.MonkeyPatch
):
    """
    The two index GETs of get_all_products can disagree when the index
    changes between them: the Sunday caller asks for 2026-12-20, the
    second GET offers the Friday 2026-12-18 list. The adapter must refuse
    to hand it over instead of letting the caller store it under Sunday.
    """
    crawler = DmCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kwargs: index_json)
    binary_calls: list[str] = []
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, **kwargs: binary_calls.append(url)
    )

    with pytest.raises(ValueError, match="refusing to store it under another date"):
        crawler.get_all_products(datetime.date(2026, 12, 20))

    assert binary_calls == []


def test_window_edge_is_three_days(index_json: str, monkeypatch: pytest.MonkeyPatch):
    """
    Exactly three days is inside the window, four days is outside.
    """
    crawler = DmCrawler()
    # Target 2026-12-07: the newest list on or before it is 2026-12-04,
    # exactly 3 days earlier -> selected.
    url, list_date = crawler.find_price_list(index_json, datetime.date(2026, 12, 7))
    assert list_date == datetime.date(2026, 12, 4)
    assert url == list_url(index_json, "20261204")

    # An index whose newest list is 4 days before the target resolves to
    # None: keep only the 2026-12-04 entry, ask for 2026-12-08.
    data = json.loads(index_json)
    trimmed = json.dumps(
        {
            "mainData": [
                item
                for item in data["mainData"]
                if "20261204" in item["data"]["headline"]
            ]
        }
    )
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kwargs: trimmed)
    assert crawler.resolve_list_date(datetime.date(2026, 12, 8)) is None
