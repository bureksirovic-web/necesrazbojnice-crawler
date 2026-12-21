"""RC7-T3a (#297): search + detail emit display_name from the unfiltered EAN listing set.

The filtered per-chain rows stay the offer scope; the canonical display name
is computed once per request from ALL listings sharing the product's EAN
(including normalized zero-padded aliases outside the candidate ids), with
the curated enrichment name winning outright. ``name`` and ``raw_name`` keep
the legacy (byte-identical retailer) values per the #889/#295 decision.
"""

import datetime as dt
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service import lemma_lookup as _lemma_lookup
from service.routers import v2


class _CatalogFixture:
    """One EAN, two chains, spar-filtered search vs unfiltered detail."""

    def __init__(self):
        self.identity_calls = 0
        self.products = [
            dict(
                id=1,
                ean="8710671203939",
                name=None,
                brand=None,
                display_name=None,
                quantity=None,
                unit=None,
            ),
        ]
        self.listings = [
            dict(
                id=11,
                product_id=1,
                chain_id=1,
                code="101",
                name="APPLE",
                brand=None,
                category=None,
                quantity="1",
                unit="kg",
            ),
            dict(
                id=12,
                product_id=1,
                chain_id=2,
                code="102",
                name="Golden apple classic",
                brand=None,
                category=None,
                quantity="1",
                unit="kg",
            ),
        ]
        # Rows the batched identity query returns: BOTH chains, regardless
        # of the filtered offer scope (the unfiltered listing set).
        self.identity_rows = [
            dict(ean="8710671203939", name="APPLE", brand=None, chain="spar"),
            dict(
                ean="8710671203939",
                name="Golden apple classic",
                brand=None,
                chain="lidl",
            ),
        ]

    async def fetch(self, sql, *args, **kwargs):
        if "ltrim(" in sql:
            self.identity_calls += 1
            return [dict(row) for row in self.identity_rows]
        if "GROUP BY cp.product_id" in sql:
            return [{"product_id": 1, "score": 1.0}]
        if "SELECT id FROM public.chains WHERE code = ANY" in sql:
            return [{"id": 1}]
        if "FROM public.products" in sql:
            assert "to_jsonb(products)->>'display_name'" in sql
            ids = (
                args[0]
                if isinstance(args[0], list)
                else [row["id"] for row in self.products]
            )
            return [row for row in self.products if row["id"] in ids]
        if "WHERE product_id = ANY($1::int[])" in sql:
            # The filtered offer scope: enforce the chain filter like prod.
            chain_ids = args[1]
            return [
                row
                for row in self.listings
                if row["product_id"] in args[0]
                and (chain_ids is None or row["chain_id"] in chain_ids)
            ]
        if "anchor_price_date" in sql:
            return [
                dict(
                    chain_product_id=pid,
                    store_id=pid,
                    eff_price=Decimal("2.39"),
                    unit_price=None,
                    price_date=dt.date(2026, 12, 8),
                )
                for pid in args[0]
            ]
        if "p.price_date >= $2::date" in sql:
            return []
        if "SELECT id, code FROM public.chains" in sql:
            return [{"id": 1, "code": "spar"}, {"id": 2, "code": "lidl"}]
        if "SELECT surface, lemma FROM public.query_lemma_lookup" in sql:
            return []
        raise AssertionError(sql)

    async def fetch_in_savepoint(self, sql, *args, **kwargs):
        # #735: the router's history read runs in a savepoint; the fake has
        # no transaction to protect, so it is the same read.
        return await self.fetch(sql, *args, **kwargs)

    async def fetchrow(self, sql, *args):
        if "FROM public.product_info" in sql:
            return None
        assert "WHERE ean = $1" in sql
        return next((row for row in self.products if row["ean"] == args[0]), None)

    async def fetchval(self, sql, *args):
        return False


