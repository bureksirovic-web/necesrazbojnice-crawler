"""Chain retail categories for the NN 101/2026 daily price-list obligation.

Croatian law NN 101/2026 requires every retailer with a website to publish
daily price lists; cjena.hr crawls those published files. Before adding new
non-grocery chains (electronics, sport, pharmacy, ...), the ``chains`` table
needs a ``category`` field so grocery search/compare can exclude non-grocery
chains by default (issue #511, the first PR of the retail-coverage effort).

Field-name contract with orchestrator A (issue #491, comments 7494686520
and 7494806867, 2026-12-07): column ``chains.category VARCHAR(20)``, NULL
behaves as grocery, allowed values are the 11 codes in :data:`CATEGORIES`.
"""

from __future__ import annotations

# The 11 allowed category codes (#491 comment 7494806867, delta 1: 11-value
# domain, not 3; VARCHAR(20) fits all of them, electronics_home = 16 chars).
CATEGORIES: frozenset[str] = frozenset(
    {
        "grocery",
        "drugstore",
        "electronics_home",
        "sport",
        "baby_toys",
        "pets",
        "pharmacy",
        "auto",
        "books",
        "fashion",
        "other",
    }
)

# Chain code -> category. Contract: #491 comment 7494686520 and the
# reconciled brief in comment 7494806867 (delta 3). All 38 existing
# crawler.crawl CRAWLERS chains are grocery except bipa, mueller and dm
# (drugstore); santena is not in CRAWLERS yet and gets its entry when it
# lands.
CHAIN_CATEGORIES: dict[str, str] = {
    # --- existing chains (crawler.crawl CRAWLERS) ---
    "bipa": "drugstore",
    # Bio& bio: organic grocery chain (hr#902 coverage sweep #884).
    "biobio": "grocery",
    # Slavonija-Bošković: grocery chain, 150+ stores (hr#903).
    "boskovic": "grocery",
    "boso": "grocery",
    "branka": "grocery",
    "brodokomerc": "grocery",
    "bure": "grocery",
    "dm": "drugstore",
    # Djelo: Šibenik-hinterland grocery chain (hr#916).
    "djelo": "grocery",
    "djelo_vodice": "grocery",
    "dukat": "grocery",
    "eurospin": "grocery",
    "gavranovic": "grocery",
    "ina": "grocery",
    "inovine": "grocery",
    "jadranka_trgovina": "grocery",
    "kaufland": "grocery",
    "konzum": "grocery",
    "ktc": "grocery",
    "lidl": "grocery",
    "lorenco": "grocery",
    "metro": "grocery",
    "mueller": "drugstore",
    "ntl": "grocery",
    "petcentar": "grocery",
    "petrol": "grocery",
    "pivac": "grocery",
    # Mesnice Ravlić: butcher chain (hr#912).
    "ravlic": "grocery",
    # Tifon: MOL-group fuel stations; the feed carries station goods
    # only, so the chain starts outside grocery (parent DECISION #685).
    "tifon": "other",
    # Travel FREE: duty-free/travel shops (hr#905).
    "travelfree": "grocery",
    "plodine": "grocery",
    "ribola": "grocery",
    "roto": "grocery",
    "spar": "grocery",
    "stanic": "grocery",
    "stridon": "grocery",
    "studenac": "grocery",
    "tisak": "grocery",
    "tommy": "grocery",
    "trgocentar": "grocery",
    "trgovina-krk": "grocery",
    "vrutak": "grocery",
    "zabac": "grocery",
    "zoocity": "grocery",
    # zoocity/petcentar/ina/petrol/tisak/inovine stay "grocery" for demo
    # safety: reclassifying them (pets/other/books) would change grocery
    # search results, so it is a documented follow-up after A's API filter
    # is live (#491 comment 7494806867, delta 3), not part of this change.
    #
    # --- NN 101/2026 retail coverage, registered in CRAWLERS via #632 ---
    # Categories were fixed up front so adapters could tag rows at load time
    # (#491 comment 7494806867); these adapters merged 2026-12-07/08 and are
    # now in crawler.crawl CRAWLERS.
    "emmezeta": "electronics_home",
    "pevex": "electronics_home",
    "centar_tehnike": "electronics_home",
    "links": "electronics_home",
    "instar": "electronics_home",
    "hgspot": "electronics_home",
    "bigbang": "electronics_home",
    "jysk": "electronics_home",
    "ekupi": "electronics_home",
    "bauhaus": "electronics_home",
    "intersport": "sport",
    "sportvision": "sport",
    "prima_pharme": "pharmacy",
    "primapharme": "pharmacy",
    "gljz": "pharmacy",
    "ljekarne_smz": "pharmacy",
    "ljekarne_srce": "pharmacy",
    "vasezdravlje": "pharmacy",
    "joukhadar": "pharmacy",
    "sdz": "pharmacy",
    "farmacia": "pharmacy",
    "cakovec": "pharmacy",
    "mandis": "pharmacy",
    "istarske": "pharmacy",
    "dvorzak": "pharmacy",
    "lepes": "pharmacy",
    "talan": "pharmacy",
    "skupnjak": "pharmacy",
    "ljzz": "pharmacy",
    "vzz": "pharmacy",
    "zadar": "pharmacy",
    "jagatic": "pharmacy",
    "ljekarna_rijeka": "pharmacy",
    "ljekarna_sb": "pharmacy",
    "fett": "pharmacy",
    "vukovic": "pharmacy",
    "shibenik": "pharmacy",
    "marusic": "pharmacy",
    "krapina": "pharmacy",
    "krizevci": "pharmacy",
    "salus": "pharmacy",
    "dubrovnik": "pharmacy",
    # Nine single-site pharmacies batched in one shared module
    # (bureksirovic-web/necesrazbojnice-crawler#453).
    "biofarm": "pharmacy",
    "dajkovic": "pharmacy",
    "plantak": "pharmacy",
    "galesic": "pharmacy",
    "kemig4u": "pharmacy",
    "elbi_medikal": "pharmacy",
    "natura": "pharmacy",
    "gradjevinska_apoteka": "pharmacy",
    "karlovac_svarca": "pharmacy",
    "aromatica": "pharmacy",
    # Ljekarne Diabpharm (bureksirovic-web/necesrazbojnice-crawler#452):
    # one shared CSV for all retail units; the census's third Zagreb row
    # (Hodlova 2) is the company's registered office and fails closed.
    "diabpharm": "pharmacy",
    "pharmad": "pharmacy",
    # Ljekarna Bjelovar (bureksirovic-web/necesrazbojnice-crawler#437):
    # one shared anchor CSV (sidrena-cijena-robe.csv) for all census
    # branches; no per-branch pricing (the DECISION ruling).
    "bjelovar": "pharmacy",
    # Ljekarna Kremić (bureksirovic-web/necesrazbojnice-crawler#446):
    # one shared chain-wide CSV for the three retail outlets; the census's
    # Zadar V.Novaka 6 record is the sjedište and gets no store row.
    "kremic": "pharmacy",
    "tokic": "auto",
    "auto_hrvatska": "auto",
    "hocu_knjigu": "books",
    "skolska_knjiga": "books",
    "babycenter": "baby_toys",
    "deichmann": "fashion",
    # --- still planned (NN 101/2026 retail coverage, adapters not merged) ---
    "ikea": "electronics_home",
    "lesnina_xxxl": "electronics_home",
    "decathlon": "sport",
    "hervis": "sport",
    "narodne_novine": "books",
    "europa92": "fashion",
}


