"""cr#588 (GROCERY Q3·D): defect-loop triage — product overrides, not word lists.

Each failed acceptance task is sorted into exactly one bucket:

- ``facts``   — a product defect: the product_id is known but its leaf is
  missing or wrong (fix with a ``data/facts_overrides.tsv`` row).
- ``intent``  — the query is misread: no product match at all (query-intent
  rule territory, ``data/query_intent.yaml``).
- ``ranking`` — facts correct, ordering wrong (ranking/price logic).
- ``web``     — presentation-only: no data defect (frontend).

CLI: ``python3 scripts/facts/triage.py <tasks.tsv>`` prints the four groups.
A task row needs ``task`` plus any of ``product_id``, ``leaf``, ``query``,
``defect``; ``defect`` may be one of facts/intent/ranking/web to force a
bucket (the sort is deterministic otherwise).
"""

from __future__ import annotations

import csv
import sys


def _bucket(task: dict) -> str:
    forced = (task.get("defect") or "").strip().lower()
    if forced in ("facts", "intent", "ranking", "web"):
        return forced
    leaf = (task.get("leaf") or "").strip()
    pid = (task.get("product_id") or "").strip()
    if pid and not leaf:
        return "facts"
    # Luna PR #617 round 3: a known product whose leaf is present but WRONG
    # (expected_leaf given and different) is a facts defect, not presentation.
    expected = (task.get("expected_leaf") or "").strip()
    if pid and leaf and expected and expected != leaf:
        return "facts"
    if not pid and (task.get("query") or "").strip():
        return "intent"
    if (
        pid
        and leaf
        and (task.get("reason") or "").strip() in ("order", "ranking", "cheapest")
    ):
        return "ranking"
    # Luna PR #617: a product with a known, correct leaf and no explicit
    # defect is presentation-only by default — never silently ranking.
    return "web"


def triage(tasks: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {
        "facts": [],
        "intent": [],
        "ranking": [],
        "web": [],
    }
    for task in tasks:
        groups[_bucket(task)].append(task)
    return groups


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: triage.py <tasks.tsv>", file=sys.stderr)
        return 2
    tasks = list(csv.DictReader(open(args[0], encoding="utf-8"), delimiter="\t"))
    groups = triage(tasks)
    for name in ("facts", "intent", "ranking", "web"):
        print(f"== {name} ({len(groups[name])}) ==")
        for t in groups[name]:
            print(
                f"  {t.get('task', '?')}: {t.get('query', '')} pid={t.get('product_id', '')} leaf={t.get('leaf', '')}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