@pytest.fixture
def catalog():
    # lemma_lookup caches module-globally; never leak one test's table into
    # the next (the fixture DB answers [] for the lemma lookup).
    _lemma_lookup.reset()
    fixture = _CatalogFixture()
    yield fixture
    _lemma_lookup.reset()


@pytest.fixture
def fixture_client(monkeypatch, catalog):
    monkeypatch.setattr(v2, "_v2db", lambda: catalog)
    monkeypatch.setattr(v2, "lookup_enrichment_name", lambda ean: None, raising=False)
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    return TestClient(app)


def test_filtered_search_and_detail_share_unfiltered_display_name(
    fixture_client, catalog
):
    client = fixture_client
    search = client.get("/v2/search/", params={"q": "apple", "chains": "spar"})
    assert search.status_code == 200, search.text
    products = search.json()["products"]
    assert len(products) == 1
    product = products[0]
    # Canonical name comes from the UNFILTERED set (lidl wins), while the
    # filtered offer scope only carries spar.
    assert product.get("display_name") == "Golden apple classic"
    assert product.get("name_source") == "lidl"
    # name/raw_name stay byte-identical to the legacy retailer value.
    assert product["name"] == "APPLE"
    assert product["raw_name"].encode() == b"APPLE"
    assert [row["chain"] for row in product["chains"]] == ["spar"]
    # ONE batched identity query per request, not one per product.
    assert catalog.identity_calls == 1

    catalog.identity_calls = 0
    detail = client.get("/v2/products/8710671203939/")
    assert detail.status_code == 200, detail.text
    product = detail.json()
    assert product.get("display_name") == "Golden apple classic"
    assert product.get("name_source") == "lidl"
    assert product["name"] == "APPLE"
    assert product["raw_name"].encode() == b"APPLE"
    # Detail is unfiltered: both chains carry offers.
    assert {row["chain"] for row in product["chains"]} == {"spar", "lidl"}
    assert catalog.identity_calls == 1


def test_enrichment_name_wins_with_enrichment_source(
    monkeypatch, fixture_client, catalog
):
    monkeypatch.setattr(
        v2, "lookup_enrichment_name", lambda ean: ("Fresh", "Apple classic")
    )
    detail = fixture_client.get("/v2/products/8710671203939/")
    assert detail.status_code == 200, detail.text
    product = detail.json()
    assert product.get("display_name") == "Apple classic"
    assert product.get("name_source") == "enrichment"
    assert product["name"] == "APPLE"
    assert product["raw_name"].encode() == b"APPLE"


def test_padded_ean_alias_shares_identity(catalog, fixture_client):
    # The identity query matches normalized aliases; the zero-padded row
    # must fold into the same canonical identity as the unpadded EAN.
    catalog.identity_rows = [
        dict(
            ean="008710671203939", name="Golden apple classic", brand=None, chain="lidl"
        ),
    ]
    detail = fixture_client.get("/v2/products/8710671203939/")
    assert detail.status_code == 200, detail.text
    product = detail.json()
    assert product.get("display_name") == "Golden apple classic"
    assert product.get("name_source") == "lidl"


def test_retailer_local_codes_keep_legacy_names(catalog, fixture_client):
    # A `chain:code` pseudo-EAN has no global identity: no canonical
    # override, legacy display path unchanged.
    catalog.products = [
        dict(
            id=1,
            ean="spar:88",
            name="MASLAC 350 g",
            brand=None,
            display_name=None,
            quantity="0.35",
            unit="kg",
        ),
    ]
    catalog.listings = [
        dict(
            id=11,
            product_id=1,
            chain_id=1,
            code="88",
            name="MASLAC 350 g",
            brand=None,
            category=None,
            quantity="0.35",
            unit="kg",
        ),
    ]
    catalog.identity_rows = []
    detail = fixture_client.get("/v2/products/spar:88/")
    assert detail.status_code == 200, detail.text
    product = detail.json()
    assert product.get("name_source") is None
    assert product["display_name"] == "MASLAC 350 g"
    assert product["raw_name"] == "MASLAC 350 g"