# ---------------------------------------------------------------------------
# #593 (GROCERY R0·B): the single category registry shared by the crawler API
# (/v2/search/ `category` param) and the hr web tiles (web/lib/categories.ts).
# Before #593 the router carried a duplicate mapping that only knew the older
# slug set, so six hr tile slugs (namirnice, ljekarne, gradevinski-materijal,
# odjeca-obuca, bebe, gorivo) 422'd.
#
# Parent DECISION on cr#593: gorivo stays a search-only fuel selector
# restricted to chains ina and petrol (they map to grocery in
# CHAIN_CATEGORIES above). The grocery-scope YAML exclusion (#577 ruling 4)
# applies to the grocery chain list, NOT to this search-category parameter
# surface: the fuel selector is a search affordance that never yields grocery
# lines. "fuel" is therefore a resolver value with no chain-registry
# membership; the router special-cases it against FUEL_SEARCH_CHAINS.
# ---------------------------------------------------------------------------

#: hr web tile slug (and legacy alias) -> chain-registry category (or "fuel").
#: Keys not in WEB_CATEGORY_CODES are legacy aliases, excluded from the
#: generated web codes but still accepted by the resolver.
SEARCH_CATEGORY_PARAMS: dict[str, str] = {
    "namirnice": "grocery",
    "grocery": "grocery",
    "hrana": "grocery",
    "drogerija": "drugstore",
    "ljekarna": "pharmacy",
    "ljekarne": "pharmacy",
    "gradevinski-materijal": "electronics_home",
    "namjestaj": "electronics_home",
    "elektronika": "electronics_home",
    "sport": "sport",
    "odjeca": "fashion",
    "odjeca-obuca": "fashion",
    "beba": "baby_toys",
    "bebe": "baby_toys",
    "ljubimci": "pets",
    "auto": "auto",
    "knjige": "books",
    "gorivo": "fuel",
}

