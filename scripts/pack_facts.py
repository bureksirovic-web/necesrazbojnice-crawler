"""
GROCERY-2b (crawler#581): classify_offer — the per-listing pack
classifier the gold regression uses. The snapshot exporter is
scripts/facts/build_offer_pack.py (scope v2), keyed by chain_product_id
via service.pack_facts.compute_offer_pack.

The single pack calculation is service/pack_size.py::canonicalise_pack
(the one canonical implementation, crawler#577). This script is a thin
exporter: it reads chain_products joined to chains (and products for the
EAN), restricts to the eight grocery chains, calls canonicalise_pack
once per listing, and writes:

  facts-20261213/pack.tsv        ean / chain+code / pack_qty / pack_unit /
                                  pack_count / confidence / rule
  facts-20261213/pack-summary.md confusion summary (unknown share,
                                  conflicts with the chain-declared unit)

Grocery chains are the ones in the web repo's categories.ts slug
"namirnice": konzum, lidl, spar, plodine, studenac, tommy, kaufland,
eurospin.

Confidence (crawler#581 guide decision): "unknown" when the canonical
pass resolves no size, "low" when it reports a disagreement between the
name size and the feed quantity/unit, otherwise "high". The "rule" column
is the canonical source token (name, name-slash, quantity, sales-unit…).

Read-only against the snapshot; never writes to it.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

# Allow running as a script from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from service.pack_size import canonicalise_pack  # noqa: E402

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

# Read-only DSN for the frozen pilot snapshot.
SNAPSHOT_DSN = "postgresql:///cjena_scratchdb_pilot_20261212?host=/var/run/postgresql"

QUERY = """
SELECT c.code AS chain,
       cp.code AS code,
       cp.name AS name,
       cp.quantity AS quantity,
       cp.unit AS unit,
       p.ean AS ean
FROM chain_products cp
JOIN chains c ON c.id = cp.chain_id
LEFT JOIN products p ON p.id = cp.product_id
WHERE c.code = ANY($1)
ORDER BY c.code, cp.id
"""


def classify_offer(name: str, quantity: str | None, unit: str | None):
    """Run the canonical pack pass once; return (facts dict).

    facts has pack_qty, pack_unit, pack_count, confidence, rule.
    """
    pack = canonicalise_pack(name, quantity, unit)
    if not pack.trusted:
        return {
            "pack_qty": None,
            "pack_unit": None,
            "pack_count": 1,
            "confidence": "unknown",
            "rule": pack.source or "",
        }
    confidence = "low" if pack.disagreement else "high"
    return {
        # pack_qty is the per-pack quantity (inner_quantity); the total is
        # pack_qty * pack_count (crawler#581 guide: "Total equals quantity x count").
        "pack_qty": pack.inner_quantity,
        "pack_unit": pack.unit_base,
        "pack_count": pack.pack_count,
        "confidence": confidence,
        "rule": pack.source or "",
    }


async def iter_offers(dsn: str = SNAPSHOT_DSN):
    """Yield (chain, code, name, quantity, unit, ean) for every grocery offer."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(QUERY, list(GROCERY_CHAINS))
        for row in rows:
            yield tuple(row)
    finally:
        await conn.close()


def write_pack_tsv(rows, path: Path) -> Counter:
    conf = Counter()
    with path.open("w", encoding="utf-8") as fh:
        fh.write(
            "ean\tchain\tcode\tname\tquantity\tunit\tpack_qty\tpack_unit\t"
            "pack_count\tconfidence\trule\n"
        )
        for chain, code, name, quantity, unit, ean in rows:
            facts = classify_offer(name, quantity, unit)
            conf[facts["confidence"]] += 1
            fh.write(
                f"{ean or ''}\t{chain}\t{code}\t{name}\t{quantity or ''}\t"
                f"{unit or ''}\t"
                f"{facts['pack_qty'] if facts['pack_qty'] is not None else ''}\t"
                f"{facts['pack_unit'] or ''}\t{facts['pack_count']}\t"
                f"{facts['confidence']}\t{facts['rule']}\n"
            )
    return conf


def write_summary(rows, conf: Counter, path: Path) -> None:
    total = sum(conf.values())
    per_chain = defaultdict(Counter)
    for chain, code, name, quantity, unit, ean in rows:
        facts = classify_offer(name, quantity, unit)
        per_chain[chain][facts["confidence"]] += 1
    lines = [
        "# Pack facts summary (GROCERY-2b, crawler#581)",
        "",
        f"Grocery offers classified: {total}",
        "",
        "| confidence | count | share |",
        "|---|---:|---:|",
    ]
    for level in ("high", "low", "unknown"):
        n = conf.get(level, 0)
        share = (Decimal(n) / Decimal(total) * 100) if total else Decimal(0)
        lines.append(f"| {level} | {n} | {share:.1f}% |")
    lines += ["", "| chain | high | low | unknown |", "|---|---:|---:|---:|"]
    for chain in GROCERY_CHAINS:
        c = per_chain[chain]
        lines.append(
            f"| {chain} | {c.get('high', 0)} | {c.get('low', 0)} | "
            f"{c.get('unknown', 0)} |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def _collect(dsn):
    return [r async for r in iter_offers(dsn)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dsn", default=SNAPSHOT_DSN)
    ap.add_argument("--outdir", default="facts-20261213")
    args = ap.parse_args(argv)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    import asyncio

    rows = list(asyncio.run(_collect(args.dsn)))
    conf = write_pack_tsv(rows, outdir / "pack.tsv")
    write_summary(rows, conf, outdir / "pack-summary.md")
    print(f"classified {sum(conf.values())} offers: {dict(conf)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
