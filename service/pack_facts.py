"""
GROCERY-2 (crawler#577) pack slice: the single pack-calculation entry
point for the product_facts table.

The product_facts importer (Team D) calls compute_pack_facts once per
grocery product at import time and stores the result; every reader
(search, basket, web) then reads the stored facts. This module holds no
pack maths of its own: it delegates to service/pack_size.py's
canonicalise_pack, the one canonical implementation, and maps its
CanonicalPack onto the facts schema's pack columns:

    pack_qty, pack_unit, pack_count, confidence, source

Unknown stays unknown: when the canonical pass resolves no size, the
facts carry None values and confidence "low" — never a guess.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .pack_size import canonicalise_pack


@dataclass(frozen=True, slots=True, kw_only=True)
class PackFacts:
    """Pack facts for one product, computed once at import (crawler#577)."""

    pack_qty: Decimal | None
    pack_unit: str | None
    pack_count: int
    confidence: str
    source: str = "rule"


def compute_pack_facts(
    name: str | None,
    quantity: str | None = None,
    unit: str | None = None,
    *,
    chain_code: str | None = None,
) -> PackFacts:
    """Resolve the sellable pack for one product via the canonical pass.

    Args:
        name: the retailer product name.
        quantity: an explicit sold quantity from the feed, when present.
        unit: the feed's unit token, when present.
        chain_code: chain identifier for chain-specific conventions.

    Returns:
        PackFacts with base-unit quantities (kg/l/kom); None values when
        nothing resolves, confidence "low" then.
    """
    pack = canonicalise_pack(name, quantity, unit, chain_code=chain_code)
    if pack.trusted:
        return PackFacts(
            pack_qty=pack.size,
            pack_unit=pack.unit_base,
            pack_count=pack.pack_count,
            confidence="high" if not pack.disagreement else "medium",
            source="rule",
        )
    return PackFacts(
        pack_qty=None,
        pack_unit=None,
        pack_count=1,
        confidence="low",
        source="rule",
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class OfferPack:
    """Per-listing pack facts keyed by chain_product_id (crawler#581)."""

    pack_qty: Decimal | None  # inner_quantity (the retail per-pack size)
    pack_unit: str | None
    pack_count: int
    base_quantity: Decimal | None  # canonical.size (total = qty × count)
    confidence: str  # high / low / unknown
    rule: str  # the canonical evidence source token


def compute_offer_pack(
    cp: dict,
    price_row: dict | None,
    chain_code: str | None,
    product_name: str | None,
) -> OfferPack:
    """Canonical pack projection for one priced chain_product listing.

    Mirrors the search/basket parity projection (v2._pack_parity_fields):
    the SAME canonicalise_pack inputs — the listing name/quantity/unit, the
    chain code, the quoted price row (for the unit-price fallback signature)
    and the product title — so the facts table agrees with what /v2/search
    and /v2/basket publish.

    pack_qty is the retail per-pack quantity (inner_quantity); base_quantity
    is the canonical total (qty × count). Confidence: "unknown" when the
    canonical pass resolves no size, "low" on a name/quantity disagreement,
    otherwise "high".
    """
    name = cp.get("name") if cp else None
    pack = canonicalise_pack(
        name=name,
        quantity=cp.get("quantity") if cp else None,
        unit=cp.get("unit") if cp else None,
        chain_code=chain_code,
        price_row=price_row,
        product_name=product_name,
    )
    if not pack.trusted:
        return OfferPack(
            pack_qty=None,
            pack_unit=pack.unit_base,
            pack_count=pack.pack_count,
            base_quantity=None,
            confidence="unknown",
            rule=pack.source or "",
        )
    return OfferPack(
        pack_qty=pack.inner_quantity,
        pack_unit=pack.unit_base,
        pack_count=pack.pack_count,
        base_quantity=pack.size,
        confidence="low" if pack.disagreement else "high",
        rule=pack.source or "",
    )
