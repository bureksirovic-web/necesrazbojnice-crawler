"""The dm fallback (issue #722).

When no list is dated exactly the target day, the newest published list
dated on or before the target day and within 3 days of it is imported
under THAT LIST'S OWN DATE, never under the target day. The fixture is a
trimmed copy of the real dm index of 2026-12-20: the newest list is the
Friday one of 2026-12-18.
"""

import datetime
import json
from pathlib import Path

import pytest

from crawler.store.dm import DmCrawler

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