def test_nameless_listings_keep_legacy_fallback(catalog, fixture_client):
    # No usable name anywhere: canonical_name yields None and the legacy
    # fallback path stays exactly as before (no name_source claim).
    catalog.products = [
        dict(
            id=1,
            ean="8710671203939",
            name=None,
            brand=None,
            display_name=None,
            quantity=None,
            unit=None,
        ),
    ]
    catalog.listings = [
        dict(
            id=11,
            product_id=1,
            chain_id=1,
            code="101",
            name=None,
            brand=None,
            category=None,
            quantity="1",
            unit="kg",
        ),
        dict(
            id=12,
            product_id=1,
            chain_id=2,
            code="102",
            name=None,
            brand=None,
            category=None,
            quantity="1",
            unit="kg",
        ),
    ]
    catalog.identity_rows = [
        dict(ean="8710671203939", name=None, brand=None, chain="spar"),
    ]
    detail = fixture_client.get("/v2/products/8710671203939/")
    assert detail.status_code == 200, detail.text
    product = detail.json()
    assert product.get("name_source") is None
    assert product["display_name"] is None
    assert product["raw_name"] is None


# --------------------------------------------------------------------------
# RC7-T3b (#298): /v2/products/list/ shares the same canonical display_name.
# Precedence matches _assemble_products: stored display_name wins, then the
# canonical name from the UNFILTERED EAN listing set (ONE batched identity
# query per page), then the legacy product name. Response keys unchanged (no
# name_source); name/raw_name stay legacy (#889/#295).
# --------------------------------------------------------------------------


def test_list_and_filtered_search_share_unfiltered_display_name(
    fixture_client, catalog
):
    client = fixture_client
    search = client.get("/v2/search/", params={"q": "apple", "chains": "spar"})
    assert search.status_code == 200, search.text
    search_products = search.json()["products"]
    assert len(search_products) == 1
    assert search_products[0]["ean"] == "8710671203939"
    assert search_products[0]["display_name"] == "Golden apple classic"

    listing = client.get("/v2/products/list/", params={"cursor": 0, "limit": 1})
    assert listing.status_code == 200, listing.text
    body = listing.json()
    products = body["products"]
    assert len(products) == 1
    # Same EAN, same display_name as the filtered search (T3a semantics).
    assert products[0]["ean"] == "8710671203939"
    assert products[0]["display_name"] == "Golden apple classic"
    # name/raw_name stay legacy: no stored display_name, no legacy product
    # name, so both are None (byte-identical to the pre-T3b list output).
    assert products[0]["name"] is None
    assert products[0]["raw_name"] is None
    assert body["next_cursor"] == 1
    assert body["has_more"] is True
    # ONE batched identity lookup for the search request, ONE for the list
    # page — never one per product.
    assert catalog.identity_calls == 2


def test_stored_display_name_wins_in_list(catalog, fixture_client):
    # The stored display_name outranks the canonical listing-derived name,
    # exactly as in _assemble_products.
    catalog.products[0]["display_name"] = "Stored Apple Name"
    listing = fixture_client.get("/v2/products/list/", params={"cursor": 0, "limit": 1})
    assert listing.status_code == 200, listing.text
    product = listing.json()["products"][0]
    assert product["display_name"] == "Stored Apple Name"
    assert product["name"] == "Stored Apple Name"
    assert product["raw_name"] is None


def test_empty_list_page_skips_identity_lookup(catalog, fixture_client):
    catalog.products = []
    listing = fixture_client.get("/v2/products/list/", params={"cursor": 0, "limit": 1})
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["products"] == []
    assert body["next_cursor"] is None
    assert body["has_more"] is False
    # No candidate EANs on the page -> no identity query at all.
    assert catalog.identity_calls == 0
