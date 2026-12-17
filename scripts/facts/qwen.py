"""Low-priority #625 facts pass. No transaction or facts-head lock during inference."""

from __future__ import annotations

import csv
import json
import subprocess
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from scripts.ai0 import enrich_batch, kind_rules
from scripts.facts.merge import read_overlays
from service.grocery_scope import load_grocery_scope

ZAGREB = ZoneInfo("Europe/Zagreb")
BATCH_SIZE = 5
REQUEST_SECONDS = 60
ENGINE_HOLD = Path.home() / ".config/razbojnice/ENGINE-HOLD"


def local_now() -> datetime:
    return datetime.now(ZAGREB)


def admit() -> bool:
    """Yield to lanes even when engine-load reports spare capacity."""
    if ENGINE_HOLD.exists():
        return False
    try:
        proc = subprocess.run(
            [*enrich_batch.ENGINE_LOAD_CMD, "--json", "--floor", "55"],
            capture_output=True,
            timeout=10,
            check=True,
        )
        load = json.loads(proc.stdout)
        return (
            load["dispatch_ok"] is True
            and all(
                load[key] == 0
                for key in ("running", "http_inflight", "queue", "retracted", "paused")
            )
            and 0 <= load["token_usage"] <= 0.6
            and all(
                load["clauses"][key] is True
                for key in (
                    "c1_queue",
                    "c2_token",
                    "c3_decode",
                    "c4_running_minus_http",
                )
            )
            and not ENGINE_HOLD.exists()
        )
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False


async def candidates(conn) -> list[dict]:
    """One snapshot of all grocery siblings, excluding already published products."""
    rows = await conn.fetch(
        """
        SELECT cp.product_id, cp.id AS chain_product_id, c.code AS chain,
               cp.name, cp.category, p.ean
        FROM public.chain_products cp
        JOIN public.products p ON p.id = cp.product_id
        JOIN public.chains c ON c.id = cp.chain_id
        WHERE c.code = ANY($1::text[])
          AND NOT EXISTS (
              SELECT 1 FROM cjena.product_facts_active f
              WHERE f.product_id = cp.product_id AND f.review_status = 'published'
          )
        ORDER BY cp.product_id, cp.id
        """,
        sorted(load_grocery_scope()),
    )
    # Luna #626 r9 f1: residue() reads off_tags as the OFF-tag classification
    # evidence; candidates() never selected it, so every product looked silent
    # and went to Qwen even when an OFF tag could classify it. Populate it from
    # the local OFF dump (same source as scripts/facts/eval.py).
    try:
        tags_by_ean = kind_rules._load_off_dump()
    except OSError:
        tags_by_ean = {}
    out = []
    for row in rows:
        d = dict(row)
        d["off_tags"] = kind_rules.ean_lookup_tags(
            d.get("ean") or "", tags_by_ean=tags_by_ean
        )
        out.append(d)
    return out


def residue(rows: list[dict], excluded: set[int]) -> list[dict]:
    """One deterministic representative only when every listing is silent."""
    selected: dict[int, dict] = {}
    blocked = set(excluded)
    for row in rows:
        pid = row["product_id"]
        if pid in blocked:
            continue
        cls = kind_rules.classify_offer(
            row["name"] or "",
            category=row.get("category") or "",
            off_tags=row.get("off_tags") or "",
            ean=row.get("ean"),
            include_reason=True,
        )
        if not enrich_batch._is_facts_residue(cls):
            blocked.add(pid)
            selected.pop(pid, None)
        else:
            selected.setdefault(pid, row | cls)
    return list(selected.values())


def _install_overlay(staged: Path, target: Path) -> None:
    """Keep earlier same-day answers even if the cache was restored separately."""
    if target.exists():
        with staged.open(newline="", encoding="utf-8") as fh:
            exported = {row["product_id"] for row in csv.DictReader(fh, delimiter="\t")}
        with (
            target.open(newline="", encoding="utf-8") as src,
            staged.open("a", newline="", encoding="utf-8") as out,
        ):
            writer = csv.DictWriter(
                out,
                fieldnames=enrich_batch._LEAF_TSV_COLUMNS,
                delimiter="\t",
                lineterminator="\n",
                extrasaction="ignore",
            )
            for row in csv.DictReader(src, delimiter="\t"):
                if row["product_id"] not in exported:
                    writer.writerow(row)
    staged.replace(target)


async def fill(
    rows: list[dict],
    directory: Path,
    overrides: dict[int, str],
    *,
    dsn: str | None = None,
) -> None:
    """Process one finite snapshot, keeping unapplied results for refresh."""
    queue = residue(rows, read_overlays(directory).terminal | set(overrides))
    if not queue:
        print("Qwen facts queue empty")
        return
    # Use the same staging DB for #583 town ranking, never its frozen snapshot.
    counts = (
        await enrich_batch._facts_offer_counts([r["product_id"] for r in queue], dsn)
        if dsn
        else {}
    )
    stamp = local_now().strftime("%Y%m%d")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"kind_qwen_{stamp}.tsv"
    # Same-day restarts re-export the full append-only cache. The regular
    # refresh can read the previous complete file until the atomic rename.
    with TemporaryDirectory(dir=directory) as tmp:
        staged = Path(tmp) / target.name
        summary = await enrich_batch.run(
            queue,
            directory / f"qwen-facts-cache-{stamp}",
            mode="facts",
            max_inflight=1,
            request_timeout=REQUEST_SECONDS,
            facts_batch_size=BATCH_SIZE,
            facts_gate=admit,
            facts_tsv=staged,
            offer_counts=counts,
        )
        print(json.dumps(summary, sort_keys=True))
        if summary["processed"] or summary["cached_skipped"]:
            _install_overlay(staged, target)
