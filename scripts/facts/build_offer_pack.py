"""
GROCERY-2b / F2 (crawler#581): emit offer pack facts per chain_product_id
over the frozen grocery snapshot, using the single canonical pack pass.

service/pack_facts.py::compute_offer_pack is the one pack calculation; this
script is a thin exporter. It reads chain_products (joined to chains for the
code and to products for the EAN and title), picks one representative price
row per listing (latest price date, cheapest regular price — the same
chain-minimum rule the basket/search parity uses), and writes:

    facts-20261213/pack.tsv   chain_product_id / ean / chain / code / name /
                              quantity / unit / pack_qty / pack_unit /
                              pack_count / base_quantity / confidence / rule

Read-only against the snapshot; never writes to it.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from service.pack_facts import compute_offer_pack  # noqa: E402

GROCERY_CHAINS = (
    "konzum",
    "lidl",
    "spar",
    "plodine",
    "studenac",
    "tommy",
    "kaufland",
    "eurospin",
)

SNAPSHOT_DSN = "postgresql:///cjena_scratchdb_pilot_20261212?host=/var/run/postgresql"

QUERY = """
SELECT DISTINCT ON (cp.id)
       cp.id AS chain_product_id,
       c.code AS chain,
       cp.code AS code,
       cp.name AS name,
       cp.quantity AS quantity,
       cp.unit AS unit,
       p.ean AS ean,
       p.name AS product_name,
       pr.regular_price AS regular_price,
       pr.special_price AS special_price,
       pr.unit_price AS unit_price
FROM chain_products cp
JOIN chains c ON c.id = cp.chain_id
LEFT JOIN products p ON p.id = cp.product_id
JOIN prices pr ON pr.chain_product_id = cp.id
WHERE c.code = ANY($1)
ORDER BY cp.id, pr.price_date DESC, pr.regular_price ASC, pr.id
"""


def _eff_price(regular, special):
    if special is not None and regular is not None and special < regular:
        return special
    return regular


async def _collect(dsn):
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetch(QUERY, list(GROCERY_CHAINS))
    finally:
        await conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dsn", default=SNAPSHOT_DSN)
    ap.add_argument("--outdir", default="facts-20261213")
    args = ap.parse_args(argv)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    rows = asyncio.run(_collect(args.dsn))
    from collections import Counter

    conf = Counter()
    path = outdir / "pack.tsv"
    with path.open("w", encoding="utf-8") as fh:
        fh.write(
            "chain_product_id\tean\tchain\tcode\tname\tquantity\tunit\t"
            "pack_qty\tpack_unit\tpack_count\tbase_quantity\tconfidence\trule\n"
        )
        for r in rows:
            cp = {
                "name": r["name"],
                "quantity": r["quantity"],
                "unit": r["unit"],
            }
            price_row = {
                "eff_price": _eff_price(r["regular_price"], r["special_price"]),
                "regular_price": r["regular_price"],
                "unit_price": r["unit_price"],
            }
            facts = compute_offer_pack(cp, price_row, r["chain"], r["product_name"])
            conf[facts.confidence] += 1
            fh.write(
                f"{r['chain_product_id']}\t{r['ean'] or ''}\t{r['chain']}\t"
                f"{r['code']}\t{r['name']}\t{r['quantity'] or ''}\t"
                f"{r['unit'] or ''}\t"
                f"{facts.pack_qty if facts.pack_qty is not None else ''}\t"
                f"{facts.pack_unit or ''}\t{facts.pack_count}\t"
                f"{facts.base_quantity if facts.base_quantity is not None else ''}\t"
                f"{facts.confidence}\t{facts.rule}\n"
            )
    print(f"wrote {len(rows)} offer pack facts to {path}: {dict(conf)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
