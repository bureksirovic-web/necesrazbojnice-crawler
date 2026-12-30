"""
Tests for BaseCrawler.fetch_ahead and its use in five readers.

No network: every reader / fetch is served by httpx.MockTransport (or a
plain local ``fetch`` callable). Concurrency is counted in the handler.
"""

import datetime
import json
import re
import threading
import time
from json import loads as _loads  # noqa: F401  (kept for symmetry with readers)

import httpx
import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.kaufland import KauflandCrawler
from crawler.store.lidl import LidlCrawler
from crawler.store.ntl import NtlCrawler
from crawler.store.ribola import RibolaCrawler
from crawler.store.tommy import TommyCrawler


class _Crawler(BaseCrawler):
    CHAIN = "test"
    BASE_URL = "https://example.test"
    PRICE_MAP = {}
    FIELD_MAP = {}
    REQUIRED_COLUMNS = []
    RETRY_BACKOFF_BASE = 0.01
    RETRY_BACKOFF_MAX = 0.01


DATE = datetime.date(2026, 9, 24)


def _make(crawler, handler, **attrs):
    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    for name, value in attrs.items():
        setattr(crawler, name, value)
    return crawler


class _Tracker:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.started = 0
        self.intervals: dict[str, tuple[float, float]] = {}

    def enter(self, url: str) -> float:
        start = time.monotonic()
        with self.lock:
            self.active += 1
            self.started += 1
            self.max_active = max(self.max_active, self.active)
        return start

    def exit(self, url: str, start: float) -> None:
        with self.lock:
            self.active -= 1
            self.intervals[url] = (start, time.monotonic())


def _snapshot(stores):
    return [
        (
            store.store_id,
            store.name,
            store.city,
            store.street_address,
            store.zipcode,
            store.store_type,
            [item.model_dump() for item in store.items],
        )
        for store in stores
    ]


# ---------------------------------------------------------------------------
# fetch_ahead: ordering, bound, sequential modes, degradation, blocked
# ---------------------------------------------------------------------------


def test_fetch_ahead_keeps_order_with_different_answer_times():
    delays = {
        "/0.csv": 0.12,
        "/1.csv": 0.01,
        "/2.csv": 0.06,
        "/3.csv": 0.02,
    }

    def handler(request):
        time.sleep(delays[request.url.path])
        return httpx.Response(200, text=f"body{request.url.path}")

    crawler = _make(
        _Crawler(), handler, FETCH_AHEAD=4, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )
    urls = [f"https://example.test/{i}.csv" for i in range(4)]

    got = list(crawler.fetch_ahead(urls))

    assert got == [(url, f"body/{i}.csv", None) for i, url in enumerate(urls)]


def test_fetch_ahead_never_more_than_four_at_once():
    tracker = _Tracker()

    def handler(request):
        start = tracker.enter(str(request.url))
        try:
            time.sleep(0.05)
            return httpx.Response(200, text="ok")
        finally:
            tracker.exit(str(request.url), start)

    crawler = _make(
        _Crawler(), handler, FETCH_AHEAD=4, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )
    urls = [f"https://example.test/{i}.csv" for i in range(8)]

    gen = crawler.fetch_ahead(urls)
    first = next(gen)
    assert first[0] == urls[0]
    # The next download starts only when the caller takes one: after the
    # first yield, only the initial window has been started.
    assert tracker.started == 4
    assert list(gen)  # remaining 7

    assert tracker.max_active <= 4
    assert tracker.max_active > 1


def test_fetch_ahead_request_delay_gives_one_at_a_time():
    tracker = _Tracker()

    def fetch(url: str) -> str:
        start = tracker.enter(url)
        try:
            time.sleep(0.02)
            return url.upper()
        finally:
            tracker.exit(url, start)

    crawler = _Crawler()
    crawler.REQUEST_DELAY = 1.0
    crawler.FETCH_AHEAD = 4

    got = list(crawler.fetch_ahead([f"u{i}" for i in range(4)], fetch=fetch))

    assert [g[1] for g in got] == ["U0", "U1", "U2", "U3"]
    assert tracker.max_active == 1


def test_fetch_ahead_ahead_one_gives_one_at_a_time():
    tracker = _Tracker()

    def fetch(url: str) -> str:
        start = tracker.enter(url)
        try:
            time.sleep(0.02)
            return url
        finally:
            tracker.exit(url, start)

    crawler = _Crawler()
    crawler.FETCH_AHEAD = 1

    assert len(list(crawler.fetch_ahead([f"u{i}" for i in range(4)], fetch=fetch))) == 4
    assert tracker.max_active == 1


