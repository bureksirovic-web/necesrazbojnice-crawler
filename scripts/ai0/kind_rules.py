"""cr#582 (GROCERY-2c): kind/leaf/fresh-vs-processed for grocery offers.

One classifier for the whole pipeline (owner 13.12 groceries-only): a
grocery offer (name + retailer category + Open Food Facts tags by EAN) is
classified into the taxonomy_v1 leaf, a kind (food/drink/household/cosmetic/
other) and fresh-vs-processed — filled once at import into product_facts
(cr#577/#580), never re-guessed per screen.

Pipeline (all read-only):
  iter_offers()      — grocery offers from the frozen snapshot
                       (cjena_scratchdb_pilot_20261212, local socket);
  load_off_tags()    — EAN -> categories_tags from the LOCAL gzip OFF dump
                       (no network downloads); invalid/internal EANs get ""
                       via scripts.off_import.ean_check_digit_ok;
  classify_offer()   — taxonomy rules first (service/category_classifier +
                       scripts.ai0.category_batch.Classifier: retailer/OFF
                       conflict handling, rule confidence 0.8, OFF 0.9),
                       abstain -> unknown stays unknown, never guessed;
  write_tsv()/score_gold()/main() — job artifacts under
                       facts-20261213/ (kind_gold.tsv frozen by hand,
                       kind_rules.tsv produced here) and the --verify gate:
                       >=95% exact classified precision, nonzero coverage.

Freeze compliance: no new word lists in search-relevance.ts /
basket-lines.ts / v2.py / basket_lines.py / listing_queries.py /
search_relevance.py; classification delegates 100% to data/taxonomy.yaml +
data/off_map.yaml.

Input locations (crawler#582): the snapshot DSN, OFF dump and job dir are
configurable so this runs off this machine — env CJENA_FACTS_SNAPSHOT_DSN /
CJENA_FACTS_OFF_DUMP / CJENA_FACTS_JOB_DIR, or --dsn / --off-dump on the CLI.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import os
import sys
from pathlib import Path
from typing import Any, AsyncIterator

import yaml

from scripts.ai0.category_batch import WEAK_PARENTS, Classifier
from scripts.off_import import ean_check_digit_ok
from service.grocery_scope import load_grocery_scope

REPO = Path(__file__).resolve().parents[2]
# Input locations are configurable so the classifier/eval runs outside this
# machine (crawler#582 Luna round). Defaults are the frozen-snapshot rig paths;
# override with CJENA_FACTS_JOB_DIR / CJENA_FACTS_OFF_DUMP /
# CJENA_FACTS_SNAPSHOT_DSN, or pass --dsn / --off-dump on the command line.
JOB = Path(
    os.environ.get(
        "CJENA_FACTS_JOB_DIR", "/home/tomi/Research/jobs/2026-12-06-cjena-hr"
    )
)
OFF_DUMP = Path(
    os.environ.get(
        "CJENA_FACTS_OFF_DUMP",
        str(JOB / "off-data" / "en.openfoodfacts.org.products.csv.gz"),
    )
)
SNAPSHOT_DSN = os.environ.get(
    "CJENA_FACTS_SNAPSHOT_DSN",
    "postgresql:///cjena_scratchdb_pilot_20261212?host=/run/postgresql",
)

# Grocery scope (epic cr#577 scope v2 ruling 4): the API registry's grocery
# chains minus pet, fuel and kiosk chains, incl. Boso and NTL. Loaded through
# the production loader so malformed scope is rejected everywhere (cr#607).
GROCERY_CHAINS = tuple(load_grocery_scope())

# Leaves whose parent marks the product fresh/unprocessed.
FRESH_PARENTS = {"voce_povrce"}
# Verified fresh (raw) meat/fish leaves. Any other meso leaf is processed
# (Luna PR #600 round 5: processed meats must not inherit meso's freshness).
FRESH_LEAVES = {
    "mlijeko.svjeze",
    "meso.piletina",
    "meso.puretina",
    "meso.svinjetina",
    "meso.junetina",
    "meso.mljeveno",
    "riba.svjeza",
}
# Leaves under a fresh parent that are actually processed (canned fish).
FRESH_EXEMPT = {"riba.konzerva"}

# kind mapping from taxonomy leaf metadata.
KIND_BY_PARENT = {"pica": "drink", "alkohol": "drink", "ljubimci": "other"}


def _load_taxonomy() -> tuple[list[dict[str, Any]], dict[str, str], dict[str, dict]]:
    taxonomy = yaml.safe_load(
        (REPO / "data" / "taxonomy.yaml").read_text(encoding="utf-8")
    )
    off_map = yaml.safe_load(
        (REPO / "data" / "off_map.yaml").read_text(encoding="utf-8")
    )
    leaves = taxonomy["leaves"]
    by_id = {leaf["id"]: leaf for leaf in leaves}
    return leaves, off_map, by_id


_LEAVES, _OFF_MAP, _BY_ID = _load_taxonomy()
_CLASSIFIER = Classifier(_LEAVES, _OFF_MAP)


def kind_of_leaf(leaf_id: str | None) -> str | None:
    """food / drink / household / cosmetic / other; None when unknown."""
    if leaf_id is None:
        return None
    leaf = _BY_ID.get(leaf_id)
    if leaf is None:
        return None
    flags = set(leaf.get("flags", ()))
    parent = leaf.get("parent", "")
    if parent in KIND_BY_PARENT:
        return KIND_BY_PARENT[parent]
    if "non_food" in flags:
        return "cosmetic" if parent == "kozmetika" else "household"
    return "food"


def fresh_of_leaf(leaf_id: str | None) -> bool | None:
    """True fresh/unprocessed, False processed, None unknown — never guessed."""
    if leaf_id is None:
        return None
    leaf = _BY_ID.get(leaf_id)
    if leaf is None:
        return None
    if leaf_id in FRESH_EXEMPT:
        return False
    if leaf_id in FRESH_LEAVES:
        return True
    flags = set(leaf.get("flags", ()))
    if "non_food" in flags:
        return None  # fresh/processed is not meaningful for non-food
    return leaf.get("parent") in FRESH_PARENTS


def classify_offer(
    name: str,
    *,
    category: str = "",
    off_tags: str = "",
    ean: str | None = None,
    include_reason: bool = False,
) -> dict[str, Any]:
    """Classify one offer. Returns leaf/fresh/kind/source/confidence/review_status.

    Agreement rule (epic cr#577 scope v2 ruling 1): rule + (OFF or retailer
    category) publishes; rule ALONE in a weak parent (voce_povrce, meso) is
    unknown; conflicts and ambiguity abstain (leaf None) — unknown stays
    unknown, never guessed. Rule confidence 0.8, OFF 0.9.
    """
    leaf, source, confidence, _reason = _CLASSIFIER(name, category, off_tags)
    review = "published"
    if leaf is not None and source == "rule" and not category.strip():
        parent = _BY_ID[leaf].get("parent", "")
        if parent in WEAK_PARENTS:
            # Rule alone (no OFF, no retailer category) in a weak parent:
            # no corroboration -> unknown.
            leaf = None
            confidence = 0
            review = "unknown"
    elif leaf is None:
        confidence = 0
        review = "unknown"
    return {
        **({"classifier_reason": _reason} if include_reason else {}),
        "leaf": leaf,
        "fresh": fresh_of_leaf(leaf),
        "kind": kind_of_leaf(leaf),
        "source": source or "",
        "confidence": confidence,
        "review_status": review,
        "ean": ean,
    }


def ean_lookup_tags(ean: str, *, tags_by_ean: dict[str, str]) -> str:
    """OFF categories_tags for a VALID EAN; "" for invalid/internal/missing.

    Only standard GTINs with a correct GS1 check digit are looked up
    (scripts.off_import.ean_check_digit_ok); chain-internal codes like
    "studenac:000001" never match an OFF record.
    """
    if not ean_check_digit_ok(ean):
        return ""
    return tags_by_ean.get(ean.strip(), "")


def load_off_tags(ean: str | None, *, tags_by_ean: dict[str, str] | None = None) -> str:
    """Convenience wrapper: tags for one EAN (loads the local dump once)."""
    if tags_by_ean is None:
        tags_by_ean = _load_off_dump()
    return ean_lookup_tags(ean or "", tags_by_ean=tags_by_ean)


_OFF_CACHE: dict[str, str] | None = None


def _load_off_dump() -> dict[str, str]:
    """EAN -> categories_tags from the local gzip OFF dump (no network)."""
    global _OFF_CACHE
    if _OFF_CACHE is not None:
        return _OFF_CACHE
    tags: dict[str, str] = {}
    with gzip.open(OFF_DUMP, "rt", encoding="utf-8") as fh:
        reader = csv.reader(fh, delimiter="\t")
        header = next(reader)
        ci, ti = header.index("code"), header.index("categories_tags")
        for row in reader:
            if len(row) > ci:
                ean = row[ci].strip()
                if ean:
                    tags[ean] = row[ti].strip() if len(row) > ti else ""
    _OFF_CACHE = tags
    return tags


async def iter_offers(
    dsn: str = SNAPSHOT_DSN, limit: int | None = None
) -> AsyncIterator[dict]:
    """Grocery offers from the frozen snapshot (READ-ONLY)."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            query = (
                "SELECT cp.product_id AS product_id, cp.id AS chain_product_id, "
                "p.ean AS ean, ch.code AS chain, cp.name AS name, "
                "COALESCE(cp.category, '') AS category "
                "FROM public.chain_products cp "
                "JOIN public.products p ON p.id = cp.product_id "
                "JOIN public.chains ch ON ch.id = cp.chain_id "
                "WHERE ch.code = ANY($1::text[]) "
                "ORDER BY cp.id"
            )
            if limit is not None:
                query += f" LIMIT {int(limit)}"
            async for row in conn.cursor(query, list(GROCERY_CHAINS)):
                yield dict(row)
    finally:
        await conn.close()


