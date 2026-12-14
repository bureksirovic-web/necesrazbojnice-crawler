"""cr#582 (GROCERY F3·D): the leaf/kind gold gate.

Scores the frozen hand-labelled gold sample against the rule+OFF classifier.
Acceptance (cr#582): ``uv run python scripts/facts/eval.py --gold leaf-gold.tsv
--min-precision 0.95`` passes. Unknown stays unknown: abstains count as coverage
misses, never precision hits.
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

# Allow `python scripts/facts/eval.py` (script dir on sys.path, not repo root).
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ai0.kind_rules import (  # noqa: E402
    JOB,
    _load_off_dump,
    classify_offer,
    ean_lookup_tags,
    score_gold,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gold", required=True, help="gold TSV (leaf-gold.tsv)")
    parser.add_argument("--min-precision", type=float, default=0.95)
    args = parser.parse_args(argv)

    gold_path = Path(args.gold)
    if not gold_path.exists():
        gold_path = JOB / "facts-20261213" / args.gold

    gold: list[dict] = []
    with gold_path.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            gold.append(row)
    if len(gold) < 300:
        print(f"FAIL: gold sample has {len(gold)} rows, need >=300", file=sys.stderr)
        return 1

    tags_by_ean = _load_off_dump()
    classified = []
    for g in gold:
        off_tags = ean_lookup_tags(g.get("ean", ""), tags_by_ean=tags_by_ean)
        got = classify_offer(
            g["name"], category=g.get("category", ""), off_tags=off_tags
        )
        classified.append({"chain": g["chain"], "name": g["name"], **got})

    stats = score_gold(classified, gold)
    print(
        f"gold={stats['gold_rows']} classified={stats['classified']} "
        f"correct={stats['correct']} precision={stats['precision']:.4f} "
        f"coverage={stats['coverage']:.4f}"
    )
    if stats["classified"] == 0:
        print("FAIL: nothing classified", file=sys.stderr)
        return 1
    if stats["precision"] < args.min_precision:
        print(f"FAIL: precision < {args.min_precision}", file=sys.stderr)
        return 1
    print("OK: precision >= gate, coverage nonzero")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
