"""Read-only generic and exact grocery basket comparison.

The canonical route and the query-parameter alias share this handler. Generic
lines compare the checkout cost of whole packs. Exact EAN lines charge the
retailer's pack price times the pack count.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import os
import re
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import lru_cache
from typing import Any

from asyncpg import QueryCanceledError
from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

from common.barcodes import global_ean_key, normalize_barcode
from service import lemma_lookup as _lemma_lookup
from service.chain_names import chain_display_name
from service.config import settings
from service.leaf_units import leaf_default_unit
from service.listing_queries import PRODUCE_TERMS
from service.listing_queries import fold_name as _fold
from service.listing_queries import listing_rules
from service.product_facts import OfferPack, ProductFacts, facts_for
from service.query_intent import resolve_query
from service.pack_size import (
    QuantityFamily,
    _WHOLESALE_CHAINS,
    _normalise_unit,
    _parse_quantity,
    canonicalise_pack,
    is_missing_or_fallback_unit_price,
)

# ---------------------------------------------------------------------------
# Bounds (each mirrors an existing bounded surface of the API)
# ---------------------------------------------------------------------------

#: Same bound as GET /v2/basket/ (MAX_BASKET_ITEMS).
MAX_LINES = 50
#: Same bound as /v2/basket/plan/ qty (MAX_BASKET_LINE_QTY).
MAX_LINE_QTY = 999
#: A requested amount is a positive number up to the same bound.
MAX_LINE_AMOUNT = Decimal(999)
#: Match candidates fetched per query line (per retailer).
MAX_LINE_MATCHES = 48
#: RC4-T7 (#288): ONE overall per-request read budget for the whole
#: basket-lines read phase (sized by RC4-T0, hr#1338: 5000 ms), the
#: matching per-statement statement_timeout override on the direct
#: fetches, and the Retry-After hint carried by the timeout 503.
#: PR #742 round 3 (reviewer ruling 21.12): the budget is ONE setting,
#: V2_BASKET_LINES_READ_BUDGET_MS (service/config.py, next to the other
#: read limits); the production default stays 5000 ms. The test session
#: raises it in tests/conftest.py so the heavy cart tests measure
#: correctness, not machine speed.
_BASKET_LINES_BUDGET_S = settings.v2_basket_lines_read_budget_ms / 1000.0
_BASKET_LINES_STATEMENT_TIMEOUT_MS = "5000"
_OTHER_CHAIN_EVIDENCE_STATEMENT_TIMEOUT_MS = "800"
_BASKET_LINES_RETRY_AFTER_SECONDS = "2"
#: At most 3 suggestions per ambiguous line (contract).
MAX_SUGGESTIONS = 3
#: F8 familiarity threshold (issue #147): saving >= max(€2.00, 5 % of best single).
SPLIT_MIN_SAVING_EUR = Decimal("2.00")
SPLIT_MIN_SAVING_PCT = Decimal("0.05")

#: Family base-unit labels for the "pack" / "unit_price" display strings.
_FAMILY_LABEL = {
    QuantityFamily.MASS: "kg",
    QuantityFamily.VOLUME: "l",
    QuantityFamily.PIECE: "kom",
}

_PRICE_QUANT = Decimal("0.01")

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Payable-retail contract (issue #608, GOAL F3)
# ---------------------------------------------------------------------------

# Card readers and memory cards are merchandise. Require promotion language
# in names, or a structured special_sale_type on the observation.
_LOYALTY_COND_RE = re.compile(r"\b(?:vjerno\w*|kartic\w*)\b", re.IGNORECASE)
# Card readers, memory/SIM/graphics cards are merchandise, not a loyalty card.
_CARD_MERCH_RE = re.compile(
    r"\b(?:citac\w*|memorijsk\w*|sdhc|sdxc|micro\s*sd|sd|sim|graficka|zvucna|mrezna)\b",
    re.IGNORECASE,
)
_WHOLESALE_NAME_RE = re.compile(r"\b(?:gastro|horeca)\b", re.IGNORECASE)


def has_loyalty_conditional_marker(name: str | None) -> bool:
    """True when the listing name carries a loyalty/conditional marker."""
    if not name:
        return False
    folded = _fold(name)
    return bool(_LOYALTY_COND_RE.search(folded)) and not _CARD_MERCH_RE.search(folded)


def is_payable_retail(
    name: str | None, wholesale_case: bool, available: bool, *, reviewed: bool = False
) -> bool:
    """A reviewed classification supersedes wholesale hints in the raw name."""
    return (
        available
        and not wholesale_case
        and (reviewed or not _WHOLESALE_NAME_RE.search(name or ""))
        and not has_loyalty_conditional_marker(name)
    )


# ---------------------------------------------------------------------------
# Request model + line validation (422 field-level errors)
# ---------------------------------------------------------------------------


class BasketLinesRequest(BaseModel):
    """POST /v2/basket/lines body (contract comment 7493017093).

    ``lines`` items are validated field-by-field in ``_validate_lines`` so
    every malformed line produces a 422 entry pointing at the exact field
    (``lines[i].amount`` etc.) — FastAPI's own 422 covers ``town``/``lines``
    (missing, wrong type, empty list).
    """

    town: str = Field(..., min_length=1, max_length=200)
    lines: list[dict[str, Any]] = Field(..., min_length=1)


# ---------------------------------------------------------------------------
# Response models (crawler#596): every pick a validated model
# ---------------------------------------------------------------------------

#: DECISION (crawler#596, comment 7675017249): a ``special_sale_type`` value
#: establishes a loyalty/coupon CONDITION (``conditional=True``) iff its
#: diacritic-folded, lowercased text contains any of these tokens. Plain
#: AKCIJA/sale/promo/seasonal/brand text stays an ordinary ``is_special``
#: discount with ``conditional=False``.
_LOYALTY_CONDITIONAL_TOKENS = (
    "kartica",
    "card",
    "vjeran",
    "loyalty",
    "club",
    "coupon",
    "voucher",
    "bonus",
    "plus",
    "gratis",
    "poklon",
    "1+1",
    "2+1",
    "3+1",
    "n+1",
    "clan",
    "klub",
    "kupon",
    "moje dm",
)


def _is_conditional_sale(sale_type: str | None) -> bool:
    """The DECISION predicate — see ``_LOYALTY_CONDITIONAL_TOKENS``."""
    folded = _fold(sale_type or "")
    return any(token in folded for token in _LOYALTY_CONDITIONAL_TOKENS)


class BasketChosenOffer(BaseModel):
    """The winning offer of one store line: listing identity, effective
    price and the #596 offer flags. Both line types carry the winning
    observation date. Only query lines currently include is_special."""

    ean: str | None = None
    name: str
    pack: str | None = None
    price: float
    unit_price: str | None = None
    store_id: int
    chain_product_id: int
    conditional: bool
    wholesale_case: bool
    price_date: str | None = None
    is_special: bool = False


class BasketNearbyOffer(BaseModel):
    """A ≤20 km out-of-scope suggestion (#275). Never contributes to a
    store's totals or the ranking. ``line``/``ean`` belong to the canonical
    per-line carrier only — the cell mirror omits both keys."""

    chain: str
    store_code: str
    town_name: str | None
    distance_km: float | None
    price: float
    offer_scope: str
    store_id: int
    chain_product_id: int
    conditional: bool
    wholesale_case: bool
    line: int | None = None
    ean: str | None = None


class BasketSuggestion(BaseModel):
    """One ambiguity suggestion — the same listing identity and effective
    price as a chosen offer, without the winning-row metadata."""

    ean: str
    name: str
    pack: str
    pack_quantity: float
    pack_count: int
    unit: str
    store_id: int
    chain_product_id: int
    price: float
    conditional: bool
    wholesale_case: bool


class BasketIneligibleOffer(BaseModel):
    """#696/#608 additive-only: one losing ineligible observation (stale,
    wholesale-case, conditional/loyalty), listed beside the eligible winner
    — or alone when the store has no eligible offer for the line — so the
    #608 labelled-row contract survives. Raw observation values (min_price
    is the un-qty-scaled eff price); never enters chosen/price/totals/
    ranking. The cheapest losing row of the store wins the slot, mirroring
    the search-side ineligible siblings (v2 AC2)."""

    eligibility: str
    min_price: float | None
    price_date: str | None
    store_id: int
    chain_product_id: int
    name: str | None
    wholesale_case: bool


class BasketLine(BaseModel):
    line: int
    query: str | None
    ean: str | None
    amount: float
    unit: str | None
    # Absent on a missing query line (only priced lines carry a pack count).
    pack_count: int | None = None
    chosen: BasketChosenOffer | None
    price: float | None
    missing: bool
    nearby: BasketNearbyOffer | None = None
    # crawler#608 (GOAL F3): additive per-line keys — payable = ordinary
    # payable retail offer (available AND not wholesale-case AND no
    # loyalty/conditional marker); chain_data_date = the chain's newest
    # accepted price date from cjena.chain_latest_price (null on probe
    # failure; staleness stays consumer-decidable).
    payable: bool
    chain_data_date: str | None
    # crawler#696 (additive-only, #608 contract): the store's cheapest
    # ineligible observation for this line. Absent (omitted from JSON)
    # when the store has no ineligible observation for the line.
    ineligible: list[BasketIneligibleOffer] | None = None


class BasketStore(BaseModel):
    store_id: int
    store_name: str
    distance_m: float | None
    store_code: str | None
    address: str | None
    chain: str
    chain_name: str
    complete: bool
    missing_count: int
    missing: list[int]
    total: float | None
    lines: list[BasketLine]

    @model_validator(mode="after")
    def _complete_requires_total(self) -> "BasketStore":
        # F7: a store claiming completeness must carry its total.
        if self.complete and self.total is None:
            raise ValueError("a complete store must carry a non-null total")
        return self


class BasketRankingEntry(BaseModel):
    store_id: int
    total: float


class BasketSplit(BaseModel):
    store_a: int
    store_b: int
    total: float
    saving: float | None


class BasketAmbiguousLine(BaseModel):
    line: int
    query: str
    suggestions: list[BasketSuggestion]


class BasketLinesResponse(BaseModel):
    """POST /v2/basket/lines response (typed contract, crawler#596).

    Registered on the route with ``response_model_exclude_unset=True`` so
    optional keys a payload never sets (a missing line's ``pack_count``,
    the cell mirror's ``line``/``ean``) stay omitted from the JSON.
    """

    town: str
    town_name: str
    radius_km: float | None
    as_of: str
    stores: list[BasketStore]
    ranking: list[BasketRankingEntry]
    split: BasketSplit | None
    ambiguous: list[BasketAmbiguousLine]
    nearby_suggestions: list[BasketNearbyOffer]
    unknown_eans: list[str]
    rule: str


@dataclass(frozen=True)
class QueryLine:
    index: int
    query: str
    amount: Decimal
    unit: str | None
    family: QuantityFamily | None  # None when no unit was given
    multiplier: Decimal = Decimal(1)


@dataclass(frozen=True)
class EanLine:
    index: int
    ean: str
    qty: int
    price_date: dt.date | None = None  # resolved independently for each store


class LineValidationError(Exception):
    """Field-level 422 errors; ``errors`` is FastAPI's native detail shape."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        self.errors = errors
        super().__init__("malformed lines")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_lines(raw_lines: list[Any]) -> list[QueryLine | EanLine]:
    """Validate every line; raise LineValidationError with field-level errors.

    A line carries exactly one of ``query`` / ``ean``. ``amount`` / ``unit``
    are optional (amount defaults to 1); ``qty`` is optional (defaults to 1).
    Unknown extra keys in a line dict are ignored (additive tolerance);
    wrong-typed or out-of-range values are 422 entries.
    """
    errors: list[dict[str, Any]] = []
    parsed: list[QueryLine | EanLine] = []
    if len(raw_lines) > MAX_LINES:
        errors.append(
            {
                "loc": ["lines"],
                "msg": f"at most {MAX_LINES} lines (the GET /v2/basket/ bound)",
            }
        )
        raise LineValidationError(errors)

    for i, raw in enumerate(raw_lines):
        loc = ["lines", i]
        if not isinstance(raw, dict):
            errors.append({"loc": loc, "msg": "line must be an object"})
            continue
        has_query = "query" in raw
        has_ean = "ean" in raw
        if has_query and has_ean:
            errors.append(
                {"loc": loc, "msg": "line must carry exactly one of 'query' or 'ean'"}
            )
            continue
        if not has_query and not has_ean:
            errors.append(
                {"loc": loc, "msg": "line must carry one of 'query' or 'ean'"}
            )
            continue

        if has_ean:
            ean_raw = raw.get("ean")
            if not isinstance(ean_raw, str) or not ean_raw.strip():
                errors.append(
                    {"loc": [*loc, "ean"], "msg": "ean must be a non-empty string"}
                )
                continue
            ean = normalize_barcode(ean_raw.strip()) or ean_raw.strip()
            qty_raw = raw.get("qty", 1)
            if isinstance(qty_raw, bool) or not isinstance(qty_raw, int):
                errors.append(
                    {
                        "loc": [*loc, "qty"],
                        "msg": "qty must be an integer (optional, default 1)",
                    }
                )
                continue
            if not (1 <= qty_raw <= MAX_LINE_QTY):
                errors.append(
                    {
                        "loc": [*loc, "qty"],
                        "msg": f"qty must be between 1 and {MAX_LINE_QTY}",
                    }
                )
                continue
            parsed.append(EanLine(index=i, ean=ean, qty=qty_raw))
            continue

        # query line
        query = raw.get("query")
        if not isinstance(query, str) or not query.strip():
            errors.append(
                {"loc": [*loc, "query"], "msg": "query must be a non-empty string"}
            )
            continue
        query = query.strip()
        if len(query) > 200:
            errors.append(
                {"loc": [*loc, "query"], "msg": "query must be at most 200 characters"}
            )
            continue

        amount_raw = raw.get("amount", 1)
        if amount_raw is None:
            amount_raw = 1
        if not _is_number(amount_raw):
            errors.append(
                {
                    "loc": [*loc, "amount"],
                    "msg": "amount must be a number (optional, default 1)",
                }
            )
            continue
        amount = Decimal(str(amount_raw))
        if not amount.is_finite() or amount <= 0 or amount > MAX_LINE_AMOUNT:
            errors.append(
                {
                    "loc": [*loc, "amount"],
                    "msg": f"amount must be a positive number up to {MAX_LINE_AMOUNT}",
                }
            )
            continue

        unit_raw = raw.get("unit")
        family: QuantityFamily | None = None
        unit: str | None = None
        multiplier = Decimal(1)
        if unit_raw is not None:
            if not isinstance(unit_raw, str):
                errors.append(
                    {"loc": [*loc, "unit"], "msg": "unit must be a string (optional)"}
                )
                continue
            normalised = _normalise_unit(unit_raw)
            unit = unit_raw.strip().lower()
            if normalised is None and unit != "pak":
                errors.append(
                    {
                        "loc": [*loc, "unit"],
                        "msg": f"unknown unit {unit_raw!r} (expected kg/g, l/ml, kom or pak)",
                    }
                )
                continue
            if normalised is not None:
                family, multiplier = normalised

        parsed.append(QueryLine(i, query, amount, unit, family, multiplier))

    if errors:
        raise LineValidationError(errors)
    return parsed


# ---------------------------------------------------------------------------
# Relevance whitelist — the F3 guard predicates (v2.py), applied per contract
# ---------------------------------------------------------------------------


# Common price-list abbreviations that name the same grocery item.
_QUERY_NAMES = {
    "toaletni papir": (
        "toaletni papir",
        "toalet papir",
        "toal papir",
        "wc papir",
        "papir wc",
        "papir toaletni",
        "t p",
        "tp",
    ),
    "deterdzent": ("deterdzent", "detergent", "det"),
    # Boso's milk listings abbreviate the word to "mlije" (cjena-hr#1142,
    # regression #1235): "MLIJE DUKAT 1 l TRAJ.2,8% PET" must answer a
    # "mlijeko" basket line.
    "mlijeko": ("mlijeko", "mlije"),
    # A1-BUCKETS#3 (crawler#309): bucket synonyms — the qualifier tokens
    # (fat percentage, flour type, egg size) are protected: an alternate's
    # whole-word set must be a subset of the listing name's words.
    "mlijeko 2,8": (
        "mlijeko 2,8",
        "trajno mlijeko 2,8",
        "mlijeko uht 2,8",
        "mlijeko 2.8",
    ),
    "brasno t-550": (
        "brasno t 550",
        "brasno tip 550",
        "brasno glatko 550",
    ),
    "jaja m": (
        "jaja m",
        "jaja vel m",
        "jaja velicina m",
    ),
}
# The generic term "za" is exempt only in these product-use phrases.
_DETERGENT_USES = re.compile(r"\bza (?:rublje|pranje|posude|sude)\b")
_STAPLE_EXCLUSIONS = {
    "mlijeko": "djecje dojencad mlijecni cokolada coksa sapun med prahu",
    "jaja": "deko dekor naljepnice rezac boja set ukras kalup gastro vreca vreci vrecici cokoladna cokoladno kinder cm",
    "ulje": "motorno motor transmisiono etericno masazno",
    "toaletni papir": "vl vlazni vlazne maramice",
    "kava": "salica bijela napitak",
    "secer": "gastro vanilin vanilija rum",
    "pelene": "tetra visekratne",
    "caj": "vape vaping",
    "riza": "pas pse feline meso mesa mesom kas pov gov",
}
# Croatian inflections cannot be enumerated word-for-word: "VLAŽANI" slipped
# past the exact list above and wet wipes won as cheapest for "toaletni
# papir" (cjena-hr#1502 defect 2, issue #353). A stem prefix matches every
# inflected form ("vlaz*" = vlažan/vlažna/vlažno/vlažni/vlažne/vlažani ...;
# note the stem is "vlaz", not "vlazn" — "vlazani" inflects before the -n).
# Stems are per-term: they demote only inside this guard, never on the
# search side, and never for other queries.
_STEM_EXCLUSIONS = {
    "toaletni papir": ("vlaz",),
    "caj": ("kupk", "salic", "nikotin"),
    "riza": (
        "krek",
        "pire",
        "kasic",
        "desert",
        "puding",
        "pudjing",
        "keks",
        "mack",
        "pilet",
        "perad",
        "povrc",
    ),
}
_RICE_CHOCOLATE_NAME = re.compile(r"\b(?:cok|coko|cokolad\w*)\b")
_RICE_DERIVED_NAME = re.compile(
    r"\b(?:na\s+mli(?:j\w*)?|"
    r"(?:riba|losos|tuna|goved(?:ina)?|janjetina|svinjetina|patka)\s*/\s*riz(?:a|e|i|u|om))\b"
)
_TEA_ACCOMPANIMENT_NAME = re.compile(r"\buz\s+caj\b")
_CATEGORY_EXCLUSIONS = {
    "caj": re.compile(r"\b(?:njega tijela|kozmetik\w*)\b"),
    "riza": re.compile(
        r"^\s*(?:dog|cat)\s+(?:dry|wet|snacks?|cooked)\b|"
        r"\b(?:grickalic\w*|djecj\w* hran\w*|gotov\w* jel\w*|"
        r"hran\w* za (?:ps\w*|mack\w*|kucn\w* ljubimc\w*))\b"
    ),
}
# These staples have a natural dimension even when a quantity has no unit.
_STAPLE_FAMILIES = {
    "mlijeko": QuantityFamily.VOLUME,
    "ulje": QuantityFamily.VOLUME,
    "jaja": QuantityFamily.PIECE,
    "toaletni papir": QuantityFamily.PIECE,
    "pelene": QuantityFamily.PIECE,
    "kava": QuantityFamily.MASS,
    "brasno": QuantityFamily.MASS,
    "kruh": QuantityFamily.MASS,
    "secer": QuantityFamily.MASS,
}


# Typical retail packs when the list does not specify a quantity.
_RETAIL_PACKS = {
    "kruh": (Decimal("0.25"), Decimal("1.5")),
    "brasno": (Decimal("0.5"), Decimal(2)),
    "kava": (Decimal("0.1"), Decimal(1)),
    "toaletni papir": (Decimal(4), Decimal(32)),
    "pelene": (Decimal(10), Decimal(100)),
    "deterdzent": (Decimal("0.25"), Decimal(5)),
}


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", _fold(text))


# A1-BUCKETS#3 (crawler#309): retail names write percentages with a decimal
# comma ("2,8") and some listings use a dot ("2.8"). Punctuation splitting
# turns both into the tokens {"2", "8"}, so set-subset matching would let
# "MLIJEKO 8,2% 1L" pass a "mlijeko 2,8" line (the digits reorder). Fix:
# normalise the comma to a dot ("2,8" -> "2.8") and keep a digit-dot-digit
# as ONE token, so "2,8" and "2.8" are the protected token "2.8", distinct
# from "8.2" (digits reorder), "3.2" and a bare "28" (fix round: stripping
# the separator instead would collapse "28" onto "2,8" — over-match).
# Non-digit dots stay separators as before ("T.P." -> {"t", "p"}), so the
# existing abbreviations keep matching. Scope: the whitelist predicate only
# — _words keeps its punctuation-splitting tokenization, because the DB-side
# anchor patterns it feeds must still match the raw "2,8" inside listing
# names.
_DECIMAL_COMMA = re.compile(r"(?<=\d),(?=\d)")
_WHITELIST_WORD = re.compile(r"\d+\.\d+|[^\W_]+")


def _whitelist_words(text: str) -> list[str]:
    return _WHITELIST_WORD.findall(_DECIMAL_COMMA.sub(".", _fold(text)))


def _query_names(query: str) -> tuple[str, ...]:
    return _QUERY_NAMES.get(_fold(query), (query,))


def _passes_word_whitelist(display_name: str, query: str) -> bool:
    name_words = set(_whitelist_words(display_name))
    return any(
        (words := set(_whitelist_words(name))) and words <= name_words
        for name in _query_names(query)
    )


def _passes_accessory_guard(
    display_name: str,
    query: str,
    category: str | None = None,
    *,
    requested_family: QuantityFamily | None = None,
) -> bool:
    from service.routers import v2 as v2mod

    folded = _fold(display_name)
    term = _fold(query)
    if term == "deterdzent":
        folded = _DETERGENT_USES.sub("", folded)
    exclusions = _STAPLE_EXCLUSIONS.get(term, "").split()
    name_words = _words(folded)
    if set(name_words).intersection(exclusions):
        return False
    if term == "riza" and (
        _RICE_CHOCOLATE_NAME.search(folded) or _RICE_DERIVED_NAME.search(folded)
    ):
        return False
    if term == "caj" and _TEA_ACCOMPANIMENT_NAME.search(folded):
        return False
    category_exclusion = _CATEGORY_EXCLUSIONS.get(term)
    if category_exclusion is not None and category_exclusion.search(
        _fold(category or "")
    ):
        return False
    stems = _STEM_EXCLUSIONS.get(term, ())
    # A volume on a bare tea line explicitly asks for a beverage.
    if term == "caj" and requested_family is not QuantityFamily.VOLUME:
        stems += ("leden",)
    if any(word.startswith(stem) for stem in stems for word in name_words):
        return False
    return not v2mod._payload_accessory_demoted({"name": folded}, query)


# ---------------------------------------------------------------------------
# Formatting helpers (contract display strings)
# ---------------------------------------------------------------------------


def _fmt_decimal(value: Decimal, places: int) -> str:
    """Croatian decimal comma formatting ("1,43")."""
    q = Decimal(1).scaleb(-places)
    return f"{value.quantize(q, rounding=ROUND_HALF_UP):f}".replace(".", ",")


def _fmt_unit_price(unit_price: Decimal, family: QuantityFamily) -> str:
    return f"{_fmt_decimal(unit_price, 2)} €/{_FAMILY_LABEL[family]}"


def _fmt_pack(base_quantity: Decimal, family: QuantityFamily) -> str:
    """Pack display in the family's base unit ("2,4 l", "0,5 kg", "10 kom");
    trailing zeros trimmed."""
    text = _fmt_decimal(base_quantity, 3).rstrip("0").rstrip(",")
    return f"{text} {_FAMILY_LABEL[family]}"


# ---------------------------------------------------------------------------
# Store / price plumbing (reuses the v2 router helpers — read-only pool)
# ---------------------------------------------------------------------------


async def _resolve_stores(
    town_slug: str, town: dict[str, Any], radius_km: float | None
) -> list[dict[str, Any]]:
    """The town's stores, deduped by store_id — the same store_town query as
    GET /v2/basket/ (plus lat/lon for the split cap, as /v2/basket/plan/)."""
    from service.routers import v2 as v2mod

    if radius_km is not None:
        lat, lon = town.get("lat"), town.get("lon")
        if lat is None or lon is None:
            raise HTTPException(status_code=422, detail="Town has no coordinates")
        rows = await v2mod._v2db().fetch(
            """
            SELECT s.id AS store_id, c.id AS chain_id, c.code AS chain_code,
                   s.code AS store_code, s.address, s.lat, s.lon, s.city,
                   earth_distance(s.earth_point, ll_to_earth($2, $3)) AS distance_m
            FROM public.stores s
            JOIN public.chains c ON c.id = s.chain_id
            WHERE s.earth_point IS NOT NULL
              AND s.earth_point && earth_box(ll_to_earth($2, $3), $1)
              AND earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1
            ORDER BY c.code, s.code
            """,
            radius_km * 1000,
            float(lat),
            float(lon),
        )
        return [dict(row) for row in rows]

    rows = await v2mod._v2db().fetch(
        f"""
        WITH scope AS ({v2mod._TOWN_SETTLEMENTS_BY_SLUG})
        SELECT s.id AS store_id, c.id AS chain_id, c.code AS chain_code,
               s.code AS store_code,
               COALESCE(s.address, st.address) AS address, settlement.name AS city,
               COALESCE(st.lat, s.lat) AS lat, COALESCE(st.lon, s.lon) AS lon
        FROM cjena.store_town st
        JOIN cjena.towns settlement ON settlement.slug = st.town_slug
        JOIN public.chains c ON c.code = st.chain_code
        JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
        WHERE st.town_slug IN (SELECT slug FROM scope)
        ORDER BY c.code, s.code
        """,
        town_slug,
    )
    seen: dict[int, dict[str, Any]] = {}
    for r in rows:
        d = dict(r)
        seen.setdefault(d["store_id"], d)
    return list(seen.values())


def _display_name(product_id: int, cp_rows: list[dict[str, Any]]) -> str | None:
    """Deterministic display name: the minimum of the product's non-null
    chain_products names (the #218 finding-2 rule, as _build_products_response)."""
    names = [r["name"] for r in cp_rows if r["product_id"] == product_id and r["name"]]
    return min(names) if names else None


async def _chain_data_dates(chain_ids: list[int]) -> dict[int, str]:
    """#608 (GOAL F3): the chains' newest ACCEPTED price dates — ONE extra
    query per request keyed by the chain ids already in the request (no
    per-row round trips). Source: ``cjena.chain_latest_price`` (the
    importer-maintained O(1) summary, service/db/import.py). Probe failure ->
    {} — every line then publishes ``chain_data_date: null`` and staleness
    stays consumer-decidable, the same fail-soft pattern as the /health/info
    readiness probe (service/main.py:446-466): never fatal, never a fallback
    scan of public.prices."""
    from service.routers import v2 as v2mod

    if not chain_ids:
        return {}
    try:
        rows = await v2mod._v2db().fetch(
            "SELECT chain_id, latest_price FROM cjena.chain_latest_price "
            "WHERE chain_id = ANY($1::int[])",
            chain_ids,
        )
    except Exception:
        logger.warning("#608 chain_data_date probe failed", exc_info=True)
        return {}
    out: dict[int, str] = {}
    for row in rows:
        # `latest_price` is a `date` column today; normalize a future
        # timestamp the same way the /health probe does (service/main.py).
        d = row["latest_price"]
        if isinstance(d, dt.datetime):
            d = d.date()
        if isinstance(d, dt.date):
            out[row["chain_id"]] = d.isoformat()
    return out


# ---------------------------------------------------------------------------
# Per-line candidate evaluation
# ---------------------------------------------------------------------------


@dataclass
class _Candidate:
    """One eligible (product, price row) observation at one store."""

    store_id: int
    product_id: int
    ean: str | None
    name: str
    cp_id: int
    eff_price: Decimal
    unit_price: Decimal
    family: QuantityFamily
    pack_base: Decimal  # pack size in the family's base unit (implied)
    # GROCERY F2 (#581): the retail (per-pack) quantity and the N/1 case
    # count from the canonical pack pass. pack_base stays the case total for
    # unit_price/ranking/pack_count; retail_pack is what the response shows
    # as "pack" (a "6/1 370 g" case reports its 370 g retail pack).
    retail_pack: Decimal | None = None
    case_count: int = 1
    # crawler#311 (A1-BUCKETS#4): the observation date and strict-discount
    # flag of the winning price row. Carried per store from the winning row
    # (not read inside _evaluate_candidate: the group key omits price_date
    # while occurrences span stores, and the keyed-quote tests pin the
    # evaluator's field set). Missing metadata -> None / False (parent
    # DECISION on #311).
    price_date: dt.date | None = None
    is_special: bool = False
    # crawler#596: offer flags of the observation. ``conditional`` comes from
    # the winning row's special_sale_type (DECISION comment 7675017249) and
    # is refreshed per store in the winners loop like price_date/is_special;
    # ``wholesale_case`` is a listing property computed with the pack.
    conditional: bool = False
    wholesale_case: bool = False
    #: cr#579 (BASKET_FACTS): a packaged staple whose offer has no
    #: pack_for row — shown as unknown, cannot win a sized comparison.
    facts_no_pack: bool = False
    # crawler#608 (GOAL F3): payable-retail flags of the winning row —
    # loyalty/conditional name marker (the wholesale-case flag above is the
    # listing property). Strictly additive: ranking and totals are unchanged.
    loyalty_conditional: bool = False


def _requested_family(line: QueryLine) -> QuantityFamily | None:
    # Shorthand such as "jaja 10" counts eggs. Other unitless lines
    # (and explicit "pak" lines) count retail packs.
    if line.unit is None and _fold(line.query) == "jaja":
        return QuantityFamily.PIECE
    return line.family


def _is_produce_line(line: QueryLine) -> bool:
    """A bare produce noun in a basket line (issue #1689 rule 1)."""
    return line.unit is None and _fold(line.query) in PRODUCE_TERMS


def _pack_count(line: QueryLine, candidate: _Candidate) -> int:
    amount = line.amount * line.multiplier
    family = _requested_family(line)
    if family is None and _fold(line.query) in PRODUCE_TERMS:
        # #1689 rule 2: unitless produce counts its natural dimension —
        # weight-sold produce in kg/pieces, never in retail packs — using
        # the winner's canonical pack base, consistently for ranking,
        # suggestions and totals.
        family = candidate.family
    if family is not None:
        amount /= candidate.pack_base
    return math.ceil(amount)


@lru_cache(maxsize=4096)
def _pack(
    name: str,
    quantity: str | None,
    unit: str | None,
    chain_code: str | None,
    unit_price_missing_or_fallback: bool,
):
    return canonicalise_pack(
        name,
        quantity,
        unit,
        chain_code=chain_code,
        unit_price_missing_or_fallback=unit_price_missing_or_fallback,
    )


# Canonical-pack sources in which the pack count comes from a count in
# the listing NAME ("4/1", "2X55G") -- as opposed to a count derived
# from the feed quantity (source "quantity") or other evidence. Only
# these wholesale-chain rejections are eligible for the EAN rescue below.
_RESCUE_COUNT_SOURCES = frozenset({"case-marker", "name", "name+quantity"})


@dataclass(frozen=True)
class RetailEligibility:
    """#679. Check the latest observation, before ranking or closing a nearby gap.

    ``other_chain_evidence`` / ``ean_by_cp`` are populated ONLY for
    barcode (EAN) basket lines (see ``_ean_line_prices``):
    ``other_chain_evidence[ean] = (distinct_other_chain_count, median)``
    for that barcode's fresh prices at non-wholesale chains. Word lines
    and search build this class without them, so the Metro/Roto
    multipack rescue in ``decide`` never fires there.
    """

    as_of: dt.date
    listings: dict[int, dict[str, Any]] = field(default_factory=dict)
    packs: dict[int, OfferPack] = field(default_factory=dict)
    chain_by_id: dict[int, str] = field(default_factory=dict)
    chain_by_store: dict[int, str] = field(default_factory=dict)
    ean_by_cp: dict[int, str] = field(default_factory=dict)
    other_chain_evidence: dict[str, tuple[int, Decimal]] = field(default_factory=dict)

    def _is_rescue_candidate(
        self,
        cp_id: int,
        cp: dict[str, Any],
        row: dict[str, Any],
        chain: str | None,
        canonical: Any,
    ) -> bool:
        """Structural rescue shape only: a wholesale-chain name-count
        rejection, before any cross-chain evidence is consulted.

        Excludes every other wholesale route: stale rows, a
        ``wholesale_case`` flag on the row, reviewed wholesale marks,
        gastro/horeca and loyalty name markers, and counts derived from
        the feed quantity rather than from the name.
        """
        if chain not in _WHOLESALE_CHAINS:
            return False
        if (
            not canonical.wholesale_case
            or canonical.pack_count <= 1
            or canonical.source not in _RESCUE_COUNT_SOURCES
        ):
            return False
        if row.get("wholesale_case"):
            return False
        reviewed = self.packs.get(cp_id)
        if reviewed and reviewed.wholesale_case:
            return False
        observed = row.get("price_date")
        if observed is None or not 0 <= (self.as_of - observed).days <= 7:
            return False
        name = cp.get("name")
        return not (
            _WHOLESALE_NAME_RE.search(name or "")
            or has_loyalty_conditional_marker(name)
        )

    @staticmethod
    def _payable_price(row: dict[str, Any]) -> Decimal | None:
        """The price the basket will really charge for a row.

        A conditional sale charges the regular price, not the
        promotional effective price. An already-transformed quote
        carries the regular price as its effective price and no
        conditional marker, so both forms give the same answer.
        """
        if _is_conditional_sale(row.get("special_sale_type")):
            if row.get("special_price") is None:
                return None
            raw_price = row.get("regular_price")
        else:
            raw_price = row.get("eff_price")
        if raw_price is None:
            return None
        try:
            price = Decimal(str(raw_price))
        except (InvalidOperation, TypeError, ValueError):
            return None
        return price if price.is_finite() and price > 0 else None

    def _rescue_count_case(
        self,
        cp_id: int,
        cp: dict[str, Any],
        row: dict[str, Any],
        chain: str | None,
        canonical: Any,
    ) -> bool:
        """True when a wholesale-chain name-count rejection is an ordinary
        retail multipack: the barcode is sold by >=3 other (non-wholesale)
        chains and the final payable price lies in [median/2, 2*median]
        of their median.
        """
        if not self._is_rescue_candidate(cp_id, cp, row, chain, canonical):
            return False
        ean = self.ean_by_cp.get(cp_id) or cp.get("ean")
        evidence = self.other_chain_evidence.get(ean) if ean else None
        if not evidence:
            return False
        chain_count, median = evidence
        if chain_count < 3 or median is None or median <= 0:
            return False
        price = self._payable_price(row)
        if price is None:
            return False
        return median / 2 <= price <= median * 2

    @staticmethod
    def search_sql(offer: str, reviewed_wholesale: str = "NULL") -> str:
        r"""Check the latest positive quote before capping search candidates.

        Share the name and sale markers with quote(). PostgreSQL spells a
        word boundary \y. Only code-owned SQL expressions are interpolated.
        """
        wholesale = _WHOLESALE_NAME_RE.pattern.replace(r"\b", r"\y")
        loyalty = _LOYALTY_COND_RE.pattern.replace(r"\b", r"\y")
        merch = _CARD_MERCH_RE.pattern.replace(r"\b", r"\y")
        conditional = "|".join(map(re.escape, _LOYALTY_CONDITIONAL_TOKENS))
        return f"""
          AND NOT COALESCE({reviewed_wholesale}, regexp_like(lower(cp.name), '{wholesale}'))
          AND NOT (regexp_like(lower(immutable_unaccent(cp.name)), '{loyalty}')
                   AND NOT regexp_like(lower(immutable_unaccent(cp.name)), '{merch}'))
          AND ({offer}.special_sale_type IS NULL
               OR ({offer}.special_price IS NOT NULL AND {offer}.regular_price > 0)
               OR NOT regexp_like(lower(immutable_unaccent({offer}.special_sale_type)), '{conditional}'))
        """

    def pack(
        self, cp: dict[str, Any], row: dict[str, Any], chain: str | None
    ) -> tuple[QuantityFamily, Decimal, bool] | None:
        if row.get("_unit_price_unproven"):
            return None
        reviewed = self.packs.get(row["chain_product_id"])
        if reviewed:
            from service.routers.v2 import _reviewed_pack_inputs

            inputs = _reviewed_pack_inputs(reviewed, cp)
            if inputs:
                size, unit = inputs
                if normalized := _normalise_unit(unit):
                    return normalized[0], Decimal(size), reviewed.wholesale_case
        pack = _offer_pack(cp.get("name") or "", cp, row, chain)
        if reviewed and pack:
            return pack[0], pack[1], reviewed.wholesale_case
        if pack and pack[2]:
            # A rescued multipack is treated as retail, so the chosen
            # payload's wholesale_case must not re-flag it.
            canonical = _pack(
                cp.get("name") or "",
                cp.get("quantity"),
                cp.get("unit"),
                chain,
                chain == "pivac" and is_missing_or_fallback_unit_price(row),
            )
            if self._rescue_count_case(
                row["chain_product_id"], cp, row, chain, canonical
            ):
                return pack[0], pack[1], False
        return pack

    def __call__(self, row: dict[str, Any]) -> bool:
        return self.quote(row) is not None

    def quotes(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [quote for row in rows if (quote := self.quote(row)) is not None]

    def quote(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """Return the payable quote without changing the source observation."""
        return self.decide(row)[0]

    def label(self, row: dict[str, Any]) -> str:
        """#679 AC2: the rejection reason of an ineligible row (stale,
        wholesale or conditional), read from the one decider."""
        return self.decide(row)[1] or "stale"

    def decide(
        self, row: dict[str, Any]
    ) -> tuple[dict[str, Any], None] | tuple[None, str]:
        """The single eligibility rule: (quote, None) or (None, reason)."""
        from service.routers.v2 import _per_piece_evidence, _reviewed_pack_inputs

        observed = row.get("price_date")
        if (
            observed is None
            or not 0 <= (self.as_of - observed).days <= 7
            or row.get("eff_price") is None
            or row["eff_price"] <= 0
        ):
            return None, "stale"
        if row.get("wholesale_case"):
            return None, "wholesale"
        cp_id = row["chain_product_id"]
        reviewed = self.packs.get(cp_id)
        if reviewed and reviewed.wholesale_case:
            return None, "wholesale"
        cp = self.listings.get(cp_id)
        if cp is None and self.listings:
            return None, "wholesale"
        cp = cp or {}
        # #680: only a USABLE reviewed row (size resolvable, unit resolvable)
        # is reviewed retail evidence; an unusable active row must not
        # suppress the wholesale name/canonical checks below.
        reviewed_inputs = _reviewed_pack_inputs(reviewed, cp) if reviewed else None
        if not is_payable_retail(
            cp.get("name"),
            cp.get("wholesale_case", False),
            True,
            reviewed=reviewed_inputs is not None,
        ):
            return None, "wholesale"
        chain = self.chain_by_store.get(row["store_id"]) or self.chain_by_id.get(
            cp.get("chain_id", -1)
        )
        size = None
        if not reviewed_inputs and cp:
            canonical = _pack(
                cp.get("name") or "",
                cp.get("quantity"),
                cp.get("unit"),
                chain,
                chain == "pivac" and is_missing_or_fallback_unit_price(row),
            )
            if canonical.wholesale_case and not self._rescue_count_case(
                cp_id, cp, row, chain, canonical
            ):
                return None, "wholesale"
            size = canonical.size
        if not _is_conditional_sale(row.get("special_sale_type")):
            return row, None
        # A conditional-only quote has no independently payable price.
        regular = row.get("regular_price")
        if row.get("special_price") is None or regular is None or regular <= 0:
            return None, "conditional"
        # A pack count alone cannot prove the price covers the whole pack.
        # Check the supplier's rate before removing the promotion fields.
        unit_price = None
        # Do not infer the size from the very rate being checked.
        reviewed_size = None
        if reviewed_inputs:
            size = reviewed_size = Decimal(reviewed_inputs[0])
        if reviewed_size == 1:
            # A reviewed one-unit pack is its own unit: price / 1 needs no
            # independent supplier rate.
            unit_price = Decimal(str(regular))
        elif size and _per_piece_evidence([row])[0]:
            rate = Decimal(str(row["unit_price"]))
            if any(
                (Decimal(str(price)) / size).quantize(_PRICE_QUANT, ROUND_HALF_UP)
                == rate
                for price in (row["eff_price"], regular)
            ):
                unit_price = Decimal(str(regular)) / size
        quote = dict(
            row,
            eff_price=regular,
            special_price=None,
            special_sale_type=None,
            unit_price=unit_price,
            _unit_price_unproven=unit_price is None,
        )
        return quote, None


def _offer_pack(
    name: str, cp: dict[str, Any], row: dict[str, Any], chain_code: str | None
) -> tuple[QuantityFamily, Decimal, bool] | None:
    """(family, pack size in base unit, wholesale_case) or None."""
    canonical = _pack(
        name,
        cp.get("quantity"),
        cp.get("unit"),
        chain_code,
        chain_code == "pivac" and is_missing_or_fallback_unit_price(row),
    )
    if canonical.family is not None and canonical.size is not None:
        return canonical.family, canonical.size, canonical.wholesale_case
    from service.routers import v2 as v2mod

    quantity = _parse_quantity(cp.get("quantity") or "")
    unit = _normalise_unit(cp.get("unit"))
    # Some retailers publish a one-unit reference quantity alongside a
    # per-piece sales unit (Stridon milk: 1 L / kom). Use the existing
    # cross-unit evidence check before trusting an exactly implied pack size.
    if unit is not None and unit[0] is QuantityFamily.PIECE:
        basis = v2mod._unit_price_base_unit(
            [row], {row["chain_product_id"]: cp}, cp.get("quantity"), "kom"
        )
        if basis is not None:
            family = v2mod._PUBLISHED_FAMILY[basis]
            price = Decimal(str(row["eff_price"]))
            rate = Decimal(str(row["unit_price"]))
            implied = price / rate
            size = implied.quantize(Decimal("0.001"))
            if size > 0 and size * rate == price:
                return family, size, False
    if quantity is None or unit is None:
        return None
    value, suffix = quantity
    family, scale = _normalise_unit(suffix) or unit
    size = value * scale
    if size <= 0 or (family is QuantityFamily.PIECE and size % 1):
        return None
    return family, size, False


def _evaluate_candidate(
    row: dict[str, Any],
    eligible: RetailEligibility,
    product_by_id: dict[int, dict[str, Any]],
    family_filter: QuantityFamily | None,
    chain_code: str | None,
) -> _Candidate | None:
    """Price a matched retailer listing in its canonical pack dimension."""
    cp = eligible.listings.get(row["chain_product_id"])
    if cp is None:
        return None
    product = product_by_id.get(cp["product_id"])
    if product is None:
        return None
    eff = row.get("eff_price")
    if eff is None:
        return None
    price = Decimal(str(eff))
    if price <= 0:
        return None
    name = cp["name"]
    pack = eligible.pack(cp, row, chain_code)
    if pack is None:
        return None
    family, pack_base, wholesale_case = pack
    if pack_base <= 0:
        return None
    # GROCERY F2 (#581): carry the retail (per-pack) quantity and the N/1
    # case count from the canonical pass for the response "pack" display.
    if reviewed := eligible.packs.get(cp["id"]):
        retail_pack = (
            Decimal(str(reviewed.inner_qty)) if reviewed.inner_qty else pack_base
        )
        case_count = reviewed.pack_count or 1
    else:
        canonical = _pack(
            name,
            cp.get("quantity"),
            cp.get("unit"),
            chain_code,
            chain_code == "pivac" and is_missing_or_fallback_unit_price(row),
        )
        retail_pack = canonical.inner_quantity if canonical.inner_quantity else None
        case_count = canonical.pack_count if canonical.pack_count else 1
    if family is QuantityFamily.PIECE and pack_base > 1:
        quantity = _parse_quantity(cp.get("quantity") or "")
        if quantity and Decimal(0) < quantity[0] < Decimal(1):
            # Retailers publish both piece and multipack prices under pack-
            # sized names. A fractional quantity does not prove a pack price.
            return None
    if family_filter is not None and family != family_filter:
        return None
    unit_price = price / pack_base
    return _Candidate(
        store_id=row["store_id"],
        product_id=cp["product_id"],
        ean=product.get("ean"),
        name=name,
        cp_id=cp["id"],
        eff_price=price,
        unit_price=unit_price,
        family=family,
        pack_base=pack_base,
        # GROCERY F2 (#581): canonical retail pack + case count.
        retail_pack=retail_pack,
        case_count=case_count,
        # crawler#596: offer flags of this observation. ``conditional`` is
        # refreshed from the winning row per store in the winners loop.
        conditional=_is_conditional_sale(row.get("special_sale_type")),
        wholesale_case=wholesale_case,
        # crawler#608: loyalty/conditional name marker (additive).
        loyalty_conditional=has_loyalty_conditional_marker(name),
    )


async def _line_listing_data(
    line: QueryLine,
    store_ids: list[int],
    chain_ids: list[int],
    today: dt.date,
    want_lemmas: bool = False,
) -> dict[str, Any] | None:
    """Match + listing + price reads for one query line (cr#579 split: the
    bulk facts reads happen once per request between this and the evaluation).
    """
    from service.routers import v2 as v2mod

    rules = listing_rules(line.query, basket=True)
    # Use an indexed name anchor, then check the retailer's own description.
    anchors = []
    matches_all = []
    if rules.required_name:
        required = rules.required_name.replace(r"\b", r"\y")
        anchors.append(rf"\y{rules.anchor}\y" if rules.anchor else required)
        matches_all.append(required)
    else:
        for name in _query_names(line.query):
            words = _words(name)
            anchor = max(words, key=len, default="")
            if len(anchor) < 3:
                continue
            anchors.append(r"\m" + anchor + r"\M")
            matches_all.append(
                "^" + "".join(r"(?=.*\m" + word + r"\M)" for word in words)
            )
    if not store_ids or not anchors:
        return None
    db = v2mod._v2db()
    matched = await v2mod._search_matched_product_ids(
        line.query,
        MAX_LINE_MATCHES,
        chain_ids,
        False,
        store_ids=store_ids,
        price_date=today,
        basket_patterns=("|".join(anchors), "|".join(matches_all)),
    )
    fuzzy_only = not matched
    if fuzzy_only:
        if rules.required_name:
            # #1689 rule 4: an eligible, locally priced exact produce match
            # must still enter winner selection when the anchored exact scan
            # came up empty — relaxed and fuzzy matches are scanned below and
            # fresh-name validation (rules.accepts, applied to every candidate)
            # guards the promotion.
            matched = await v2mod._search_matched_product_ids(
                line.query, 12, chain_ids, False, store_ids=store_ids, price_date=today
            )
            if not matched:
                matched = await v2mod._search_matched_product_ids(
                    line.query,
                    12,
                    chain_ids,
                    True,
                    store_ids=store_ids,
                    price_date=today,
                )
        else:
            # Relaxed text and fuzzy matches are suggestions only.
            matched = await v2mod._search_matched_product_ids(
                line.query, 12, chain_ids, False, store_ids=store_ids, price_date=today
            )
            if not matched:
                matched = await v2mod._search_matched_product_ids(
                    line.query,
                    12,
                    chain_ids,
                    True,
                    store_ids=store_ids,
                    price_date=today,
                )
        if not matched:
            return None

    ids = [pid for pid, _ in matched]
    product_rows = await db.fetch(
        "SELECT id, ean FROM public.products WHERE id = ANY($1::int[])",
        ids,
        set_config=[("statement_timeout", _BASKET_LINES_STATEMENT_TIMEOUT_MS)],
    )
    product_by_id = {r["id"]: dict(r) for r in product_rows}
    cp_rows = await db.fetch(
        """
        SELECT id, product_id, code, name, category, unit, quantity
        FROM public.chain_products
        WHERE product_id = ANY($1::int[])
          AND ($2::int[] IS NULL OR chain_id = ANY($2::int[]))
        """,
        ids,
        chain_ids,
        set_config=[("statement_timeout", _BASKET_LINES_STATEMENT_TIMEOUT_MS)],
    )
    requested_family = _requested_family(line)
    # An abbreviated listing can omit the chocolate marker entirely. Use
    # explicit sibling evidence only under the same globally scoped product.
    chocolate_ids = (
        {
            row["product_id"]
            for row in cp_rows
            if _RICE_CHOCOLATE_NAME.search(_fold(row["name"] or ""))
            and global_ean_key(product_by_id.get(row["product_id"], {}).get("ean"))
        }
        if _fold(line.query) == "riza"
        else set()
    )
    cp_by_id = {
        row["id"]: dict(row)
        for row in cp_rows
        if row["name"]
        and row["product_id"] not in chocolate_ids
        and rules.accepts(row["name"], row.get("category"))
        and (
            rules.required_name
            or fuzzy_only
            or _passes_word_whitelist(row["name"], line.query)
        )
        and _passes_accessory_guard(
            row["name"],
            line.query,
            row.get("category"),
            requested_family=requested_family,
        )
    }
    price_rows = await v2mod._latest_prices(list(cp_by_id), today, store_ids)
    lemmas_by_cp: dict[int, set[str]] = {}
    if want_lemmas:
        lemma_rows = await db.fetch(
            "SELECT chain_product_id, lemma FROM public.product_name_lemmas "
            "WHERE chain_product_id = ANY($1::int[])",
            list(cp_by_id),
            set_config=[("statement_timeout", _BASKET_LINES_STATEMENT_TIMEOUT_MS)],
        )
        for r in lemma_rows:
            lemmas_by_cp.setdefault(int(r["chain_product_id"]), set()).add(
                _fold(r["lemma"])
            )
    return {
        "rules": rules,
        "fuzzy_only": fuzzy_only,
        "product_by_id": product_by_id,
        "cp_by_id": cp_by_id,
        "price_rows": price_rows,
        "as_of": today,
        "matched_scores": dict(matched),
        "lemmas_by_cp": lemmas_by_cp,
    }


def _facts_enabled() -> bool:
    """BASKET_FACTS=1 opt-in (cr#579). Default OFF keeps today's response
    byte-for-byte — the rollback guarantee for the facts path."""
    return os.environ.get("BASKET_FACTS", "") == "1"


_FAMILY_OF_LEAF_UNIT = {
    "kg": QuantityFamily.MASS,
    "l": QuantityFamily.VOLUME,
    "kom": QuantityFamily.PIECE,
}


@dataclass(frozen=True)
class _FactsContext:
    """The opt-in request-scoped product facts and query rules (cr#579).

    ``expected[line.index]`` is the unit-rule expectation ``(family, base)``:
    a bare amount means N x the leaf's default unit (base 1); an explicit
    amount means N x the requested unit. ``None`` = no unit rule for the
    line (no query intent, or no leaf default unit).
    """

    facts_by_pid: dict[int, ProductFacts]
    query_lemmas: dict[str, list[str]]
    expected: dict[int, tuple[QuantityFamily, Decimal] | None]


def _facts_expected_base(
    line: QueryLine, facts_by_pid: dict[int, ProductFacts]
) -> tuple[QuantityFamily, Decimal] | None:
    intent = resolve_query(line.query)
    if intent is None:
        return None
    leaf_ids = intent.get("leaf_ids") or []
    if line.unit is None:
        # Bare N: N x the leaf default unit; the first intent leaf with a
        # known default unit decides (produce kg, eggs kom, milk packs 1 l).
        for leaf in leaf_ids:
            family = _FAMILY_OF_LEAF_UNIT.get(leaf_default_unit(leaf))
            if family is not None:
                return family, Decimal(1)
        return None
    # Explicit size: the requested dimension; incompatible offers are
    # excluded per store below (an explicit litre line cannot buy kg
    # cucumbers).
    if line.family is None:
        return None
    base = line.amount * line.multiplier
    return line.family, base


async def _bulk_facts_context(
    query_lines: list[QueryLine],
    data_by_key: dict[tuple[Any, ...], dict[str, Any]],
    db: Any,
) -> _FactsContext:
    """ONE facts_for + ONE lemma-lookup read per request."""
    pids: set[int] = set()
    for data in data_by_key.values():
        for cp in data["cp_by_id"].values():
            pids.add(int(cp["product_id"]))
    fact_rows = await facts_for(sorted(pids)) if pids else []
    try:
        lemma_map = await _lemma_lookup.ensure_loaded(db)
    except Exception:
        lemma_map = {}
    query_lemmas: dict[str, list[str]] = {}
    for line in query_lines:
        folded = _fold(line.query)
        if folded in lemma_map:
            query_lemmas[folded] = lemma_map[folded]
        elif line.query.lower() in lemma_map:
            query_lemmas[line.query.lower()] = lemma_map[line.query.lower()]
    return _FactsContext(
        facts_by_pid={f.product_id: f for f in fact_rows if f is not None},
        query_lemmas=query_lemmas,
        expected={line.index: _facts_expected_base(line, {}) for line in query_lines},
    )


def _facts_eligible_cp_ids(
    line: QueryLine,
    cp_by_id: dict[int, dict[str, Any]],
    lemmas_by_cp: dict[int, set[str]],
    ctx: _FactsContext,
) -> dict[int, dict[str, Any]]:
    """Ruling 3: a candidate is eligible iff the facts intent leaf matches
    the query leaf AND the query lemma appears in the listing's
    product_name_lemmas ("tikvice" cannot buy cucumbers). Facts unknown for
    a product -> unknown never wins: the line keeps today's text ranking."""
    intent = resolve_query(line.query)
    keep: dict[int, dict[str, Any]] = {}
    if intent is None:
        return dict(cp_by_id)
    leaf_ids = set(intent.get("leaf_ids") or [])
    q_lemmas = set(ctx.query_lemmas.get(_fold(line.query)) or [])
    for cp_id, cp in cp_by_id.items():
        facts = ctx.facts_by_pid.get(int(cp["product_id"]))
        if facts is None:
            keep[cp_id] = cp
            continue
        if facts.leaf_id not in leaf_ids:
            continue
        if q_lemmas and not (q_lemmas & lemmas_by_cp.get(cp_id, set())):
            continue
        keep[cp_id] = cp
    return keep


async def _query_line_candidates(
    line: QueryLine,
    store_ids: list[int],
    chain_ids: list[int],
    today: dt.date,
    chain_by_store: dict[int, str],
) -> tuple[dict[int, _Candidate], list[dict[str, Any]], dict[int, dict[str, Any]]]:
    """Fetch + evaluate one query line (cr#579 split kept as one call)."""
    from service.routers import v2 as v2mod

    data = await _line_listing_data(line, store_ids, chain_ids, today)
    if data is None:
        return {}, [], {}
    packs_by_cp = await v2mod._reviewed_packs(sorted(data["cp_by_id"]))
    return _evaluate_line_candidates(line, packs_by_cp, chain_by_store, data)


def _evaluate_line_candidates(
    line: QueryLine,
    packs_by_cp: dict[int, OfferPack],
    chain_by_store: dict[int, str],
    data: dict[str, Any],
) -> tuple[
    dict[int, _Candidate],
    list[dict[str, Any]],
    dict[int, dict[str, Any]],
]:
    """Evaluate one query line's listing data into per-store winners.

    Third element: #696/#608 additive-only — the cheapest ineligible
    observation per store, as one labelled sibling entry."""
    rules = data["rules"]
    fuzzy_only = data["fuzzy_only"]
    product_by_id = data["product_by_id"]
    cp_by_id = data["cp_by_id"]
    price_rows = data["price_rows"]
    facts_ctx: _FactsContext | None = data.get("facts_ctx")
    if facts_ctx is not None:
        # Ruling 3 eligibility: intent-leaf match + query lemma in the
        # listing's product_name_lemmas; unknown facts keep today's ranking.
        cp_by_id = _facts_eligible_cp_ids(
            line, cp_by_id, data["lemmas_by_cp"], facts_ctx
        )
        if not cp_by_id:
            return {}, [], {}
    scores = data["matched_scores"]
    requested_family = _requested_family(line)
    # Dry tea may be listed by weight or by count. For unitless tea lines,
    # compare the retail pack prices in either family and keep drinks out.
    plain_dry_tea = _fold(line.query) == "caj" and requested_family is None
    staple_family = (
        QuantityFamily.VOLUME
        if rules.anchor
        else _STAPLE_FAMILIES.get(_fold(line.query))
    )
    family = requested_family or staple_family
    # Eligibility belongs to the individual observation. Equal-price
    # quotes grouped below can have different dates and sale conditions.
    eligible = RetailEligibility(
        data["as_of"],
        cp_by_id,
        packs_by_cp,
        chain_by_store=chain_by_store,
    )
    groups: dict[tuple[Any, ...], tuple[_Candidate | None, list[tuple[int, int]]]] = {}
    quotes: list[dict[str, Any]] = []
    rejected: list[tuple[dict[str, Any], str]] = []
    for row in price_rows:
        quote, reason = eligible.decide(row)
        if quote is None:
            # decide() always pairs a None quote with a literal reason; the
            # `or` only satisfies ty's union-tuple narrowing.
            rejected.append((row, reason or "stale"))
        else:
            if quote.get("_unit_price_unproven"):
                # #680: an unproven conditional quote never wins; keep it
                # listed as a labelled sibling.
                rejected.append((row, "conditional"))
            quotes.append(quote)
    price_rows = quotes
    # #696/#608 additive-only: an ineligible observation never wins, but it
    # stays LISTED — one labelled sibling per store, the cheapest losing row
    # wins, mirroring the search-side ineligible siblings (v2 AC2).
    best_rejected: dict[int, tuple[dict[str, Any], str]] = {}
    for row, reason in rejected:
        sid = row["store_id"]
        cid = row["chain_product_id"]
        rank = (row.get("eff_price") or 0, cid)
        current = best_rejected.get(sid)
        if current is None or rank < (
            current[0].get("eff_price") or 0,
            current[0]["chain_product_id"],
        ):
            best_rejected[sid] = (row, reason)
    ineligible_by_store: dict[int, dict[str, Any]] = {
        sid: {
            "eligibility": reason,
            "min_price": (
                float(row["eff_price"]) if row.get("eff_price") is not None else None
            ),
            "price_date": (
                row["price_date"].isoformat() if row.get("price_date") else None
            ),
            "store_id": sid,
            "chain_product_id": row["chain_product_id"],
            "name": (
                cp_by_id.get(row["chain_product_id"])
                or data["cp_by_id"].get(row["chain_product_id"])
                or {}
            ).get("name"),
            # #680: price rows never carry a wholesale_case key; the sibling's
            # wholesale flag is the rejection itself.
            "wholesale_case": reason == "wholesale",
        }
        for sid, (row, reason) in best_rejected.items()
    }
    for ordinal, row in enumerate(price_rows):
        store_id = row["store_id"]
        chain = chain_by_store.get(store_id)
        if fuzzy_only:
            key = (ordinal,)
        else:
            quote = (
                row.get("eff_price"),
                row.get("regular_price"),
                row.get("special_price"),
                row.get("unit_price"),
                row.get("_unit_price_unproven", False),
            )
            # Preserve the input types and precision used by pack inference.
            key = (
                row["chain_product_id"],
                chain,
                *((type(value), str(value)) for value in quote),
            )
        if key not in groups:
            candidate = _evaluate_candidate(row, eligible, product_by_id, family, chain)
            if candidate is not None and facts_ctx is not None:
                # Ruling 2: a packaged staple answers with the store's
                # modal pack via pack_for; a listing whose weight is
                # unknown (no pack_for row) is shown but cannot win.
                candidate.facts_no_pack = (
                    candidate.product_id in facts_ctx.facts_by_pid
                    and candidate.cp_id not in packs_by_cp
                )
            groups[key] = (candidate, [])
        candidate, occurrences = groups[key]
        if candidate is not None:
            occurrences.append((ordinal, store_id))
    comparable = [
        (cand, occurrences)
        for cand, occurrences in groups.values()
        if cand is not None
        and (not plain_dry_tea or cand.family is not QuantityFamily.VOLUME)
    ]
    if not comparable:
        return {}, [], ineligible_by_store
    head_ranks = {
        cp_id: rules.head_rank(cp["name"], cp.get("category"))
        for cp_id, cp in cp_by_id.items()
    }
    if requested_family is None:
        bounds = _RETAIL_PACKS.get(_fold(line.query))
        if bounds is not None:
            comparable = [
                (cand, occurrences)
                for cand, occurrences in comparable
                if bounds[0] <= cand.pack_base <= bounds[1]
            ]
    produce_line = _fold(line.query) in PRODUCE_TERMS
    if produce_line and requested_family is None and family is None and comparable:
        # #1689 rule 2: unitless produce takes the eligible offers' natural
        # dimension per store — weight-sold produce counts kg (pieces only
        # where the store sells per piece), preferring weight when both exist.
        present = {cand.family for cand, _ in comparable}
        if QuantityFamily.MASS in present:
            family = QuantityFamily.MASS
        elif QuantityFamily.PIECE in present:
            family = QuantityFamily.PIECE
    if family is None and comparable and not plain_dry_tea:
        coverage: dict[QuantityFamily, set[int]] = {}
        for cand, occurrences in comparable:
            coverage.setdefault(cand.family, set()).update(
                store_id for _, store_id in occurrences
            )
        family = max(
            comparable,
            key=lambda group: (
                len(coverage[group[0].family]),
                -head_ranks[group[0].cp_id],
                scores[group[0].product_id],
                -group[0].cp_id,
            ),
        )[0].family
    priced = [
        (cand, occurrences, _pack_count(line, cand))
        for cand, occurrences in comparable
        if plain_dry_tea or cand.family == family
    ]
    if facts_ctx is not None:
        expected = facts_ctx.expected.get(line.index)
        if expected is not None:
            exp_family, exp_base = expected
            # Ruling 2: bare N = N x leaf default unit (only the leaf's
            # natural pack dimension answers); an explicit size must be
            # compatible — a pack larger than the requested amount, or of
            # another dimension, excludes the offer from this line.
            priced = [
                (cand, occurrences, count)
                for cand, occurrences, count in priced
                if cand.family is exp_family
                and (
                    cand.pack_base == exp_base
                    if line.unit is None
                    else cand.pack_base <= exp_base
                )
            ]
        if not priced:
            return {}, [], ineligible_by_store
    # #1689 rule 5: a brand-only line with no size (čokolino, nutella,
    # cedevita) ranks the store's MODAL normalized pack size — counted as
    # distinct available listings per size — above the cheapest pack; ties
    # break by the existing ranking. Explicit size/count lines and staples
    # with a natural dimension keep their existing semantics.
    brand_only = (
        line.unit is None
        and not produce_line
        and not plain_dry_tea
        and _fold(line.query) not in _STAPLE_FAMILIES
        and _fold(line.query) not in _RETAIL_PACKS
    )
    modal_sizes: dict[int, set[Decimal]] = {}
    if brand_only and priced:
        per_store: dict[int, dict[Decimal, set[int]]] = {}
        for cand, occurrences, _ in priced:
            for _, store_id in occurrences:
                sizes = per_store.setdefault(store_id, {})
                sizes.setdefault(cand.pack_base, set()).add(cand.cp_id)
        for store_id, sizes in per_store.items():
            top = max(len(v) for v in sizes.values())
            modal_sizes[store_id] = {s for s, v in sizes.items() if len(v) == top}
    best: dict[int, _Candidate] = {}
    winners_allowed = not fuzzy_only or (produce_line and rules.required_name)
    if winners_allowed:
        winners: dict[int, tuple[tuple[int | Decimal, ...], int, _Candidate]] = {}
        for cand, occurrences, count in priced:
            if facts_ctx is not None and cand.facts_no_pack:
                continue
            for ordinal, store_id in occurrences:
                # crawler#595: rank each occurrence with its OWN store's modal
                # sizes. The old code read a stale store_id left over from the
                # price-row grouping loop, so a quote group's modal preference
                # depended on whichever store owned the last price row.
                rank: tuple[Any, ...] = (
                    (0 if cand.pack_base in modal_sizes.get(store_id, ()) else 1)
                    if brand_only
                    else 0,
                    head_ranks[cand.cp_id],
                    count * cand.eff_price,
                    cand.unit_price,
                    cand.cp_id,
                )
                incumbent = winners.get(store_id)
                # The original stable sort breaks equal ranks by input order,
                # even when rows for different quote groups were interleaved.
                if incumbent is None or (rank, ordinal) < incumbent[:2]:
                    winners[store_id] = (rank, ordinal, cand)
        for store_id, (_, ordinal, cand) in sorted(
            winners.items(), key=lambda item: item[1][:2]
        ):
            # crawler#311: carry the winning row's observation date and
            # strict-discount flag per store. The group key omits
            # price_date while occurrences span stores, so the meta must
            # come from the winning row (ordinal), not the shared
            # candidate. Missing metadata -> null / false (DECISION #311).
            row = price_rows[ordinal]
            special = row.get("special_price")
            regular = row.get("regular_price")
            best[store_id] = replace(
                cand,
                store_id=store_id,
                price_date=row.get("price_date"),
                is_special=(
                    special is not None and regular is not None and special < regular
                ),
                conditional=_is_conditional_sale(row.get("special_sale_type")),
            )
    suggestions: dict[str, dict[str, Any]] = {}
    for cand, _, count in sorted(
        priced,
        key=lambda group: (
            head_ranks[group[0].cp_id],
            -scores[group[0].product_id],
            group[0].cp_id,
        ),
    ):
        if cand.ean and cand.ean not in suggestions:
            suggestions[cand.ean] = {
                "ean": cand.ean,
                "name": cand.name,
                "pack": _fmt_pack(cand.retail_pack or cand.pack_base, cand.family),
                "pack_quantity": float(cand.retail_pack or cand.pack_base),
                "pack_count": count,
                "unit": _FAMILY_LABEL[cand.family],
                # crawler#596: the suggestion carries the same listing
                # identity and effective price as a chosen offer.
                "store_id": cand.store_id,
                "chain_product_id": cand.cp_id,
                "price": float(cand.eff_price),
                "conditional": cand.conditional,
                "wholesale_case": cand.wholesale_case,
            }
            if len(suggestions) == MAX_SUGGESTIONS:
                break
    return best, list(suggestions.values()), ineligible_by_store


async def _other_chain_evidence_for_eans(
    eans: list[str], today: dt.date
) -> dict[str, tuple[int, Decimal]]:
    """ONE request-level query for every distinct EAN line (never per
    line): fresh (<=7 days, available, positive) current prices of each
    requested barcode at non-wholesale chains, bound parameters only.
    PostgreSQL aggregates -- median per (barcode, chain), then count
    and median of those per barcode -- so at most ONE row per barcode
    comes back, with the median as Decimal (even counts are the mean
    of the middle two, via ``percentile_cont(0.5)``). Wholesale chains
    never count as "other" chains; barcodes with fewer than 3 other
    chains are omitted. Cost: at most one fetch per request, only for
    barcodes with a rescue candidate in the rows already read, with
    its own 800 ms statement timeout inside the existing per-request
    read budget. Failure -> ``{}`` (rescue simply stays off, exactly
    as before) with one warning, never fatal -- except a cancelled
    request, which passes through and lets the request's own budget
    keep its timeout behaviour.
    """
    if not eans:
        return {}
    from service.routers import v2 as v2mod

    try:
        rows = await v2mod._v2db().fetch(
            """
            WITH per_chain AS (
                SELECT p.ean,
                       percentile_cont(0.5) WITHIN GROUP
                           (ORDER BY csp.eff_price)::numeric(18, 6) AS chain_median
                FROM public.products p
                JOIN public.chain_products cp ON cp.product_id = p.id
                JOIN public.chains c ON c.id = cp.chain_id
                JOIN cjena.current_store_prices csp
                  ON csp.chain_product_id = cp.id
                WHERE p.ean = ANY($1::text[])
                  AND c.code <> ALL($3::text[])
                  AND csp.price_date BETWEEN $2::date - INTERVAL '7 days'
                                         AND $2::date
                  AND csp.eff_price > 0
                  AND csp.available IS DISTINCT FROM FALSE
                GROUP BY p.ean, c.code
            )
            SELECT ean, count(*)::integer AS chain_count,
                   percentile_cont(0.5) WITHIN GROUP
                       (ORDER BY chain_median)::numeric(18, 6) AS median
            FROM per_chain
            GROUP BY ean
            HAVING count(*) >= 3
            """,
            list(dict.fromkeys(eans)),
            today,
            sorted(_WHOLESALE_CHAINS),
            set_config=[
                ("statement_timeout", _OTHER_CHAIN_EVIDENCE_STATEMENT_TIMEOUT_MS)
            ],
        )
        out: dict[str, tuple[int, Decimal]] = {}
        for row in rows:
            d = dict(row)
            median = d["median"]
            if not isinstance(median, Decimal):
                median = Decimal(str(median))
            out[str(d["ean"])] = (int(d["chain_count"]), median)
        return out
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("cross-chain median probe failed", exc_info=True)
        return {}


@dataclass
class _EanLineFetch:
    line: EanLine
    store_ids: list[int]
    today: dt.date
    chain_by_store: dict[int, str]
    product: dict[str, Any] | None
    cp_rows: list[dict[str, Any]]
    price_rows: list[dict[str, Any]]
    packs: dict[int, OfferPack]


async def _fetch_ean_line_data(
    line: EanLine,
    store_ids: list[int],
    today: dt.date,
    chain_by_store: dict[int, str],
) -> _EanLineFetch:
    """Read every row an exact EAN line needs, without deciding."""
    from service.routers import v2 as v2mod

    if not store_ids:
        return _EanLineFetch(line, store_ids, today, chain_by_store, None, [], [], {})
    db = v2mod._v2db()
    prod_rows = await db.fetch(
        "SELECT id, ean, brand, name, quantity, unit FROM public.products "
        "WHERE ean = ANY($1::text[])",
        [line.ean],
        set_config=[("statement_timeout", _BASKET_LINES_STATEMENT_TIMEOUT_MS)],
    )
    if not prod_rows:
        return _EanLineFetch(line, store_ids, today, chain_by_store, None, [], [], {})
    product = dict(prod_rows[0])
    cp_rows = await db.fetch(
        """
        SELECT id, chain_id, product_id, code, name, brand, category, unit, quantity
        FROM public.chain_products
        WHERE product_id = ANY($1::int[])
        """,
        [product["id"]],
        set_config=[("statement_timeout", _BASKET_LINES_STATEMENT_TIMEOUT_MS)],
    )
    cp_rows = [dict(r) for r in cp_rows]
    if not cp_rows:
        return _EanLineFetch(
            line, store_ids, today, chain_by_store, product, [], [], {}
        )
    price_rows = await v2mod._latest_prices(
        [r["id"] for r in cp_rows], today, store_ids
    )
    packs = await v2mod._reviewed_packs(sorted(r["id"] for r in cp_rows))
    return _EanLineFetch(
        line, store_ids, today, chain_by_store, product, cp_rows, price_rows, packs
    )


def _ean_line_prices_from_data(
    data: _EanLineFetch,
    other_chain_evidence: dict[str, tuple[int, Decimal]] | None = None,
) -> tuple[dict[int, dict[str, Any]], bool, RetailEligibility]:
    """Decide one exact EAN line from rows already read."""
    from service.routers import v2 as v2mod

    line = data.line
    store_ids = data.store_ids
    today = data.today
    chain_by_store = data.chain_by_store
    out: dict[int, dict[str, Any]] = {
        sid: {"chosen": None, "price": None} for sid in store_ids
    }
    if not store_ids or data.product is None:
        return out, False, RetailEligibility(today)
    product = data.product
    cp_rows = data.cp_rows
    price_rows = data.price_rows
    if not cp_rows:
        # A catalog product with zero listings has zero offers anywhere.
        # product_found stays True (the EAN is known); the empty id list
        # flows into the nearby fallback and yields no nearby offer.
        return out, True, RetailEligibility(today)
    ean_by_cp = {r["id"]: product["ean"] for r in cp_rows}
    cp_by_row_id = {r["id"]: r for r in cp_rows}
    eligible = RetailEligibility(
        today,
        cp_by_row_id,
        data.packs,
        chain_by_store=chain_by_store,
        ean_by_cp=ean_by_cp,
        other_chain_evidence=other_chain_evidence or {},
    )
    index = v2mod._cheapest_price_rows(price_rows, ean_by_cp, eligible)
    display = _display_name(product["id"], cp_rows) or product.get("name")
    for (store_id, ean), chosen_row in index.items():
        quote = replace(line, price_date=chosen_row["price_date"])
        eff = chosen_row["eff_price"]
        cp = cp_by_row_id[chosen_row["chain_product_id"]]
        name = cp.get("name") or display or ean
        pack = eligible.pack(cp, chosen_row, chain_by_store.get(store_id))
        eff_price = Decimal(str(eff))
        price = (eff_price * quote.qty).quantize(_PRICE_QUANT, rounding=ROUND_HALF_UP)
        out[store_id] = {
            "chosen": {
                "ean": quote.ean,
                "price_date": quote.price_date.isoformat()
                if quote.price_date
                else None,
                "name": name,
                "pack": _fmt_pack(pack[1], pack[0]) if pack else None,
                "price": float(eff_price),
                "unit_price": _fmt_unit_price(eff_price / pack[1], pack[0])
                if pack
                else None,
                # crawler#596: listing identity + offer flags of the quote.
                "store_id": store_id,
                "chain_product_id": chosen_row["chain_product_id"],
                "conditional": _is_conditional_sale(
                    chosen_row.get("special_sale_type")
                ),
                "wholesale_case": bool(pack and pack[2]),
            },
            "price": float(price),
            "payable": True,  # Only payable quotes enter the index.
        }

    # #696/#608 additive-only: ineligible observations never enter the
    # chosen index, but the cheapest losing row per store stays LISTED as
    # one labelled sibling (raw price + date + reason), mirroring the
    # search-side ineligible siblings (v2 AC2).
    best_rejected: dict[int, tuple[dict[str, Any], str]] = {}
    for row in price_rows:
        quote = eligible.quote(row)
        if quote is not None and not quote.get("_unit_price_unproven"):
            continue
        sid = row["store_id"]
        cid = row["chain_product_id"]
        rank = (row.get("eff_price") or 0, cid)
        current = best_rejected.get(sid)
        if current is None or rank < (
            current[0].get("eff_price") or 0,
            current[0]["chain_product_id"],
        ):
            best_rejected[sid] = (
                row,
                # An unproven quote only arises in the conditional branch.
                "conditional" if quote is not None else eligible.label(row),
            )
    for sid, (row, reason) in best_rejected.items():
        cid = row["chain_product_id"]
        cp = cp_by_row_id.get(cid)
        out.setdefault(sid, {"chosen": None, "price": None})
        out[sid]["ineligible"] = [
            {
                "eligibility": reason,
                "min_price": (
                    float(row["eff_price"])
                    if row.get("eff_price") is not None
                    else None
                ),
                "price_date": (
                    row["price_date"].isoformat() if row.get("price_date") else None
                ),
                "store_id": sid,
                "chain_product_id": cid,
                "name": (cp or {}).get("name") or display,
                # #680: price rows never carry a wholesale_case key; the
                # sibling's wholesale flag is the rejection itself.
                "wholesale_case": reason == "wholesale",
            }
        ]

    return out, True, eligible


async def _ean_line_prices(
    line: EanLine,
    store_ids: list[int],
    today: dt.date,
    chain_by_store: dict[int, str],
    other_chain_evidence: dict[str, tuple[int, Decimal]] | None = None,
) -> tuple[dict[int, dict[str, Any]], bool, RetailEligibility]:
    """Per-store price for one exact EAN line (bypasses the relevance guard).

    Returns ({store_id: {"chosen": payload|None, "price": float|None}},
    product_found, eligibility). Reuse the listing and pack metadata
    so the caller can run the nearby fallback without re-querying
    the catalog. The chosen price row is the deterministic cheapest
    per (store, ean), priced at the payable price × qty.
    """
    data = await _fetch_ean_line_data(line, store_ids, today, chain_by_store)
    return _ean_line_prices_from_data(data, other_chain_evidence)


def _rescue_candidate_eans(data: _EanLineFetch) -> list[str]:
    """Distinct barcodes in already-read rows with a structural rescue
    candidate, in first-seen order. No evidence is consulted here:
    the cross-chain query runs only when this is non-empty."""
    if data.product is None or not data.cp_rows:
        return []
    cp_by_id = {r["id"]: r for r in data.cp_rows}
    eligible = RetailEligibility(
        data.today,
        cp_by_id,
        data.packs,
        chain_by_store=data.chain_by_store,
        ean_by_cp={r["id"]: data.product["ean"] for r in data.cp_rows},
    )
    found: list[str] = []
    for row in data.price_rows:
        cp = cp_by_id.get(row["chain_product_id"])
        if cp is None:
            continue
        chain = eligible.chain_by_store.get(row["store_id"])
        canonical = _pack(
            cp.get("name") or "",
            cp.get("quantity"),
            cp.get("unit"),
            chain,
            chain == "pivac" and is_missing_or_fallback_unit_price(row),
        )
        if eligible._is_rescue_candidate(
            row["chain_product_id"], cp, row, chain, canonical
        ):
            ean = data.product.get("ean")
            if ean and ean not in found:
                found.append(ean)
    return found


async def _nearby_line_prices(
    town_slug: str,
    stores: list[dict[str, Any]],
    unresolved: dict[str, RetailEligibility],
    today: dt.date,
) -> dict[str, dict[str, Any]]:
    """Nearest ≤20 km offer for EAN lines no in-scope store priced (#275).

    Astra B5 override: the nearby store is NOT added to the list's store
    set — this is a per-line suggestion, priced by the caller as
    eff × qty. Reuses ``v2._TownOfferScope`` and
    ``v2._nearby_prices_for_missing`` (same candidate scan, radius and
    200-store ceiling as the product/search/basket routes).

    Returns {ean: {"eff_price": float, "chain": str, "store_code": str,
    "town_name": str|None, "distance_km": float|None}}.
    """
    from service.routers import v2 as v2mod

    town = await v2mod._resolve_town_with_mapping(town_slug)
    if town is None:
        return {}
    # The list's own stores define the scope that nearby candidates must
    # stay outside of; no chain filter applies to a shopping list.
    scope = v2mod._TownOfferScope(
        town, {s["store_id"]: s for s in stores if "store_id" in s}, None
    )
    key_by_listing = {
        cp_id: ean for ean, context in unresolved.items() for cp_id in context.listings
    }
    if not key_by_listing:
        return {}
    eligible = RetailEligibility(
        today,
        {k: v for ctx in unresolved.values() for k, v in ctx.listings.items()},
        {k: v for ctx in unresolved.values() for k, v in ctx.packs.items()},
        await v2mod._chain_id_to_code(),
    )
    # `latest` is empty on purpose: every EAN in unresolved was
    # resolved as having no in-scope price, so nothing is priced yet.
    nearby_rows = await v2mod._nearby_prices_for_missing(
        scope, key_by_listing, [], today, False, eligible
    )
    nearby_stores = await scope.nearby_stores()
    out: dict[str, dict[str, Any]] = {}
    for row in nearby_rows:
        ean = key_by_listing[row["chain_product_id"]]
        if ean in out or row.get("eff_price") is None:
            continue
        store = nearby_stores.get(row["store_id"]) or scope.stores.get(row["store_id"])
        if store is None:
            continue
        meters = store.get("distance_m")
        out[ean] = {
            "eff_price": float(row["eff_price"]),
            "chain": store.get("chain_code"),
            "store_code": store.get("store_code"),
            "town_name": store.get("town_name"),
            "distance_km": round(float(meters) / 1000, 2)
            if meters is not None
            else None,
            "store_id": row["store_id"],
            "chain_product_id": row["chain_product_id"],
            # Only eligible rows can resolve a nearby gap.
            "conditional": False,
            "wholesale_case": False,
        }
    return out


# ---------------------------------------------------------------------------
# Split (F8) + ranking
# ---------------------------------------------------------------------------


def _compute_split(
    prices_by_store: dict[int, dict[int, float]],
    line_count: int,
    best_single_total: float | None,
) -> dict[str, Any] | None:
    """Find the cheapest covering pair and apply the existing F8 threshold."""
    # Different branches with the same prices and missing lines yield the
    # same split, so only the lowest store ID in each group can win.
    unavailable = math.inf
    unique: dict[tuple[float, ...], tuple[int, int]] = {}
    for store_id, prices in sorted(prices_by_store.items()):
        if not prices:
            continue
        vector = tuple(
            round(prices[i] * 100) if i in prices else unavailable
            for i in range(line_count)
        )
        coverage = sum(1 << i for i in prices)
        unique.setdefault(vector, (store_id, coverage))

    full_coverage = (1 << line_count) - 1
    options = list(unique.items())
    best_pair: tuple[float, int, int] | None = None
    for i, (left, (a, cover_a)) in enumerate(options):
        for right, (b, cover_b) in options[i + 1 :]:
            if (cover_a | cover_b) != full_coverage:
                continue
            cents = sum(min(x, y) for x, y in zip(left, right))
            key = (cents, a, b)
            if best_pair is None or key < best_pair:
                best_pair = key

    if best_pair is None:
        return None
    cents, a, b = best_pair
    total_f = cents / 100
    if best_single_total is None:
        return {"store_a": a, "store_b": b, "total": total_f, "saving": None}
    single = Decimal(str(best_single_total))
    saving = single - Decimal(str(total_f))
    threshold = max(SPLIT_MIN_SAVING_EUR, single * SPLIT_MIN_SAVING_PCT)
    if saving < threshold:
        return None
    return {
        "store_a": min(a, b),
        "store_b": max(a, b),
        "total": total_f,
        "saving": float(saving.quantize(_PRICE_QUANT, rounding=ROUND_HALF_UP)),
    }


# ---------------------------------------------------------------------------
# The handler
# ---------------------------------------------------------------------------


async def basket_lines_response(
    town: str, lines: list[Any], radius_km: float | None = None
) -> dict[str, Any]:
    """Build the full POST /v2/basket/lines response (contract comment
    7493017093). Raises HTTPException 404 (unknown town) / 422 (malformed
    lines)."""
    from service.routers import v2 as v2mod

    try:
        parsed = _validate_lines(lines)
    except LineValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors) from exc

    # RC4-T7 (#288, Astra E amendment): ONE overall per-request read budget
    # for the whole read phase — town/stores/dates probes, the per-line
    # TaskGroup reads, the #680 reviewed-pack (offer-eligibility) read, the
    # bulk facts read and the nearby fallback. The v2 helpers
    # (_search_matched_product_ids, _latest_prices, _reviewed_packs/pack_for)
    # keep the pool's 2 s default; the direct fetches in _line_listing_data/
    # _ean_line_prices carry a per-statement 5 s override.
    try:
        async with asyncio.timeout(_BASKET_LINES_BUDGET_S):
            town_row = await v2mod._resolve_town(town)
            if town_row is None:
                raise HTTPException(status_code=404, detail=f"Town '{town}' not found")

            stores = await _resolve_stores(town, town_row, radius_km)
            store_ids = [s["store_id"] for s in stores]
            chain_by_store = {s["store_id"]: s["chain_code"] for s in stores}
            chain_ids = sorted({s["chain_id"] for s in stores if "chain_id" in s})
            today = dt.date.today()
            # #608 (GOAL F3): ONE chain_data_date probe for the whole request — the
            # chains' newest accepted price dates, null per line when it fails.
            chain_data_dates = await _chain_data_dates(chain_ids)

            query_lines = [ql for ql in parsed if isinstance(ql, QueryLine)]
            ean_lines = [el for el in parsed if isinstance(el, EanLine)]

            # Repeated entries still get their own output line. Share their reads and
            # leave room in the pool for concurrent requests to other endpoints.
            slots = asyncio.Semaphore(4)
            query_keys = [(line.query, line.amount, line.unit) for line in query_lines]
            ean_keys = [(line.ean, line.qty) for line in ean_lines]

            facts_on = _facts_enabled()

            async def query_result(line: QueryLine):
                async with slots:
                    return await _line_listing_data(
                        line, store_ids, chain_ids, today, want_lemmas=facts_on
                    )

            async def ean_result(line: EanLine):
                async with slots:
                    return await _fetch_ean_line_data(
                        line, store_ids, today, chain_by_store
                    )

            try:
                # TaskGroup cancels pending reads if one statement times out.
                async with asyncio.TaskGroup() as group:
                    query_tasks = {
                        key: group.create_task(query_result(line))
                        for key, line in dict(zip(query_keys, query_lines)).items()
                    }
                    ean_tasks = {
                        key: group.create_task(ean_result(line))
                        for key, line in dict(zip(ean_keys, ean_lines)).items()
                    }
            except ExceptionGroup as exc:
                if exc.split(QueryCanceledError)[1] is None:
                    raise HTTPException(
                        status_code=503,
                        detail="Basket comparison timed out",
                        headers={"Retry-After": _BASKET_LINES_RETRY_AFTER_SECONDS},
                    ) from exc
                raise

            # Cross-chain evidence runs only after the normal reads,
            # only for barcodes with a rescue candidate in those rows,
            # and at most once per request (see
            # _other_chain_evidence_for_eans). No candidate, no query.
            candidate_eans: list[str] = []
            ean_data_by_key = {key: task.result() for key, task in ean_tasks.items()}
            for data in ean_data_by_key.values():
                for ean in _rescue_candidate_eans(data):
                    if ean not in candidate_eans:
                        candidate_eans.append(ean)
            other_chain_evidence: dict[str, tuple[int, Decimal]] = {}
            if candidate_eans:
                other_chain_evidence = await _other_chain_evidence_for_eans(
                    candidate_eans, today
                )
            ean_results = {
                key: _ean_line_prices_from_data(data, other_chain_evidence)
                for key, data in ean_data_by_key.items()
            }

            data_by_key: dict[tuple[Any, ...], dict[str, Any]] = {
                key: data
                for key, task in query_tasks.items()
                if (data := task.result()) is not None
            }
            # Reviewed wholesale cases are ineligible even without facts-based ranking.
            cp_ids = {cid for data in data_by_key.values() for cid in data["cp_by_id"]}
            packs_by_cp = await v2mod._reviewed_packs(sorted(cp_ids))
            if facts_on and data_by_key:
                facts_ctx = await _bulk_facts_context(
                    query_lines, data_by_key, v2mod._v2db()
                )
                for data in data_by_key.values():
                    data["facts_ctx"] = facts_ctx
            candidates_by_line: dict[int, dict[int, _Candidate]] = {}
            suggestions_by_line: dict[int, list[dict[str, Any]]] = {}
            ineligible_by_line: dict[int, dict[int, dict[str, Any]]] = {}
            for line, key in zip(query_lines, query_keys):
                data = data_by_key.get(key)
                if data is None:
                    candidates_by_line[line.index] = {}
                    suggestions_by_line[line.index] = []
                    ineligible_by_line[line.index] = {}
                    continue
                (
                    candidates_by_line[line.index],
                    suggestions_by_line[line.index],
                    ineligible_by_line[line.index],
                ) = _evaluate_line_candidates(line, packs_by_cp, chain_by_store, data)

            ean_by_line: dict[int, dict[int, dict[str, Any]]] = {}
            unknown_eans: list[str] = []
            # cjena-crawler#275: EAN lines with no in-scope price get a per-line
            # `nearby` suggestion (Astra B5: the nearby store is NOT added to the
            # list's store set; store set, totals and ranking stay unchanged).
            unresolved_listings: dict[str, RetailEligibility] = {}
            # Per-LINE membership of the fallback input (PR #362 round-2 finding 1):
            # the lookup is keyed by EAN and shared by duplicate lines, but EVERY
            # unresolved line index is recorded so each one serializes the offer
            # independently below — a shared lookup must never collapse duplicate
            # lines into a single suggestion.
            unresolved_line_indexes: set[int] = set()
            for line, key in zip(ean_lines, ean_keys):
                result, found, eligibility = ean_results[key]
                ean_by_line[line.index] = result
                if not found:
                    unknown_eans.append(line.ean)
                elif result and all(hit["chosen"] is None for hit in result.values()):
                    # Every unresolved EAN enters the fallback input — including a
                    # known product with no catalog listings, whose empty id list is
                    # the honest "nothing to scan" answer (PR #362 finding 1; the
                    # requirement is documented at the ``not cp_rows`` branch above).
                    unresolved_line_indexes.add(line.index)
                    unresolved_listings.setdefault(line.ean, eligibility)

            nearby_offers: dict[str, dict[str, Any]] = {}
            if unresolved_listings:
                nearby_offers = await _nearby_line_prices(
                    town, stores, unresolved_listings, today
                )

    except TimeoutError:
        # RC4-T7: the per-request read budget expired -> 503 with a
        # Retry-After hint (same header pattern as the freshness summary
        # 503 and the staple-search timeout 503, service/routers/v2.py).
        raise HTTPException(
            status_code=503,
            detail="Basket comparison timed out",
            headers={"Retry-After": _BASKET_LINES_RETRY_AFTER_SECONDS},
        )

    # Dedicated per-line response structure (PR #362 round-2 finding 2;
    # Astra B5: a separate `nearby` object per unresolved line). One entry
    # per unresolved EAN line, addressed by its line index — including
    # duplicate lines of the same EAN, each serialized independently and
    # priced at its own qty (round-2 finding 1). This list is the canonical
    # carrier, so a client rendering one line per store can never miss a
    # suggestion; the per-cell `nearby` mirror below is a convenience
    # duplicate for inline rendering.
    nearby_suggestions: list[dict[str, Any]] = []
    for line in ean_lines:
        if line.index not in unresolved_line_indexes:
            continue
        offer = nearby_offers.get(line.ean)
        if offer is None:
            continue
        nearby_suggestions.append(
            {
                "line": line.index,
                "ean": line.ean,
                "chain": offer["chain"],
                "store_code": offer["store_code"],
                "town_name": offer["town_name"],
                "distance_km": offer["distance_km"],
                "price": float(
                    (Decimal(str(offer["eff_price"])) * line.qty).quantize(
                        _PRICE_QUANT, rounding=ROUND_HALF_UP
                    )
                ),
                "offer_scope": "nearby",
                # crawler#596: agrees with the cell mirror.
                "store_id": offer["store_id"],
                "chain_product_id": offer["chain_product_id"],
                "conditional": offer["conditional"],
                "wholesale_case": offer["wholesale_case"],
            }
        )

    # Per-store line payloads + totals (F7: incomplete stores never rank).
    stores_out: list[dict[str, Any]] = []
    prices_by_store: dict[int, dict[int, float]] = {}
    # nearby is a per-LINE suggestion (Astra B5), so it is serialized once
    # per line — on the first unresolved cell in store order — instead of
    # being duplicated into every unresolved store cell (PR #362 finding 2).
    nearby_attached: set[int] = set()
    for store in stores:
        sid = store["store_id"]
        # #608: chain-level date, published on every line of the store.
        store_chain_data_date = chain_data_dates.get(store.get("chain_id"))
        line_payloads: list[dict[str, Any]] = []
        store_prices: dict[int, float] = {}
        for line in parsed:
            payload_line: dict[str, Any] = {"line": line.index}
            if isinstance(line, QueryLine):
                payload_line["query"] = line.query
                payload_line["ean"] = None
                payload_line["amount"] = float(line.amount)
                payload_line["unit"] = line.unit
                best = candidates_by_line[line.index].get(sid)
                if best is None:
                    payload_line.update(
                        {"chosen": None, "price": None, "missing": True}
                    )
                else:
                    pack_count = _pack_count(line, best)
                    price = (best.eff_price * pack_count).quantize(
                        _PRICE_QUANT, rounding=ROUND_HALF_UP
                    )
                    store_prices[line.index] = float(price)
                    payload_line["unit"] = line.unit or (
                        # #1689 rule 3: unitless produce reports its inferred
                        # dimension (kg for weight-sold, kom for piece-sold),
                        # never the generic "pak".
                        _FAMILY_LABEL[best.family]
                        if _is_produce_line(line)
                        else "kom"
                        if _requested_family(line) is not None
                        else "pak"
                    )
                    payload_line["pack_count"] = pack_count
                    payload_line.update(
                        {
                            "chosen": {
                                "ean": best.ean,
                                "name": best.name,
                                "pack": _fmt_pack(
                                    best.retail_pack or best.pack_base, best.family
                                ),
                                "price": float(best.eff_price),
                                "unit_price": _fmt_unit_price(
                                    best.unit_price, best.family
                                ),
                                # crawler#311 (A1-BUCKETS#4): the winning
                                # row's observation date (ISO) and strict
                                # discount flag; missing metadata -> null /
                                # false (DECISION #311).
                                "price_date": (
                                    best.price_date.isoformat()
                                    if best.price_date is not None
                                    else None
                                ),
                                "is_special": best.is_special,
                                # crawler#596: listing identity + offer flags.
                                "store_id": sid,
                                "chain_product_id": best.cp_id,
                                "conditional": best.conditional,
                                "wholesale_case": best.wholesale_case,
                            },
                            "price": float(price),
                            "missing": False,
                        }
                    )
                # #608 (GOAL F3): additive per-line keys. `payable` =
                # ordinary payable retail offer (available AND not
                # wholesale-case AND no loyalty/conditional marker);
                # `chain_data_date` = the chain's newest accepted price date
                # (null when the probe failed). Ranking/totals unchanged.
                payload_line["payable"] = best is not None
                payload_line["chain_data_date"] = store_chain_data_date
                sibling = ineligible_by_line.get(line.index, {}).get(sid)
                if sibling is not None:
                    # #696/#608 additive-only: the labelled losing observation
                    # stays LISTED beside the winner (or alone when the store
                    # has none); it never enters chosen/price/totals/ranking.
                    payload_line["ineligible"] = [sibling]
            else:  # EanLine
                payload_line["query"] = None
                payload_line["ean"] = line.ean
                payload_line["amount"] = float(line.qty)
                payload_line["pack_count"] = line.qty
                payload_line["unit"] = None
                hit = ean_by_line.get(line.index, {}).get(sid)
                if hit is None or hit["chosen"] is None or hit["price"] is None:
                    payload_line.update(
                        {"chosen": None, "price": None, "missing": True}
                    )
                    # cjena-crawler#275: unresolved EAN lines carry the
                    # separate `nearby` suggestion (Astra B5). It never
                    # enters `price`/`missing`/totals — the store set is
                    # unchanged. Once per line (PR #362 finding 2): only the
                    # first unresolved cell in store order carries it. This
                    # is the cell MIRROR of the canonical per-line structure
                    # ``nearby_suggestions`` (PR #362 round-2 finding 2);
                    # duplicate lines of the same EAN each keep their own
                    # mirror, priced at their own qty (round-2 finding 1).
                    offer = nearby_offers.get(line.ean)
                    if offer is not None and line.index not in nearby_attached:
                        nearby_attached.add(line.index)
                        payload_line["nearby"] = {
                            "chain": offer["chain"],
                            "store_code": offer["store_code"],
                            "town_name": offer["town_name"],
                            "distance_km": offer["distance_km"],
                            "price": float(
                                (Decimal(str(offer["eff_price"])) * line.qty).quantize(
                                    _PRICE_QUANT, rounding=ROUND_HALF_UP
                                )
                            ),
                            "offer_scope": "nearby",
                            # crawler#596: same identity + flags as the
                            # canonical nearby_suggestions entry.
                            "store_id": offer["store_id"],
                            "chain_product_id": offer["chain_product_id"],
                            "conditional": offer["conditional"],
                            "wholesale_case": offer["wholesale_case"],
                        }
                else:
                    store_prices[line.index] = hit["price"]
                    payload_line.update(
                        {
                            "chosen": hit["chosen"],
                            "price": hit["price"],
                            "missing": False,
                        }
                    )
                # #608: same additive keys as the query branch.
                payload_line["payable"] = bool(
                    hit is not None
                    and hit.get("chosen") is not None
                    and hit.get("price") is not None
                    and hit.get("payable")
                )
                payload_line["chain_data_date"] = store_chain_data_date
                if hit is not None and hit.get("ineligible"):
                    # #696/#608 additive-only labelled sibling (query branch).
                    payload_line["ineligible"] = hit["ineligible"]
            line_payloads.append(payload_line)

        complete = all(not lp["missing"] for lp in line_payloads)
        total = (
            float(
                sum(
                    (Decimal(str(p)) for p in store_prices.values()), Decimal("0")
                ).quantize(_PRICE_QUANT, rounding=ROUND_HALF_UP)
            )
            if complete
            else None
        )
        prices_by_store[sid] = store_prices
        chain_name = chain_display_name(store["chain_code"])
        stores_out.append(
            {
                "store_id": sid,
                # Contract example ("SPIN Đakovo"): chain display name + town
                # name (stores carry no name column).
                "store_name": f"{chain_name} {store.get('city') or town_row['name']}",
                "distance_m": store.get("distance_m"),
                "store_code": store.get("store_code"),
                "address": store.get("address"),
                "chain": store["chain_code"],
                "chain_name": chain_name,
                "complete": complete,
                "missing_count": sum(1 for lp in line_payloads if lp["missing"]),
                "missing": [lp["line"] for lp in line_payloads if lp["missing"]],
                "total": total,
                "lines": line_payloads,
            }
        )

    # Ranking: COMPLETE stores only, total asc (the GET /v2/basket/ F7 rule).
    ranking = [
        {"store_id": s["store_id"], "total": s["total"]}
        for s in sorted(
            (s for s in stores_out if s["complete"]),
            key=lambda s: (s["total"], s["store_id"]),
        )
    ]
    best_single_total = ranking[0]["total"] if ranking else None

    split = _compute_split(prices_by_store, len(parsed), best_single_total)

    ambiguous = [
        {
            "line": line.index,
            "query": line.query,
            "suggestions": suggestions_by_line[line.index],
        }
        for line in query_lines
        if len(suggestions_by_line[line.index]) >= 2
        or not candidates_by_line[line.index]
    ]

    return {
        "town": town,
        "town_name": town_row["name"],
        "radius_km": radius_km,
        "as_of": today.isoformat(),
        "stores": stores_out,
        "ranking": ranking,
        "split": split,
        "ambiguous": ambiguous,
        "nearby_suggestions": nearby_suggestions,
        "unknown_eans": unknown_eans,
        "rule": (
            "Per store per line: the cheapest product matching the query under "
            "the F3 relevance guard (search match set + accessory demotion + "
            "whole-word containment; 'mlijeko' never matches 'čokolada s "
            "mlijekom'). Price = pack price × whole packs required. Requests "
            "by weight, volume or piece round up to cover the amount. Unitless "
            "requests count packs, except 'jaja', which counts eggs. Missing "
            "stores carry missing:true. Ranking = complete stores only, total "
            "asc (F7). Split = F8 familiarity threshold (#147): offered only "
            "when it saves >= max(€2.00, 5 % of the best single total), else "
            "null. Ambiguous and unknown queries carry up to three "
            "suggestions. Exact EAN lines with no in-scope price carry one "
            "separate 'nearby' suggestion per line in the top-level "
            "nearby_suggestions list (addressed by line index; duplicate "
            "lines of the same EAN each get their own entry, priced at pack "
            "price × that line's qty — nearest offer within 20 km); the same "
            "object is mirrored on the line's first unresolved store cell "
            "for inline rendering. The store set, totals and ranking are "
            "unchanged by it (#275). Ineligible observations (stale, "
            "wholesale-case, conditional/loyalty) never enter "
            "chosen/price/totals/ranking (#679), but the cheapest one per "
            "store per line stays listed as an additive 'ineligible' "
            "sibling — eligibility label plus raw min_price/price_date — "
            "so the #608 labelled-row contract survives (#696, "
            "additive-only). Query-line prices include the observation "
            "date."
        ),
    }