def write_tsv(path: Path, rows: list[dict], columns: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=columns, delimiter="\t", lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(rows)


def score_gold(classified: list[dict], gold: list[dict]) -> dict[str, Any]:
    """Exact classified precision over the gold sample.

    A gold row counts as classified when the classifier produced a leaf;
    correct means leaf AND fresh AND kind all match the frozen gold label.
    Unknown gold rows the classifier abstained on are reported as coverage
    misses, not precision hits.
    """
    gold_by_key = {(g["chain"], g["name"]): g for g in gold}
    classified_rows = [c for c in classified if c["leaf"] is not None]
    correct = 0
    for row in classified_rows:
        g = gold_by_key.get((row["chain"], row["name"]))
        if g is None:
            continue

        # fresh is tri-state; gold stores it as "True"/"False"/"None"/"" —
        # normalise both sides to the string "None" for the unknown state.
        def _norm_fresh(v):
            if v is None or v == "" or v == "None":
                return "None"
            return str(v)

        if (
            row["leaf"] == g["gold_leaf"]
            and _norm_fresh(row["fresh"]) == _norm_fresh(g["gold_fresh"])
            and row["kind"] == g["gold_kind"]
        ):
            correct += 1
    precision = correct / len(classified_rows) if classified_rows else 0.0
    coverage = len(classified_rows) / len(gold) if gold else 0.0
    return {
        "gold_rows": len(gold),
        "classified": len(classified_rows),
        "correct": correct,
        "precision": precision,
        "coverage": coverage,
    }


async def _produce(limit: int | None, dsn: str = SNAPSHOT_DSN) -> list[dict]:
    """Classify the snapshot's grocery offers (read-only) into rows."""
    tags_by_ean = _load_off_dump()
    rows = []
    async for offer in iter_offers(dsn=dsn, limit=limit):
        off_tags = ean_lookup_tags(offer["ean"] or "", tags_by_ean=tags_by_ean)
        got = classify_offer(
            offer["name"],
            category=offer["category"],
            off_tags=off_tags,
            ean=offer["ean"],
        )
        rows.append(
            {
                "product_id": offer["product_id"],
                "chain_product_id": offer["chain_product_id"],
                "ean": offer["ean"],
                "chain": offer["chain"],
                "name": offer["name"],
                "category": offer["category"],
                "off_tags": off_tags,
                **got,
            }
        )
    return rows


def dedupe_by_product(rows: list[dict]) -> list[dict]:
    """Collapse leaf.tsv rows to one per product_id (Luna PR #600 round 3).

    The fill contract keys leaf.tsv by product_id, but _produce emits one row
    per chain product, so the same product_id can appear with conflicting
    classifications. Deduplicate: keep the first row per product_id; when the
    group's (leaf, fresh, kind) labels differ, collapse the classification to
    unknown (source "conflict-unknown") rather than pick a winner.
    """
    by_pid: dict[int, list[dict]] = {}
    for row in rows:
        by_pid.setdefault(row["product_id"], []).append(row)
    out: list[dict] = []
    for group in by_pid.values():
        row = dict(group[0])
        labels = {(g["leaf"], g["fresh"], g["kind"]) for g in group}
        if len(labels) > 1:
            row["leaf"] = None
            row["fresh"] = None
            row["kind"] = None
            row["source"] = "conflict-unknown"
            # Luna PR #600 round 4: a collapsed conflict must not keep the
            # first row's published status or confidence.
            row["review_status"] = "unknown"
            row["confidence"] = 0
            row["review_status"] = "unknown"
            row["confidence"] = 0
        out.append(row)
    return out


def main(argv: list[str] | None = None) -> int:
    global OFF_DUMP
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--verify", action="store_true", help="run the quality gate")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--dsn", default=SNAPSHOT_DSN, help="snapshot DSN (read-only)")
    parser.add_argument(
        "--off-dump", default=str(OFF_DUMP), help="OFF products CSV(.gz)"
    )
    args = parser.parse_args(argv)

    OFF_DUMP = Path(args.off_dump)
    gold_path = JOB / "facts-20261213" / "kind_gold.tsv"
    rules_path = JOB / "facts-20261213" / "leaf.tsv"

    if not args.verify:
        rows = asyncio.run(_produce(args.limit, dsn=args.dsn))
        rows = dedupe_by_product(rows)
        write_tsv(
            rules_path,
            rows,
            [
                "product_id",
                "chain_product_id",
                "ean",
                "chain",
                "name",
                "category",
                "off_tags",
                "leaf",
                "fresh",
                "kind",
                "source",
                "confidence",
                "review_status",
            ],
        )
        print(f"wrote {len(rows)} rows -> {rules_path}")
        return 0

    # --verify: classify the frozen gold sample and score it.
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
    if stats["precision"] < 0.95:
        print("FAIL: precision < 0.95", file=sys.stderr)
        return 1
    print("OK: precision >= 0.95, coverage nonzero")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