#: The 13 web-facing slugs exported to the hr generator; exactly the slugs of
#: web/lib/categories.ts CHAIN_CATEGORIES (ENRICHED guide, cr#593).
WEB_CATEGORY_CODES: frozenset[str] = frozenset(
    {
        "namirnice",
        "drogerija",
        "ljekarne",
        "gradevinski-materijal",
        "namjestaj",
        "elektronika",
        "sport",
        "odjeca-obuca",
        "bebe",
        "ljubimci",
        "auto",
        "knjige",
        "gorivo",
    }
)

#: Chains the search-only `gorivo` fuel selector is restricted to (parent
#: DECISION on cr#593: "exactly as today (chain_categories.py:51,63)").
FUEL_SEARCH_CHAINS: tuple[str, ...] = ("ina", "petrol")


def registry_export() -> dict[str, object]:
    """Deterministic JSON-serializable export of the shared registry.

    Consumed by the hr generator (web/scripts/generate-category-codes.mjs)
    to produce web/lib/category-codes.generated.ts. Sorted keys everywhere so
    repeated generations are byte-identical (ENRICHED edge case 5).
    """
    web_codes = {
        slug: SEARCH_CATEGORY_PARAMS[slug] for slug in sorted(WEB_CATEGORY_CODES)
    }
    aliases = {
        alias: SEARCH_CATEGORY_PARAMS[alias]
        for alias in sorted(
            key for key in SEARCH_CATEGORY_PARAMS if key not in WEB_CATEGORY_CODES
        )
    }
    return {
        "aliases": aliases,
        "search_only_fuel": {"chains": list(FUEL_SEARCH_CHAINS), "codes": ["gorivo"]},
        "web_codes": web_codes,
    }


def get_chain_category(code: str) -> str:
    """Return the category of a chain code; unknown chains are "other".

    Lookup is whitespace- and case-insensitive. "other" is the fail-closed
    default: an unknown chain is excluded from grocery search, never
    silently included (#491 comment 7494686520).

    Args:
        code: The chain code (e.g. ``Chain.code``).

    Returns:
        One of :data:`CATEGORIES`.
    """
    return CHAIN_CATEGORIES.get(code.strip().lower(), "other")


if __name__ == "__main__":  # pragma: no cover - deterministic export entrypoint
    import json
    import sys

    json.dump(
        registry_export(), sys.stdout, ensure_ascii=False, indent=2, sort_keys=True
    )
    sys.stdout.write("\n")