def test_fetch_ahead_after_a_429_one_at_a_time_for_rest_of_run():
    attempts: dict[str, int] = {}

    def handler(request):
        attempts[request.url.path] = attempts.get(request.url.path, 0) + 1
        if request.url.path == "/a.csv" and attempts[request.url.path] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        time.sleep(0.03)
        return httpx.Response(200, text="ok")

    crawler = _make(_Crawler(), handler, FETCH_AHEAD=4, MAX_RETRIES=2)

    # The 429 (answered, then retried) degrades the reader for the rest of
    # the run, even though this fetch itself succeeds.
    assert crawler.fetch_text("https://example.test/a.csv") == "ok"

    tracker = _Tracker()

    def counting_handler(request):
        start = tracker.enter(str(request.url))
        try:
            return handler(request)
        finally:
            tracker.exit(str(request.url), start)

    crawler.client = httpx.Client(transport=httpx.MockTransport(counting_handler))
    urls = [f"https://example.test/{i}.csv" for i in range(6)]
    assert len(list(crawler.fetch_ahead(urls))) == 6
    assert tracker.max_active == 1


def test_fetch_ahead_429_in_the_middle_makes_remaining_sequential():
    attempts: dict[str, int] = {}
    recorded: dict[str, tuple[float, float]] = {}

    def handler(request):
        path = request.url.path
        attempts[path] = attempts.get(path, 0) + 1
        start = time.monotonic()
        if path == "/0.csv" and attempts[path] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        time.sleep(0.05)
        recorded[str(request.url)] = (start, time.monotonic())
        return httpx.Response(200, text="ok")

    crawler = _make(
        _Crawler(), handler, FETCH_AHEAD=4, MAX_RETRIES=2, REQUEST_DELAY=0.0
    )
    urls = [f"https://example.test/{i}.csv" for i in range(8)]

    assert len(list(crawler.fetch_ahead(urls))) == 8

    # The first window was already parallel. Every URL after it must have
    # run alone: the second must not start before the first finished.
    late = [recorded[f"https://example.test/{i}.csv"] for i in range(4, 8)]
    for (_prev_start, prev_end), (next_start, _next_end) in zip(late, late[1:]):
        assert next_start >= prev_end - 1e-9


def test_fetch_ahead_blocked_in_the_middle():
    def handler(request):
        if request.url.path == "/1.csv":
            return httpx.Response(403)
        time.sleep(0.05)
        return httpx.Response(200, text="ok")

    crawler = _make(
        _Crawler(), handler, FETCH_AHEAD=4, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )
    urls = [f"https://example.test/{i}.csv" for i in range(6)]
    seen: list[str] = []

    def recording(request):
        seen.append(request.url.path)
        return handler(request)

    crawler.client = httpx.Client(transport=httpx.MockTransport(recording))

    got = list(crawler.fetch_ahead(urls))
    assert [g[0] for g in got] == urls
    assert got[0] == (urls[0], "ok", None)
    assert isinstance(got[1][2], CrawlerBlocked)
    assert crawler.blocked is True
    # Nothing beyond the first window was requested, and the reader is told.
    assert "/4.csv" not in seen and "/5.csv" not in seen
    assert all(isinstance(g[2], CrawlerBlocked) for g in got[4:])


def test_fetch_ahead_non_blocked_error_is_yielded_and_skipped():
    def handler(request):
        if request.url.path == "/1.csv":
            return httpx.Response(404)
        return httpx.Response(200, text="ok")

    crawler = _make(
        _Crawler(), handler, FETCH_AHEAD=4, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )
    urls = [f"https://example.test/{i}.csv" for i in range(3)]

    got = list(crawler.fetch_ahead(urls))
    assert got[0] == (urls[0], "ok", None)
    assert got[1][0] == urls[1] and got[1][1] is None
    assert isinstance(got[1][2], httpx.HTTPStatusError)
    assert got[2] == (urls[2], "ok", None)


