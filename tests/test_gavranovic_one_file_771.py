"""Offline tests: one file per shop and day (#771).

fetch_text is replaced, so no network is used. Filenames use the two
formats the chain publishes; the date is 2026-12-20.
"""

import datetime
import logging

import pytest

from crawler.store.gavranovic import GavranovicCrawler

DATE = datetime.date(2026, 12, 20)

HEADER = [
    "Naziv proizvoda",
    "Šifra proizvoda",
    "Marka proizvoda",
    "Neto količina",
    "Jedinica mjere",
    "Maloprodajna cijena",
    "Naziv posebnog oblika prodaje",
    "Cijena za jedinicu mjere",
    "Barkod",
    "Kategorija proizvoda",
    "Dostupnost",
]


def csv_content(product: str, price: str) -> str:
    anchor = "Sidrena cijena na 10.09.2026"
    position = HEADER.index("Kategorija proizvoda")
    header = HEADER[:position] + [anchor] + HEADER[position:]
    row = [
        product,
        "123456",
        "ZAGREBKA MILJARNICA",
        "1",
        "kom",
        price,
        "",
        price,
        "3850123456789",
        "Mlijeko",
        "dostupno",
    ]
    row = row[:position] + ["0,99"] + row[position:]
    return ";".join(header) + "\r\n" + ";".join(row) + "\r\n"


def empty_csv() -> str:
    anchor = "Sidrena cijena na 10.09.2026"
    position = HEADER.index("Kategorija proizvoda")
    header = HEADER[:position] + [anchor] + HEADER[position:]
    return ";".join(header) + "\r\n"


NAME_443 = "Minimarket_1._Kozari_put_3._odvojak_22_ZAGREB"
NAME_302 = "Minimarket_143._DOMOBRANSKE_PUKOVNIJE_14_PLASKI"


def new_file(name: str, store_id: str, seq: int, hhmm: str) -> str:
    return f"62423481209_{name}_{store_id}_cjenik_robe_{seq}_20261220_{hhmm}.csv"


def old_file(name: str, store_id: str, seq: int, hms: str) -> str:
    return f"{name}_{store_id}_{seq}_20122026_{hms}.csv"


def index_html(hrefs: list[str]) -> str:
    links = "".join(f'<a href="{href}">{href}</a>' for href in hrefs)
    return f"<html><body><pre>{links}</pre></body></html>"


def run(monkeypatch, hrefs: list[str], contents: dict[str, str]):
    """Run get_all_products with fetch_text stubbed; return (stores, fetched)."""
    fetched: list[str] = []
    crawler = GavranovicCrawler()

    def fake_fetch(url, encodings=None, **kwargs):
        fetched.append(url)
        if url == crawler.INDEX_URL:
            return index_html(hrefs)
        return contents[url[len(crawler.INDEX_URL) :]]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    return crawler.get_all_products(DATE), fetched


def csv_fetches(fetched: list[str], crawler_url: str) -> list[str]:
    return [url for url in fetched if url != crawler_url]


def test_one_file_per_shop_all_read_in_index_order(monkeypatch):
    hrefs = [
        new_file(NAME_443, "443", 23103, "0649"),
        new_file(NAME_302, "302", 22983, "0428"),
    ]
    contents = {
        hrefs[0]: csv_content("PROIZVOD 443", "1,19"),
        hrefs[1]: csv_content("PROIZVOD 302", "2,29"),
    }
    stores, _fetched = run(monkeypatch, hrefs, contents)

    assert [store.store_id for store in stores] == ["443", "302"]
    assert [store.items[0].product for store in stores] == [
        "PROIZVOD 443",
        "PROIZVOD 302",
    ]


@pytest.mark.parametrize("newer_first", [False, True])
def test_two_files_newer_time_wins(monkeypatch, newer_first):
    older = new_file(NAME_443, "443", 9999, "0649")
    newer = new_file(NAME_443, "443", 100, "0700")
    hrefs = [newer, older] if newer_first else [older, newer]
    contents = {
        older: csv_content("STARIJI", "1,19"),
        newer: csv_content("NOVIJI", "1,29"),
    }
    crawler_url = GavranovicCrawler.INDEX_URL
    stores, fetched = run(monkeypatch, hrefs, contents)

    assert len(stores) == 1
    assert stores[0].store_id == "443"
    assert stores[0].items[0].product == "NOVIJI"
    assert str(stores[0].items[0].price) == "1.29"
    # Only the newer file is downloaded.
    assert csv_fetches(fetched, crawler_url) == [crawler_url + newer]


@pytest.mark.parametrize("higher_first", [False, True])
def test_same_time_higher_sequence_wins(monkeypatch, higher_first):
    lower = new_file(NAME_443, "443", 100, "0700")
    higher = new_file(NAME_443, "443", 200, "0700")
    hrefs = [higher, lower] if higher_first else [lower, higher]
    contents = {
        lower: csv_content("MANJI BROJ", "1,19"),
        higher: csv_content("VEĆI BROJ", "1,39"),
    }
    crawler_url = GavranovicCrawler.INDEX_URL
    stores, fetched = run(monkeypatch, hrefs, contents)

    assert len(stores) == 1
    assert stores[0].items[0].product == "VEĆI BROJ"
    assert csv_fetches(fetched, crawler_url) == [crawler_url + higher]


def test_newest_empty_falls_back_to_older(monkeypatch):
    older = new_file(NAME_443, "443", 100, "0649")
    newer = new_file(NAME_443, "443", 200, "0700")
    contents = {older: csv_content("STARIJI", "1,19"), newer: empty_csv()}
    stores, _fetched = run(monkeypatch, [older, newer], contents)

    assert len(stores) == 1
    assert stores[0].store_id == "443"
    assert stores[0].items[0].product == "STARIJI"


def test_both_empty_shop_has_no_prices(monkeypatch):
    older = new_file(NAME_443, "443", 100, "0649")
    newer = new_file(NAME_443, "443", 200, "0700")
    contents = {older: empty_csv(), newer: empty_csv()}

    stores, _fetched = run(monkeypatch, [older, newer], contents)

    assert stores == []


def test_same_time_and_number_first_in_index_wins_with_one_warning(monkeypatch, caplog):
    first = new_file(NAME_443, "443", 100, "0700")
    second = old_file(NAME_443, "443", 100, "07_00_00")
    contents = {
        first: csv_content("PRVI", "1,19"),
        second: csv_content("DRUGI", "9,99"),
    }
    crawler_url = GavranovicCrawler.INDEX_URL

    with caplog.at_level(logging.WARNING, logger="crawler.store.gavranovic"):
        stores, fetched = run(monkeypatch, [first, second], contents)

    assert len(stores) == 1
    assert stores[0].items[0].product == "PRVI"
    assert csv_fetches(fetched, crawler_url) == [crawler_url + first]
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.name == "crawler.store.gavranovic"
    ]
    assert len(warnings) == 1
    assert "443" in warnings[0].getMessage()
