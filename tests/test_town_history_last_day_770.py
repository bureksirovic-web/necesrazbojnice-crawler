"""#770: a town price-history line ends on the chain's last list.

Seed: one product in one town, four chains with open price spans.

    chain   span from   price   chain_latest_price.latest_price
    t770a   2026-12-10  1.00    2026-12-15
    t770b   2026-12-10  3.00    2026-12-29
    t770c   2026-11-21  2.50    2026-12-30
    t770d   2026-12-10  4.00    (no row)

An open span expands through ``cjena.spans_to_days`` to the end of the
asked range, so without the cap chain A would be charted at 1.00 up to
2026-12-30, 15 days after its last list. The town branches of
``service/routers/v2.py`` and ``service/price_history.py`` must keep only
days up to and including ``latest_price``; a chain with no row keeps
today's behaviour.

The daily and weekly series come from the same day expansion, so the
cap is asserted on both.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from tests._db_provision import (
    _pg,
    deprovision,
    provision_scratch,
    reload_cjena_schema,
    require_local_postgres,
)

TOWN = "t770town"
EAN = "7700000000001"

CHAINS = {
    "t770a": (
        "t770a-store",
        "CP-770-A",
        dt.date(2026, 12, 10),
        "1.00",
        dt.date(2026, 12, 15),
    ),
    "t770b": (
        "t770b-store",
        "CP-770-B",
        dt.date(2026, 12, 10),
        "3.00",
        dt.date(2026, 12, 29),
    ),
    "t770c": (
        "t770c-store",
        "CP-770-C",
        dt.date(2026, 11, 21),
        "2.50",
        dt.date(2026, 12, 30),
    ),
    "t770d": ("t770d-store", "CP-770-D", dt.date(2026, 12, 10), "4.00", None),
}


def _seed_770(provision) -> None:
    reload_cjena_schema(provision)
    chain_values = ", ".join(f"('{code}')" for code in CHAINS)
    sql = f"""
INSERT INTO cjena.towns (slug, name) VALUES ('{TOWN}', 'T770 Town');
INSERT INTO public.chains (code) VALUES {chain_values}
    ON CONFLICT (code) DO NOTHING;
INSERT INTO public.products (ean, brand, name, quantity, unit) VALUES
    ('{EAN}', 'TEST BRAND', 'History 770', 1.0, 'kg')
    ON CONFLICT (ean) DO NOTHING;
"""
    for code, (store_code, cp_code, _span_from, _price, _latest) in CHAINS.items():
        sql += f"""
INSERT INTO public.chain_products (chain_id, product_id, code, name, brand) VALUES
    ((SELECT id FROM public.chains WHERE code = '{code}'),
     (SELECT id FROM public.products WHERE ean = '{EAN}'),
     '{cp_code}', 'History 770', 'TEST BRAND')
    ON CONFLICT (chain_id, code) DO NOTHING;
INSERT INTO public.stores (chain_id, code)
VALUES ((SELECT id FROM public.chains WHERE code = '{code}'), '{store_code}')
    ON CONFLICT (chain_id, code) DO NOTHING;
INSERT INTO cjena.store_town
    (store_key, chain_code, store_code, town_slug, method, confidence)
VALUES ('{store_code}', '{code}', '{store_code}', '{TOWN}', 'manual', 1)
    ON CONFLICT DO NOTHING;
"""
        span_from = CHAINS[code][2].isoformat()
        price = CHAINS[code][3]
        sql += f"""
INSERT INTO cjena.price_spans
    (chain_product_id, store_id, chain_id, valid_from, valid_to,
     regular_price, special_price, available)
VALUES
    ((SELECT id FROM public.chain_products WHERE code = '{cp_code}'),
     (SELECT id FROM public.stores WHERE code = '{store_code}'),
     (SELECT id FROM public.chains WHERE code = '{code}'),
     '{span_from}', NULL, {price}, NULL, TRUE)
    ON CONFLICT DO NOTHING;
"""
        latest = CHAINS[code][4]
        if latest is not None:
            sql += f"""
INSERT INTO cjena.chain_latest_price (chain_id, latest_price) VALUES
    ((SELECT id FROM public.chains WHERE code = '{code}'), '{latest.isoformat()}')
    ON CONFLICT (chain_id) DO NOTHING;
"""
    sql += f"""
GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
"""
    _pg(sql, database=provision.database)


@pytest.fixture(scope="module")
def seeded_pg():
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _seed_770(provision)
        yield provision
    finally:
        deprovision(provision)


@contextmanager
def _history_client(provision, monkeypatch):
    """TestClient on the real v2 router, pool on the scratch DB."""
    import service.routers.v2 as v2mod

    db = ReadOnlyDatabase(provision.dsn, min_size=1, max_size=1)
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)
    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(v2mod.router, prefix="/v2")
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _get_history(client, **params):
    params.setdefault("product", EAN)
    params.setdefault("town", TOWN)
    r = client.get("/v2/history/", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _by_chain(points):
    out = {}
    for p in points:
        out.setdefault(p["chain"], []).append(p)
    return out


def _dates(rows):
    return [r["date"] for r in rows]


def _day_range(first, last):
    days = []
    day = first
    while day <= last:
        days.append(day.isoformat())
        day += dt.timedelta(days=1)
    return days


def test_town_history_ends_on_last_list(seeded_pg, monkeypatch):
    """A ends on 2026-12-15 and B on 2026-12-29 in a range to 2026-12-30;
    neither is drawn past its last list, daily or weekly."""
    with _history_client(seeded_pg, monkeypatch) as client:
        body = _get_history(client, **{"from": "2026-12-10", "to": "2026-12-30"})
    assert body["scope"] == "town"
    by_chain = _by_chain(body["points"])
    assert _dates(by_chain["t770a"]) == _day_range(
        dt.date(2026, 12, 10), dt.date(2026, 12, 15)
    )
    assert all(p["min_price"] == 1.0 for p in by_chain["t770a"])
    assert _dates(by_chain["t770b"]) == _day_range(
        dt.date(2026, 12, 10), dt.date(2026, 12, 29)
    )
    assert all(p["min_price"] == 3.0 for p in by_chain["t770b"])
    weekly = _by_chain(body["weekly"])
    assert [w["week_start"] for w in weekly["t770a"]] == [
        "2026-12-07",
        "2026-12-14",
    ]
    assert weekly["t770a"][-1]["n_days"] == 2
    assert [w["week_start"] for w in weekly["t770b"]] == [
        "2026-12-07",
        "2026-12-14",
        "2026-12-21",
        "2026-12-28",
    ]
    assert weekly["t770b"][-1]["n_days"] == 2


def test_town_history_daily_chain_has_all_40_days(seeded_pg, monkeypatch):
    """A chain listed every day for 40 days, price unchanged, keeps all
    40 days when its last list is the range end."""
    with _history_client(seeded_pg, monkeypatch) as client:
        body = _get_history(
            client,
            chains="t770c",
            **{"from": "2026-11-21", "to": "2026-12-30"},
        )
    by_chain = _by_chain(body["points"])
    assert _dates(by_chain["t770c"]) == _day_range(
        dt.date(2026, 11, 21), dt.date(2026, 12, 30)
    )
    assert len(by_chain["t770c"]) == 40
    assert all(p["min_price"] == 2.5 for p in by_chain["t770c"])


def test_town_history_chain_without_latest_row_unchanged(seeded_pg, monkeypatch):
    """No chain_latest_price row: the open span is drawn as today, to
    the end of the asked range."""
    with _history_client(seeded_pg, monkeypatch) as client:
        body = _get_history(
            client,
            chains="t770d",
            **{"from": "2026-12-10", "to": "2026-12-30"},
        )
    assert _dates(_by_chain(body["points"])["t770d"]) == _day_range(
        dt.date(2026, 12, 10), dt.date(2026, 12, 30)
    )


def test_town_history_range_before_last_list_unchanged(seeded_pg, monkeypatch):
    """A range ending before A's last list (2026-12-15) is unchanged."""
    with _history_client(seeded_pg, monkeypatch) as client:
        body = _get_history(
            client,
            chains="t770a",
            **{"from": "2026-12-10", "to": "2026-12-14"},
        )
    assert _dates(_by_chain(body["points"])["t770a"]) == _day_range(
        dt.date(2026, 12, 10), dt.date(2026, 12, 14)
    )


def test_compute_history_town_ends_on_last_list(seeded_pg):
    """service/price_history.compute_history has the same cap: with
    today 2026-12-30 and range 30d, A stops on the 15th and B on the 29th."""

    async def main():
        from service.price_history import compute_history

        db = ReadOnlyDatabase(seeded_pg.dsn, min_size=1, max_size=1)
        await db.connect()
        try:
            return await compute_history(
                db,
                EAN,
                range_name="30d",
                town=TOWN,
                today=dt.date(2026, 12, 30),
            )
        finally:
            await db.close()

    body = asyncio.run(main())
    assert body["scope"] == "town"
    by_chain = _by_chain(body["points"])
    assert _dates(by_chain["t770a"]) == _day_range(
        dt.date(2026, 12, 10), dt.date(2026, 12, 15)
    )
    assert _dates(by_chain["t770b"]) == _day_range(
        dt.date(2026, 12, 10), dt.date(2026, 12, 29)
    )