def test_fetch_ahead_early_break_starts_nothing_more_and_waits():
    tracker = _Tracker()

    def handler(request):
        start = tracker.enter(str(request.url))
        try:
            time.sleep(0.05)
            return httpx.Response(200, text="ok")
        finally:
            tracker.exit(str(request.url), start)

    crawler = _make(
        _Crawler(), handler, FETCH_AHEAD=4, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )
    urls = [f"https://example.test/{i}.csv" for i in range(8)]

    gen = crawler.fetch_ahead(urls)
    assert next(gen)[0] == urls[0]
    gen.close()

    assert tracker.started == 4
    assert tracker.active == 0


# ---------------------------------------------------------------------------
# Reader fixtures
# ---------------------------------------------------------------------------

# --- Tommy ---


def _tommy_crawler(fetch_ahead, fail_index=None):
    filenames = [
        "SUPERMARKET, ANTE STARČEVIĆA 6, 20260 KORČULA, 10180, 2, 20250516 0530",
        "SUPERMARKET, GLAVNA ULICA 1, 10000 ZAGREB, 10181, 2, 20250516 0530",
        "SUPERMARKET, TRG SLJEDEĆI 3, 21000 SPLIT, 10182, 2, 20250516 0530",
    ]
    header = (
        "MPC,CIJENA_PO_JM,MPC_POSEBNA_PRODAJA,MPC_NAJNIZA_30,MPC_020525,"
        "PRVA_CIJENA_NOVOG_ARTIKLA,NAZIV_ARTIKLA,SIFRA_ARTIKLA,BARKOD_ARTIKLA,"
        "BRAND,JEDINICA_MJERE,NETO_KOLICINA,DATUM_ULASKA_NOVOG_ARTIKLA"
    )

    def csv_for(i):
        return (
            f"{header}\n"
            f"1.99,1.99,,1.89,1.79,1.70,Prod{i},123{i},385012345678{i},"
            f"Dukat,l,1,\n"
        )

    def handler(request):
        if "store-prices-tables" in str(request.url):
            member = [
                {
                    "@id": f"/api/v2/files/10{i}",
                    "fileName": filenames[i],
                }
                for i in range(3)
            ]
            return httpx.Response(200, text=json.dumps({"hydra:member": member}))
        for i in range(3):
            if request.url.path == f"/api/v2/files/10{i}":
                if i == fail_index:
                    return httpx.Response(404)
                return httpx.Response(200, text=csv_for(i))
        raise AssertionError(f"unexpected {request.url}")

    crawler = TommyCrawler()
    return _make(
        crawler, handler, FETCH_AHEAD=fetch_ahead, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )


# --- Kaufland ---


def _kaufland_crawler(fetch_ahead, fail_index=None):
    titles = [
        "Supermarket_Put_Gaceleza_1D_Vodice_6730_24_09_2026_7_30.csv",
        "Supermarket_Glavna_5_Zagreb_6731_24_09_2026_7_30.csv",
        "Hipermarket_Trg_2_Split_6732_24_09_2026_7_30.csv",
    ]
    header = (
        "maloprod.cijena(EUR)\tcijena jed.mj.(EUR)\tMPC poseb.oblik prod\t"
        "Najniža MPC u 30dana\tSidrena cijena\tnaziv proizvoda\t"
        "šifra proizvoda\tmarka proizvoda\tneto količina(KG)\t"
        "jedinica mjere\tbarkod\tkategorija proizvoda"
    )

    def csv_for(i):
        return (
            f"{header}\n"
            f"1.99\t1.99\t\t1.89\tMPC 2.5.2025=1,79€\tProd{i}\t123{i}\t"
            f"Dukat\t1\tl\t385012345678{i}\tMlijeko\n"
        )

    def handler(request):
        if request.url.path == "/akcije-novosti/popis-mpc.html":
            props = json.dumps({"settings": {"dataUrlAssets": "/assets.json"}})
            return httpx.Response(
                200,
                text=f"<html><div data-component=\"AssetList\" data-props='{props}'></div></html>",
            )
        if request.url.path == "/assets.json":
            return httpx.Response(
                200,
                text=json.dumps(
                    [{"label": titles[i], "path": f"/csv{i}.csv"} for i in range(3)]
                ),
            )
        for i in range(3):
            if request.url.path == f"/csv{i}.csv":
                if i == fail_index:
                    return httpx.Response(404)
                return httpx.Response(200, text=csv_for(i))
        raise AssertionError(f"unexpected {request.url}")

    crawler = KauflandCrawler()
    return _make(
        crawler, handler, FETCH_AHEAD=fetch_ahead, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )


# --- Ribola ---


def _ribola_xml(i, store_id):
    return (
        "<root><ProdajniObjekt><Oblik>supermarket</Oblik>"
        f"<Oznaka>{store_id}</Oznaka><Adresa>Ulica {i} Split</Adresa>"
        "</ProdajniObjekt><Proizvod>"
        f"<MaloprodajnaCijena>1.99</MaloprodajnaCijena>"
        f"<CijenaZaJedinicuMjere>1.99</CijenaZaJedinicuMjere>"
        f"<MaloprodajnaCijenaAkcija></MaloprodajnaCijenaAkcija>"
        f"<NajnizaCijena>1.89</NajnizaCijena>"
        f"<SidrenaCijena>1.79</SidrenaCijena>"
        f"<NazivProizvoda>Prod{i}</NazivProizvoda>"
        f"<SifraProizvoda>123{i}</SifraProizvoda>"
        f"<MarkaProizvoda>Dukat</MarkaProizvoda>"
        f"<NetoKolicina>1</NetoKolicina><JedinicaMjere>l</JedinicaMjere>"
        f"<Barkod>385012345678{i}</Barkod>"
        f"<KategorijeProizvoda>Mlijeko</KategorijeProizvoda>"
        f"<NazivPosebnogOblikaProdaje></NazivPosebnogOblikaProdaje>"
        "</Proizvod></root>"
    )


def _ribola_crawler(fetch_ahead, fail_index=None):
    def handler(request):
        if request.url.path == "/ribola-cjenici/":
            links = "".join(f'<a href="/store{i}.xml">x</a>' for i in range(3))
            return httpx.Response(200, text=f"<html>{links}</html>")
        for i in range(3):
            if request.url.path == f"/store{i}.xml":
                if i == fail_index:
                    return httpx.Response(404)
                return httpx.Response(200, text=_ribola_xml(i, 200 + i))
        raise AssertionError(f"unexpected {request.url}")

    crawler = RibolaCrawler()
    return _make(
        crawler, handler, FETCH_AHEAD=fetch_ahead, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )


# --- NTL ---


def _ntl_crawler(fetch_ahead, fail_index=None):
    names = [
        "78344221376_Supermarket_Frana%20Galovica%2011A_KRAPINA_10101_cjenik_robe_31601_20260924_0202.csv",
        "78344221376_Supermarket_Glavna%201_ZAGREB_10102_cjenik_robe_31602_20260924_0202.csv",
        "78344221376_Supermarket_Trg%202_SPLIT_10103_cjenik_robe_31603_20260924_0202.csv",
    ]
    urls = [f"https://ntl.hr/uploads/csv/{n}" for n in names]
    header = (
        "Maloprodajna cijena;Cijena za jedinicu mjere;MPC za vrijeme "
        "posebnog oblika prodaje;Bazna cijena;Šifra proizvoda;Barkod;"
        "Naziv proizvoda;Marka proizvoda;Neto količina;Jedinica mjere;"
        "Kategorija proizvoda;Naziv posebnog oblika prodaje;Dostupnost"
    )

    def csv_for(i):
        return (
            f"{header}\n"
            f"1.99;1.99;;1.79;123{i};385012345678{i};Prod{i};Dukat;1;l;"
            f"Mlijeko;;da\n"
        )

    def handler(request):
        if request.url.path == "/cjenik/":
            links = "".join(f'<a href="{u}">x</a>' for u in urls)
            return httpx.Response(200, text=f"<html>{links}</html>")
        for i, url in enumerate(urls):
            if str(request.url) == url:
                if i == fail_index:
                    return httpx.Response(404)
                # NTL fetches with encodings=["windows-1250"] only.
                return httpx.Response(200, content=csv_for(i).encode("windows-1250"))
        raise AssertionError(f"unexpected {request.url}")

    crawler = NtlCrawler()
    return _make(
        crawler, handler, FETCH_AHEAD=fetch_ahead, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )


# --- Lidl ---

_LIDL_HEADER = (
    "NAZIV;ŠIFRA;MARKA;NETO_KOLIČINA;JEDINICA_MJERE;MALOPRODAJNA_CIJENA;"
    "CIJENA_ZA_JEDINICU_MJERE;MPC_ZA_VRIJEME_POSEBNOG_OBLIKA_PRODAJE;"
    "NAJNIZA_CIJENA_U_POSLJ._30_DANA;BARKOD;KATEGORIJA_PROIZVODA;"
    "Sidrena_cijena_na_02.05.2025"
)


