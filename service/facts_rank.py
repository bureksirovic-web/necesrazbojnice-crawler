"""cr#578 [S1][GROCERY R1·B] — facts-first search ranking.

Search ranks by facts: **leaf + lemma first, text second, price third**.

The router calls ``rank_by_facts`` once per /v2/search request when
``SEARCH_FACTS=1`` (default OFF — the legacy order is then returned
untouched). The ranker reuses the published-facts reader
(``service/product_facts.py::facts_for``, ONE bulk query, order +
multiplicity preserved) and the query-intent lexicon
(``service/query_intent.py::resolve_query``), plus the same listing-lemma
fold the #314 search predicate uses (query tokens -> lemmas through the
offline lookup table).

Rank tiers (stable, binding guide decisions):

- tier 0 — published facts whose leaf is one of the intent's leaf ids AND
  whose commodity (or name lemma) matches the intent: leaf + lemma match;
- tier 1 — published facts on an intent leaf, no commodity/lemma match;
- tier 2 — published facts on a different leaf;
- tier 3 — no published fact (missing, quarantined or unknown): the
  product keeps its legacy position exactly, so an all-unknown batch
  preserves the legacy ranking byte-for-byte.

Inside a tier: legacy text tier (``_search_tier``, descending), then
local before national fallback (``national_fallback``), then ascending
eligible price (the minimum positive chain ``min_price``; unpriced rows
last within the tier), then the original position. Products with facts
always precede facts-less products, whose relative order never changes.

The ranker annotates each product with a private ``_facts`` dict (leaf,
commodity, brand, variant) for the facts-based grouping in
``service/search_groups.py``; the router strips it before serialization.
Bulk reads only: exactly one ``facts_for`` call per ranking.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Sequence

from service.product_facts import facts_for
from service.query_intent import fold_query, resolve_query

logger = logging.getLogger(__name__)

_TIER_LEAF_LEMMA = 0  # intent leaf AND commodity/lemma match
_TIER_LEAF_ONLY = 1  # intent leaf, no commodity/lemma match
_TIER_OTHER_LEAF = 2  # published facts on a different leaf
_TIER_NO_FACTS = 3  # missing/quarantined/unknown -> legacy position kept


def _token_lemmas(
    text: str | None, lemma_lookup: Mapping[str, Sequence[str]] | None
) -> set[str]:
    """Folded alpha tokens of ``text`` expanded through the lemma table."""
    if not text or not lemma_lookup:
        return set()
    lemmas: set[str] = set()
    for word in fold_query(text).split():
        if word.isalpha() and word in lemma_lookup:
            lemmas.update(lemma_lookup[word])
    return lemmas


def _eligible_price(product: Mapping[str, Any]) -> float | None:
    """Minimum positive chain min_price, or None when nothing is priced."""
    best: float | None = None
    for offer in product.get("chains") or ():
        if not isinstance(offer, Mapping):
            continue
        price = offer.get("min_price")
        if price is None:
            continue
        price = float(price)
        if price > 0 and (best is None or price < best):
            best = price
    return best


async def rank_by_facts(
    products: list[dict[str, Any]],
    query: str,
    *,
    intent: dict[str, Any] | None = None,
    lemma_lookup: Mapping[str, Sequence[str]] | None = None,
) -> list[dict[str, Any]]:
    """Facts-first rerank of assembled product rows (private ``_product_id``
    retained by ``_assemble_products``). Returns a NEW list; the input rows
    are annotated in place with ``_facts`` when a published fact exists.

    No intent (blank/unknown query) or no products: the list is returned
    unchanged — the response is then exactly the legacy one.
    """
    if not products:
        return products
    if intent is None:
        intent = resolve_query(query)
    if intent is None:
        return products

    pids = [product.get("_product_id") for product in products]
    known = [(index, pid) for index, pid in enumerate(pids) if pid is not None]
    facts_by_pid: dict[int, Any] = {}
    if known:
        rows = await facts_for([pid for _, pid in known])
        for (_, pid), facts in zip(known, rows):
            if facts is not None:
                facts_by_pid[pid] = facts

    leaf_ids = frozenset(intent.get("leaf_ids") or ())
    commodity = fold_query(intent.get("commodity") or "")
    query_lemmas = _token_lemmas(query, lemma_lookup)

    def _tier(product: Mapping[str, Any], facts: Any) -> int:
        if facts is None:
            return _TIER_NO_FACTS
        if facts.leaf_id and facts.leaf_id in leaf_ids:
            if (
                commodity
                and facts.commodity
                and fold_query(facts.commodity) == commodity
            ):
                return _TIER_LEAF_LEMMA
            if query_lemmas & _token_lemmas(product.get("name"), lemma_lookup):
                return _TIER_LEAF_LEMMA
            return _TIER_LEAF_ONLY
        return _TIER_OTHER_LEAF

    decorated: list[tuple] = []
    for index, product in enumerate(products):
        facts = facts_by_pid.get(product.get("_product_id"))
        if facts is None:
            # Unknown/stale/quarantined: keep the legacy position exactly.
            decorated.append((_TIER_NO_FACTS, index, product))
            continue
        product["_facts"] = {
            "leaf_id": facts.leaf_id,
            "commodity": facts.commodity,
            "brand": facts.brand,
            "variant": facts.variant,
        }
        price = _eligible_price(product)
        decorated.append(
            (
                _tier(product, facts),
                -int(product.get("_search_tier") or 0),
                bool(product.get("national_fallback")),
                price is None,
                price if price is not None else 0.0,
                index,
                product,
            )
        )
    decorated.sort(key=lambda item: item[:6])
    return [item[-1] for item in decorated]
