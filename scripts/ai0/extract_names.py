"""AI-0 extract (issue #329): dump distinct raw retailer names to JSONL queues.

Read-only: the extractor only issues SELECT statements against the crawler
database. It writes two JSONL work queues:

* the product-name queue at ``out_path`` — one row per (chain, raw_name),
  carrying ean, unit, quantity, brand/category when present;
* the store-name queue next to it at ``<stem>.stores.jsonl`` — distinct
  (chain, raw store name, address) rows.

Row keys follow amendment [B24]:
``sha256(chain|ean|raw_name|quantity|unit|source_row_hash|prompt_version|
validator_version|model_id)``; a change in any component invalidates the
proposal. Croatian diacritics are preserved verbatim (ensure_ascii=False).
"""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path

import asyncpg

# Version stamps for amendment [B24]. Bumping any of these invalidates every
# previously produced proposal.
PROMPT_VERSION = "ai0-display-names-1"
VALIDATOR_VERSION = "ai0-validator-1"
MODEL_ID = "qwen4-35b-a3b"

PRODUCT_SQL = """
SELECT cp.id,
       cp.chain_id,
       cp.product_id,
       cp.code,
       cp.brand,
       cp.name AS raw_name,
       cp.category,
       cp.unit,
       cp.quantity,
       c.code AS chain,
       p.ean,
       p.brand AS product_brand
FROM chain_products cp
JOIN chains c ON c.id = cp.chain_id
LEFT JOIN products p ON p.id = cp.product_id
ORDER BY c.code, cp.name, cp.id
"""

STORE_SQL = """
SELECT c.code AS chain,
       s.code AS store_name,
       s.address,
       s.city
FROM stores s
JOIN chains c ON c.id = s.chain_id
ORDER BY c.code, s.code, s.address NULLS FIRST, s.city
"""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def row_key(raw_name: str, chain: str) -> str:
    """Base work key: sha256 of ``chain|raw_name``."""
    return _sha256(f"{chain}|{raw_name}")


def source_row_hash(row) -> str:
    """Hash of the source chain_products row; any field change alters it."""
    parts = [
        str(row["id"]),
        str(row["chain_id"]),
        str(row["product_id"] if row["product_id"] is not None else ""),
        row["code"],
        row["brand"] or "",
        row["raw_name"],
        row["category"] or "",
        row["unit"] or "",
        row["quantity"] or "",
    ]
    return _sha256("|".join(parts))


def work_key(
    chain: str,
    ean: str | None,
    raw_name: str,
    quantity: str | None,
    unit: str | None,
    source_row_hash: str,
) -> str:
    """Amendment [B24] key over all proposal-relevant components."""
    parts = [
        chain,
        ean or "",
        raw_name,
        quantity or "",
        unit or "",
        source_row_hash,
        PROMPT_VERSION,
        VALIDATOR_VERSION,
        MODEL_ID,
    ]
    return _sha256("|".join(parts))


def _product_rows(records) -> list[dict]:
    """One row per (chain, raw_name); the first row per pair wins (lowest id)."""
    seen: set[tuple[str, str]] = set()
    rows: list[dict] = []
    for rec in records:
        pair = (rec["chain"], rec["raw_name"])
        if pair in seen:
            continue
        seen.add(pair)
        srh = source_row_hash(rec)
        rows.append(
            {
                "chain": rec["chain"],
                "raw_name": rec["raw_name"],
                "ean": rec["ean"],
                "unit": rec["unit"],
                "quantity": rec["quantity"],
                "brand": rec["brand"] or rec["product_brand"],
                "category": rec["category"],
                "source_row_hash": srh,
                "key": work_key(
                    rec["chain"], rec["ean"], rec["raw_name"],
                    rec["quantity"], rec["unit"], srh,
                ),
            }
        )
    return rows


def _store_rows(records) -> list[dict]:
    """Distinct (chain, store name, address) rows."""
    seen: set[tuple[str, str, str | None]] = set()
    rows: list[dict] = []
    for rec in records:
        triple = (rec["chain"], rec["store_name"], rec["address"])
        if triple in seen:
            continue
        seen.add(triple)
        rows.append(
            {
                "chain": rec["chain"],
                "store_name": rec["store_name"],
                "address": rec["address"],
                "city": rec["city"],
            }
        )
    return rows


async def extract(conn: asyncpg.Connection, out_path: Path) -> tuple[int, int]:
    """Extract the two JSONL queues; read-only. Returns (product, store) counts."""
    products = _product_rows(await conn.fetch(PRODUCT_SQL))
    stores = _store_rows(await conn.fetch(STORE_SQL))

    out_path = Path(out_path)
    stores_path = out_path.with_name(
        out_path.stem + ".stores" + out_path.suffix
    )
    for path, rows in ((out_path, products), (stores_path, stores)):
        with path.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return len(products), len(stores)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dsn",
        default=os.getenv("DB_DSN", "postgresql://postgres:postgres@localhost/cijene"),
        help="PostgreSQL DSN (read-only usage; default: $DB_DSN)",
    )
    parser.add_argument("out_path", type=Path, help="Product-name JSONL queue path")
    args = parser.parse_args()

    async def run() -> tuple[int, int]:
        conn = await asyncpg.connect(args.dsn)
        try:
            return await extract(conn, args.out_path)
        finally:
            await conn.close()

    n_products, n_stores = asyncio.run(run())
    print(f"wrote {n_products} product names and {n_stores} store names")


if __name__ == "__main__":
    main()