def _lidl_crawler(fetch_ahead, fail_index=None):
    from urllib.parse import quote as _quote

    names = [
        "Supermarket 1_Ulica Dr. Franje Tudmana_30_10450_Jastrebarsko_1_24.09.2026_7.15h.csv",
        "Supermarket 2_Ulica Dr. Franje Tudmana_30_10450_Jastrebarsko_2_24.09.2026_7.15h.csv",
        "Supermarket 3_Ulica Dr. Franje Tudmana_30_10450_Jastrebarsko_3_24.09.2026_7.15h.csv",
    ]

    def csv_for(i):
        return (
            f"{_LIDL_HEADER}\n"
            f"Prod{i};123{i};Dukat;1;L;1.29;1.29;;1.19;385012345678{i};"
            f"Mliječni;1.25\n"
        )

    def handler(request):
        if request.url.path == "/c/cijene/s10073252":
            index = "".join(f'<a href="/{_quote(n)}"></a>' for n in names)
            return httpx.Response(200, text=index)
        for i, name in enumerate(names):
            if request.url.path == f"/{name}":
                if i == fail_index:
                    return httpx.Response(404)
                return httpx.Response(200, text=csv_for(i))
        raise AssertionError(f"unexpected {request.url}")

    crawler = LidlCrawler()
    return _make(
        crawler, handler, FETCH_AHEAD=fetch_ahead, MAX_RETRIES=1, REQUEST_DELAY=0.0
    )


# ---------------------------------------------------------------------------
# Five readers: FETCH_AHEAD 1 and 4 give the same result; a failing shop
# is skipped.
# ---------------------------------------------------------------------------


_BUILDERS = [
    ("tommy", _tommy_crawler, ["10180", "10181", "10182"]),
    ("kaufland", _kaufland_crawler, ["6730", "6731", "6732"]),
    ("ribola", _ribola_crawler, ["200", "201", "202"]),
    ("ntl", _ntl_crawler, ["10101", "10102", "10103"]),
    ("lidl", _lidl_crawler, ["1", "2", "3"]),
]


@pytest.mark.parametrize(
    "name,builder,expected_ids", _BUILDERS, ids=[b[0] for b in _BUILDERS]
)
def test_reader_same_result_fetch_ahead_1_and_4(name, builder, expected_ids):
    one = builder(1).get_all_products(DATE)
    four = builder(4).get_all_products(DATE)

    assert _snapshot(one) == _snapshot(four)
    # The index of Ribola and NTL is a set, so their order is not fixed.
    key = sorted if name in ("ribola", "ntl") else list
    assert key(s.store_id for s in one) == key(expected_ids)
    assert key(s.store_id for s in four) == key(expected_ids)
    assert all(len(s.items) == 1 for s in one + four)


@pytest.mark.parametrize(
    "name,builder,expected_ids", _BUILDERS, ids=[b[0] for b in _BUILDERS]
)
def test_reader_failing_middle_shop_is_skipped(name, builder, expected_ids):
    # fail_index is the second shop in each builder's index.
    remaining = [expected_ids[0], expected_ids[2]]
    stores = builder(4, fail_index=1).get_all_products(DATE)
    assert sorted(s.store_id for s in stores) == sorted(remaining)
    assert all(len(s.items) == 1 for s in stores)

    stores_one = builder(1, fail_index=1).get_all_products(DATE)
    assert sorted(s.store_id for s in stores_one) == sorted(remaining)


def test_blocked_during_backoff_sends_nothing_more():
    """A request waiting for its retry is not sent once another was blocked."""
    seen: list[str] = []
    blocked, other_started = threading.Event(), threading.Event()

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/0.csv":
            other_started.wait(5)
            return httpx.Response(500)
        other_started.set()
        # Answered while the first request waits for its retry.
        time.sleep(0.1)
        blocked.set()
        return httpx.Response(403)

    crawler = _make(
        _Crawler(),
        handler,
        FETCH_AHEAD=2,
        MAX_RETRIES=3,
        RETRY_BACKOFF_BASE=0.3,
        RETRY_BACKOFF_MAX=0.3,
    )
    got = list(crawler.fetch_ahead(["https://example.test/0.csv", "https://b.test/1"]))
    assert blocked.is_set()
    assert all(isinstance(g[2], CrawlerBlocked) for g in got)
    assert seen.count("/0.csv") == 1


