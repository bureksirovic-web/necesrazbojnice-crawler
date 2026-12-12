"""RC7-T3b (#298): /v2/products/list/ shares the RC7-T3a canonical display_name.

The list endpoint resolves ``display_name`` with the same precedence as
``_assemble_products`` (crawler#297): the stored display_name wins, then the
canonical name from the UNFILTERED EAN listing set (ONE batched identity
query per page), then the legacy product name. ``name`` and ``raw_name``
keep their legacy values (byte-identical to the published retailer string,
#889/#295); the list response keys are unchanged (no ``name_source``).
"""

from test_api_names_rc7 import catalog, fixture_client  # noqa: F401


def test_list_and_filtered_search_share_unfiltered_display_name(
    fixture_client,  # noqa: F811
    catalog,  # noqa: F811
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


def test_stored_display_name_wins_in_list(catalog, fixture_client):  # noqa: F811
    # The stored display_name outranks the canonical listing-derived name,
    # exactly as in _assemble_products.
    catalog.products[0]["display_name"] = "Stored Apple Name"
    listing = fixture_client.get("/v2/products/list/", params={"cursor": 0, "limit": 1})
    assert listing.status_code == 200, listing.text
    product = listing.json()["products"][0]
    assert product["display_name"] == "Stored Apple Name"
    assert product["name"] == "Stored Apple Name"
    assert product["raw_name"] is None


def test_empty_list_page_skips_identity_lookup(catalog, fixture_client):  # noqa: F811
    catalog.products = []
    listing = fixture_client.get("/v2/products/list/", params={"cursor": 0, "limit": 1})
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["products"] == []
    assert body["next_cursor"] is None
    assert body["has_more"] is False
    # No candidate EANs on the page -> no identity query at all.
    assert catalog.identity_calls == 0
