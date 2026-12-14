"""#593 (GROCERY R0·B): one category registry for crawler API and hr web tiles.

The hr web sends 13 tile slugs (web/lib/categories.ts CHAIN_CATEGORIES slugs)
as ``category`` to /v2/search/; six of them (namirnice, ljekarne,
gradevinski-materijal, odjeca-obuca, bebe, gorivo) used to 422 because the
crawler's duplicate mapping only knew the older slug set. The single shared
registry lives in service/chain_categories.py and is exported as deterministic
JSON via ``python -m service.chain_categories`` for the hr generator
(web/scripts/generate-category-codes.mjs).

Contract per the ENRICHED guide on cr#593 and the parent DECISION:

- gorivo stays a search-only fuel selector restricted to ina and petrol;
  it is exported in web_codes flagged search_only_fuel (parent DECISION).
- Legacy aliases hrana, grocery, ljekarna, beba, odjeca remain valid but are
  excluded from the generated web codes.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest
from fastapi import HTTPException

from service.chain_categories import (
    FUEL_SEARCH_CHAINS,
    SEARCH_CATEGORY_PARAMS,
    WEB_CATEGORY_CODES,
)
from service.routers import v2

# The exact web->resolver pairs from the ENRICHED guide (cr#593).
WEB_TO_CATEGORY = {
    "namirnice": "grocery",
    "drogerija": "drugstore",
    "ljekarne": "pharmacy",
    "gradevinski-materijal": "electronics_home",
    "namjestaj": "electronics_home",
    "elektronika": "electronics_home",
    "sport": "sport",
    "odjeca-obuca": "fashion",
    "bebe": "baby_toys",
    "ljubimci": "pets",
    "auto": "auto",
    "knjige": "books",
    "gorivo": "fuel",
}

# Legacy aliases that must keep resolving (ENRICHED edge case 1).
LEGACY_ALIASES = {
    "hrana": "grocery",
    "grocery": "grocery",
    "ljekarna": "pharmacy",
    "beba": "baby_toys",
    "odjeca": "fashion",
}


@pytest.mark.parametrize(
    "category,expected", sorted(WEB_TO_CATEGORY.items()), ids=sorted(WEB_TO_CATEGORY)
)
def test_every_web_category_resolves(category, expected):
    """Each of the 13 hr web slugs resolves to its chain-registry category."""
    assert v2._resolve_search_category(category) == expected


def test_web_codes_are_exactly_the_13_web_slugs():
    assert set(WEB_CATEGORY_CODES) == set(WEB_TO_CATEGORY)
    assert len(WEB_CATEGORY_CODES) == 13


def test_registry_export_web_codes_match_resolver():
    for slug, expected in WEB_TO_CATEGORY.items():
        assert SEARCH_CATEGORY_PARAMS[slug] == expected


@pytest.mark.parametrize(
    "alias,expected", sorted(LEGACY_ALIASES.items()), ids=sorted(LEGACY_ALIASES)
)
def test_legacy_aliases_stay_valid(alias, expected):
    assert v2._resolve_search_category(alias) == expected


def test_diacritics_and_whitespace_case_insensitive():
    # ENRICHED edge case 2: " NAMJEŠTAJ " resolves to electronics_home.
    assert v2._resolve_search_category(" NAMJEŠTAJ ") == "electronics_home"


def test_unknown_category_raises_422():
    # ENRICHED edge case 3: unknown "banana" raises HTTP 422.
    with pytest.raises(HTTPException) as excinfo:
        v2._resolve_search_category("banana")
    assert excinfo.value.status_code == 422


def test_fuel_selector_is_search_only_and_restricted():
    # Parent DECISION on cr#593: gorivo resolves to fuel and is restricted
    # to ina and petrol; it has no chain-registry membership.
    assert v2._resolve_search_category("gorivo") == "fuel"
    assert FUEL_SEARCH_CHAINS == ("ina", "petrol")
    # The chains themselves stay grocery in the persisted registry.
    from service.chain_categories import get_chain_category

    assert get_chain_category("ina") == "grocery"
    assert get_chain_category("petrol") == "grocery"


def test_unknown_mapped_value_matches_no_chain():
    # Luna FIX round 2 (PR #614): only "fuel" gets the ina/petrol selector;
    # any other value outside CATEGORIES fails closed with zero matches
    # (never silently falls into the fuel selector).
    assert v2._chain_matches_search_category("fuel_unknown_value", "fuel") is False
    for code in ("ina", "petrol", "konzum", "bigbang"):
        assert v2._chain_matches_search_category(code, "fuel") is (
            code in FUEL_SEARCH_CHAINS
        )
        assert v2._chain_matches_search_category(code, "nema_takve_kategorije") is False


def _export() -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "service.chain_categories"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def test_export_is_deterministic_and_legacy_aliases_excluded():
    # ENRICHED edge case 5: repeated generation produces byte-identical output.
    first = _export()
    second = _export()
    assert first == second
    data = json.loads(first)
    assert set(data["web_codes"]) == set(WEB_TO_CATEGORY)
    # Legacy aliases never leak into the generated web codes.
    assert not set(LEGACY_ALIASES) & set(data["web_codes"])
    # The fuel flag required by the parent DECISION.
    assert "gorivo" in data["search_only_fuel"]["codes"]
    assert tuple(data["search_only_fuel"]["chains"]) == FUEL_SEARCH_CHAINS