def test_shorter_retry_after_does_not_shorten_the_cooldown():
    crawler = _make(_Crawler(), lambda r: httpx.Response(200))
    for seconds in ("60", "1"):
        response = httpx.Response(
            429,
            headers={"Retry-After": seconds},
            request=httpx.Request("GET", "https://example.test/x"),
        )
        err = httpx.HTTPStatusError("429", request=response.request, response=response)
        crawler._handle_request_error("https://example.test/x", err, 1, 3)
    assert crawler._cooldown["example.test"] - time.monotonic() > 50


def test_throttle_looks_again_when_the_cooldown_grew(monkeypatch):
    clock = [100.0]
    slept: list[float] = []
    crawler = _Crawler()
    crawler._cooldown["example.test"] = 110.0

    def fake_sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds
        if len(slept) == 1:
            crawler._cooldown["example.test"] = 130.0

    monkeypatch.setattr("crawler.store.base.monotonic", lambda: clock[0])
    monkeypatch.setattr("crawler.store.base.sleep", fake_sleep)
    crawler._throttle("https://example.test/x")
    assert slept == [10.0, 20.0]


def test_finished_files_are_released():
    import gc
    import weakref

    class Big:
        pass

    refs = []

    def fetch(url):
        big = Big()
        refs.append(weakref.ref(big))
        return big

    crawler = _Crawler()
    crawler.FETCH_AHEAD = 4
    alive = 0
    for _url, result, _error in crawler.fetch_ahead([str(i) for i in range(30)], fetch):
        del result
        gc.collect()
        alive = max(alive, sum(1 for r in refs if r() is not None))
    assert alive <= 5


_SHOP_FILE = re.compile(r"/files/10\d|/csv\d|/store\d|/uploads/csv/|\.csv$")


@pytest.mark.parametrize("ahead", [1, 4])
@pytest.mark.parametrize(
    "name,builder,expected_ids", _BUILDERS, ids=[b[0] for b in _BUILDERS]
)
def test_reader_blocked_at_second_shop(name, builder, expected_ids, ahead):
    """Tommy gives up, Lidl stops, the others keep what they have."""
    crawler = builder(ahead)
    fetch_text, calls = crawler.fetch_text, []

    def blocked_at_second(url, *args, **kwargs):
        if url.startswith("http") and _SHOP_FILE.search(url):
            calls.append(url)
            if calls.index(url) >= 1:
                # The first shop is answered before the block arrives.
                time.sleep(0.05)
                raise CrawlerBlocked("blocked")
        return fetch_text(url, *args, **kwargs)

    crawler.fetch_text = blocked_at_second
    if name == "tommy":
        with pytest.raises(CrawlerBlocked):
            crawler.get_all_products(DATE)
    else:
        assert len(crawler.get_all_products(DATE)) == 1


def test_kaufland_second_file_of_a_store_only_when_the_first_failed():
    for first_fails in (False, True):
        crawler = _kaufland_crawler(4)
        index = crawler.get_index(DATE)
        title, url = next(iter(index.items()))
        fetch_text, seen = crawler.fetch_text, []

        def fetch(u, *args, _first=url, _fails=first_fails, _seen=seen, **kwargs):
            _seen.append(u)
            if u == _first and _fails:
                raise httpx.ConnectError("no")
            return fetch_text(u.removesuffix("#2"), *args, **kwargs)

        crawler.get_index = lambda date, i=index, t=title, u=url: {
            **i,
            t + " ": u + "#2",
        }
        crawler.fetch_text = fetch
        stores = crawler.get_all_products(DATE)
        assert (url + "#2" in seen) is first_fails
        assert sorted(s.store_id for s in stores) == ["6730", "6731", "6732"]


def test_kaufland_same_file_listed_twice_does_not_shift_the_others():
    crawler = _kaufland_crawler(4)
    index = list(crawler.get_index(DATE).items())
    title, url = index[0]
    doubled = dict([index[0], (title + " ", url), *index[1:]])
    crawler.get_index = lambda date: doubled
    got = crawler.get_all_products(DATE)
    want = _kaufland_crawler(4).get_all_products(DATE)
    assert _snapshot(got) == _snapshot(want)
