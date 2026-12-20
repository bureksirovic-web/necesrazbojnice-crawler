"""cr#594 [GROCERY R2·B] — category pages by leaf.

GET /v2/category/{parent_id} answers the hr side's /kategorija/[slug] page
(cr#577 scope v2; epic cr#577 ruling 4: groceries only) with the products
whose PUBLISHED facts leaf hangs under the taxonomy parent, restricted to
the grocery chain scope (data/grocery_scope.yaml via load_grocery_scope).

Contract (guide cr#594, IMPLEMENTATION decisions binding):
- taxonomy parent IDs; unknown parent -> 404;
- parameterized SQL only; ascending product_id;
- one product per product_id even with multiple grocery listings; the name
  is the fact's clean_name, falling back to the LOWEST-ID eligible listing's
  name (chain_products.id ASC decides the fallback);
- response shape: {"parent_id": ..., "products": [{"product_id", "leaf_id", "name"}]};
- missing / NULL-leaf / quarantined facts excluded; non-EAN products remain
  eligible by product_id (no EAN join).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from service.config import settings
from service.grocery_scope import load_grocery_scope
from service.taxonomy import get_taxonomy

router = APIRouter()

# One query: published facts under the parent's leaves, joined to the
# grocery-scope chain listings. ORDER BY product_id, chain_products.id makes
# the first row per product the lowest-ID eligible listing (the name
# fallback) and the products ascending.
_QUERY = """
    SELECT f.product_id, f.leaf_id, f.clean_name,
           cp.id AS chain_product_id, cp.name
    FROM cjena.product_facts_active f
    JOIN public.chain_products cp ON cp.product_id = f.product_id
    JOIN public.chains c ON c.id = cp.chain_id
    WHERE f.review_status = 'published'
      AND f.leaf_id = ANY($1::text[])
      AND c.code = ANY($2::text[])
    ORDER BY f.product_id ASC, cp.id ASC
"""


@router.get("/category/{parent_id}")
async def category_products(parent_id: str) -> dict[str, Any]:
    taxonomy = get_taxonomy()
    if parent_id not in taxonomy.parents:
        raise HTTPException(
            status_code=404, detail=f"unknown category parent: {parent_id}"
        )
    leaf_ids = [leaf.id for leaf in taxonomy.leaves_for_parent(parent_id)]
    if not leaf_ids:
        # A valid parent with no leaves can never carry products.
        return {"parent_id": parent_id, "products": []}
    scope = load_grocery_scope()
    rows = await settings.get_v2_db().fetch(_QUERY, leaf_ids, scope)
    products: dict[int, dict[str, Any]] = {}
    for row in rows:
        pid = row["product_id"]
        if pid not in products:
            products[pid] = {
                "product_id": pid,
                "leaf_id": row["leaf_id"],
                # clean_name wins; otherwise the lowest-ID listing's name
                # (rows arrive ordered by chain_products.id ASC).
                "name": row["clean_name"] or row["name"],
            }
    return {"parent_id": parent_id, "products": list(products.values())}
