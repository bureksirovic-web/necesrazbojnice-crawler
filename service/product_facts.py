"""cr#580 (GROCERY F1·D, epic cr#577 scope v2 ruling 1): facts reader.

Facts are filled once per batch and published by moving ``cjena.facts_head``;
publish/rollback is one UPDATE of the head (the pattern in
2026-12-11_product_category_scratch.sql). The reader goes through the ACTIVE
views (``cjena.product_facts_active`` / ``cjena.offer_pack_active``), so a
rolled-back head returns None for everything — unknown/stale/quarantined all
read as None.

Bulk API (one query per call, input order + multiplicity preserved):
    facts_for(product_ids)            -> list[ProductFacts | None]
    pack_for(chain_product_ids)       -> list[OfferPack | None]

Unknown never wins a basket line: a quarantined or unknown product simply has
no active fact row, so callers see None and fall back to today's text ranking.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

_FACTS_QUERY = (
    "SELECT product_id, leaf_id, commodity, variant, brand, clean_name, "
    "confidence, source, review_status, input_hash "
    "FROM cjena.product_facts_active "
    "WHERE review_status = 'published' AND product_id = ANY($1::int[])"
)

_PACK_QUERY = (
    "SELECT chain_product_id, family, inner_qty, pack_count, size, "
    "wholesale_case, evidence, price_dependent, price_basis_date, input_hash "
    "FROM cjena.offer_pack_active WHERE chain_product_id = ANY($1::int[])"
)


@dataclass(frozen=True)
class ProductFacts:
    product_id: int
    leaf_id: str | None
    commodity: str | None
    variant: str | None
    brand: str | None
    clean_name: str | None
    confidence: float | None
    source: str
    review_status: str
    input_hash: str


@dataclass(frozen=True)
class OfferPack:
    chain_product_id: int
    family: str | None
    inner_qty: Any | None
    pack_count: int | None
    size: Any | None
    wholesale_case: bool
    evidence: str | None
    price_dependent: bool
    price_basis_date: Any | None
    input_hash: str


def _db():
    """The v2 read-only pool; patched in tests."""
    from service.config import settings

    return settings.get_v2_db()


def _facts_from(rec) -> ProductFacts:
    return ProductFacts(
        product_id=rec["product_id"],
        leaf_id=rec["leaf_id"],
        commodity=rec["commodity"],
        variant=rec["variant"],
        brand=rec["brand"],
        clean_name=rec["clean_name"],
        confidence=float(rec["confidence"]) if rec["confidence"] is not None else None,
        source=rec["source"],
        review_status=rec["review_status"],
        input_hash=rec["input_hash"],
    )


def _published(rec) -> bool:
    """Only published facts with a known leaf are usable; unknown leaf,
    quarantined or missing rows read as None (unknown never wins a basket line)."""
    return rec["review_status"] == "published" and rec["leaf_id"] is not None


def _pack_from(rec) -> OfferPack:
    return OfferPack(
        chain_product_id=rec["chain_product_id"],
        family=rec["family"],
        inner_qty=rec["inner_qty"],
        pack_count=rec["pack_count"],
        size=rec["size"],
        wholesale_case=bool(rec["wholesale_case"]),
        evidence=rec["evidence"],
        price_dependent=bool(rec["price_dependent"]),
        price_basis_date=rec["price_basis_date"],
        input_hash=rec["input_hash"],
    )


def _index_by_key(rows, key: str) -> dict[Any, Any]:
    out: dict[Any, Any] = {}
    for rec in rows:
        out.setdefault(rec[key], rec)
    return out


async def facts_for(product_ids: Sequence[int]) -> list[ProductFacts | None]:
    """Bulk facts lookup; one query, order + multiplicity preserved.

    Unknown, stale and quarantined products (no published active row) map to
    None. Empty input returns [] without querying.
    """
    ids = [int(p) for p in product_ids]
    if not ids:
        return []
    uniq = list(dict.fromkeys(ids))
    rows = await _db().fetch(_FACTS_QUERY, uniq)
    rows = [r for r in rows if _published(r)]
    by_id = _index_by_key(rows, "product_id")
    return [by_id.get(pid) and _facts_from(by_id[pid]) for pid in ids]


async def pack_for(chain_product_ids: Sequence[int]) -> list[OfferPack | None]:
    """Bulk offer-pack lookup; one query, order + multiplicity preserved.

    Unknown/stale offers (no active row) map to None. Empty input returns []
    without querying.
    """
    ids = [int(p) for p in chain_product_ids]
    if not ids:
        return []
    uniq = list(dict.fromkeys(ids))
    rows = await _db().fetch(_PACK_QUERY, uniq)
    by_id = _index_by_key(rows, "chain_product_id")
    return [by_id.get(cid) and _pack_from(by_id[cid]) for cid in ids]
