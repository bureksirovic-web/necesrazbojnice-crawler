#!/usr/bin/env python3
"""cr#636 (ENRICH-WEB 7): nightly enrichment refresh + coverage scoreboard.

Two artefacts, one nightly run:

1. **Arrival outcomes.** Every catalogue EAN that has no row in the
   ``enrich_outcome`` table gets ONE timestamped TERMINAL outcome:
   ``matched_off`` when the OFF dump carries anything for it under the #632
   freshness rules, ``no_source`` otherwise. Outcomes are never overwritten
   (INSERT ... ON CONFLICT DO NOTHING); reruns are idempotent. Existing
   records refresh on the separate weekly unit (ops/systemd/
   cjena-enrich-refresh.*), which respects the #632 30-day quarantine.
2. **Scoreboard.** ``audit/enrich-coverage.md`` + ``.json``: coverage per
   field (label_facts, photo) and per chain, by count AND listing-weighted,
   against the cr#632 parent-DECISION targets (scripts.enrich.off_report
   TARGET_LABEL_FACTS / TARGET_PHOTO).

Writes: the ``enrich_outcome`` table and the two audit files. Everything
else is read-only. No network; the OFF dump is read from disk.

Usage:
    python -m scripts.enrich nightly --dsn postgresql://... \
        [--off-dump PATH] [--snapshot-date YYYY-MM-DD] \
        [--out-dir audit] [--no-outcomes]
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

from common.barcodes import normalize_barcode
from scripts.enrich.ceiling import (
    DEFAULT_OFF_DUMP,
    LISTED_WINDOW_DAYS,
    read_dsn_from_env_file,
)
from scripts.enrich.off_report import TARGET_LABEL_FACTS, TARGET_PHOTO
from scripts.off_import import dump_midnight_epoch
from service.grocery_scope import load_grocery_scope

# Catalogue rows: one per (chain, ean) with its distinct listing count in
# the 7-day window — the same definition as ceiling._LISTED_SQL, grouped
# per chain so the scoreboard can report per-chain coverage.
_CATALOGUE_SQL = """
WITH scope AS (
    SELECT id, code FROM chains WHERE code = ANY(ARRAY[{chains}]::text[])
),
qualifying AS (
    SELECT DISTINCT cp.chain_id, cp.id AS chain_product_id, cp.product_id
    FROM chain_prices cp_price
    JOIN chain_products cp ON cp.id = cp_price.chain_product_id
    WHERE cp.chain_id IN (SELECT id FROM scope)
      AND cp_price.price_date >= '{snapshot}'::date - {window}::int
      AND cp_price.price_date <= '{snapshot}'::date
)
SELECT s.code AS chain, p.ean AS ean, count(DISTINCT q.chain_product_id) AS listings
FROM products p
JOIN qualifying q ON q.product_id = p.id
JOIN scope s ON s.id = q.chain_id
WHERE p.ean IS NOT NULL
GROUP BY s.code, p.ean
"""

_OUTCOME_DDL = """
CREATE TABLE IF NOT EXISTS enrich_outcome (
    ean        TEXT PRIMARY KEY,
    outcome    TEXT NOT NULL CHECK (outcome IN ('matched_off', 'no_source')),
    decided_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    run_date   DATE NOT NULL
)
"""

_INSERT_CHUNK = 1000


def _psql(dsn: str, sql: str, stdin: bytes | None = None) -> str:
    """One psql invocation, fail closed (non-zero exit raises)."""
    proc = subprocess.run(
        ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-tA", "-c", sql],
        input=stdin,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "").strip())
    return proc.stdout


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def load_catalogue_rows(dsn: str, snapshot: date) -> list[tuple[str, str, int]]:
    """(chain, ean, listings) rows for the grocery scope in the window."""
    chains = ", ".join(_sql_str(c) for c in load_grocery_scope())
    sql = _CATALOGUE_SQL.format(
        chains=chains, snapshot=snapshot.isoformat(), window=LISTED_WINDOW_DAYS
    )
    rows: list[tuple[str, str, int]] = []
    for line in _psql(dsn, sql).splitlines():
        line = line.strip()
        if not line:
            continue
        chain, ean, listings = line.split("|")
        rows.append((chain, ean, int(listings)))
    return rows


def load_outcomes(dsn: str) -> set[str]:
    """EANs already carrying a terminal outcome (missing table = empty)."""
    exists = _psql(
        dsn,
        "SELECT count(*) FROM pg_tables WHERE tablename = 'enrich_outcome'",
    ).strip()
    if exists != "1":
        return set()
    return {
        line.strip()
        for line in _psql(dsn, "SELECT ean FROM enrich_outcome").splitlines()
        if line.strip()
    }


def write_outcomes(dsn: str, rows: list[tuple[str, str]], run_date: date) -> int:
    """Insert terminal outcomes; existing EANs are never overwritten.
    Returns the number of rows actually inserted."""
    _psql(dsn, _OUTCOME_DDL)
    if not rows:
        return 0
    inserted = 0
    for start in range(0, len(rows), _INSERT_CHUNK):
        chunk = rows[start : start + _INSERT_CHUNK]
        values = ", ".join(
            f"({_sql_str(ean)}, {_sql_str(outcome)}, {_sql_str(run_date.isoformat())}::date, "
            f"{_sql_str(run_date.isoformat())}::date::timestamptz)"
            for ean, outcome in chunk
        )
        before = _psql(dsn, "SELECT count(*) FROM enrich_outcome").strip()
        _psql(
            dsn,
            "INSERT INTO enrich_outcome (ean, outcome, run_date, decided_at) VALUES "
            f"{values} ON CONFLICT (ean) DO NOTHING",
        )
        after = _psql(dsn, "SELECT count(*) FROM enrich_outcome").strip()
        inserted += int(after) - int(before)
    return inserted


def scan_off_matched(off_dump: Path, snapshot: date) -> dict[str, set[str]]:
    """Field -> normalized EANs the OFF dump carries for them, under the
    #632 freshness rules (records edited within 30 days of the snapshot,
    and records with missing/malformed/future timestamps, are excluded —
    exactly the off_import quarantine). Duplicate codes: the first
    eligible row wins, as in off_import."""
    dump_midnight = dump_midnight_epoch(snapshot.isoformat())
    fields: dict[str, set[str]] = {"label_facts": set(), "photo": set()}
    seen: set[str] = set()
    with gzip.open(off_dump, "rt", encoding="utf-8", errors="replace") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            code = normalize_barcode((row.get("code") or "").strip())
            if not code or code in seen:
                continue
            raw_ts = (row.get("last_modified_t") or "").strip()
            try:
                ts = int(raw_ts)
            except ValueError:
                ts = None
            if ts is None or ts > dump_midnight or ts > dump_midnight - 30 * 86400:
                continue  # quarantined: missing/malformed/future/recent
            seen.add(code)
            # Same field definition as ceiling.scan_off (Luna r1):
            # label_facts == ingredients_text present.
            if (row.get("ingredients_text") or "").strip():
                fields["label_facts"].add(code)
            # Importer parity (Luna r1): image_front_url first, then
            # image_url — the same fallback off_import uses.
            if (row.get("image_front_url") or "").strip() or (
                row.get("image_url") or ""
            ).strip():
                fields["photo"].add(code)
    return fields


def classify_arrivals(
    existing: set[str], catalogue_eans: set[str], off_matched: set[str]
) -> list[tuple[str, str]]:
    """(ean, outcome) for every catalogue EAN without a terminal outcome."""
    out = []
    for ean in sorted(catalogue_eans - existing):
        outcome = (
            "matched_off" if normalize_barcode(ean) in off_matched else "no_source"
        )
        out.append((ean, outcome))
    return out


def build_scoreboard(
    catalogue_rows: list[tuple[str, str, int]],
    off_fields: dict[str, set[str]],
    snapshot: date,
) -> dict:
    """Per-field and per-chain coverage, by count and listing-weighted."""
    # Catalogue EANs are raw DB values; OFF match sets are normalized —
    # key the listings by the normalized barcode so leading-zero EANs match.
    # Catalogue EANs are raw DB values; OFF match sets are normalized —
    # key the listings by the normalized barcode so leading-zero EANs match
    # (Luna r1: globally AND per chain).
    listings_by_ean: dict[str, int] = {}
    norm_ean_by_chain: dict[str, set[str]] = {}
    for chain, ean, listings in catalogue_rows:
        norm = normalize_barcode(ean) or ean
        listings_by_ean[norm] = listings_by_ean.get(norm, 0) + listings
        norm_ean_by_chain.setdefault(chain, set()).add(norm)
    catalogue_eans = set(listings_by_ean)

    def _block(matched: set[str], chain: str | None = None) -> dict:
        if chain is not None:
            hit = matched & norm_ean_by_chain.get(chain, set())
            listings = sum(
                lst
                for c, e, lst in catalogue_rows
                if c == chain and (normalize_barcode(e) or e) in hit
            )
        else:
            hit = matched & catalogue_eans
            listings = sum(listings_by_ean[e] for e in hit)
        return {"products": len(hit), "listings": listings}

    per_chain: dict[str, dict] = {}
    for chain in sorted({c for c, _e, _l in catalogue_rows}):
        per_chain[chain] = {
            "label_facts": _block(off_fields["label_facts"], chain),
            "photo": _block(off_fields["photo"], chain),
            "listings_total": sum(lst for c, _e, lst in catalogue_rows if c == chain),
        }

    label = _block(off_fields["label_facts"])
    photo = _block(off_fields["photo"])
    return {
        "snapshot_date": snapshot.isoformat(),
        "targets": {"label_facts": TARGET_LABEL_FACTS, "photo": TARGET_PHOTO},
        "label_facts": label,
        "photo_url_coverage": photo,
        "photo_target_basis": "image_url presence in the OFF dump (queue-able)",
        "met": {
            "label_facts": label["products"] >= TARGET_LABEL_FACTS,
            # The photo target is about DECODABLE photos (cr#632 Luna r3);
            # the dump scan only proves image_url presence.
            "photo": False,
        },
        "catalogue_products": len(catalogue_eans),
        "per_chain": per_chain,
    }


def write_scoreboard(out_dir: Path, report: dict) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "enrich-coverage.json"
    md_path = out_dir / "enrich-coverage.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    lines = [
        "# Enrichment coverage scoreboard",
        "",
        f"Snapshot: {report['snapshot_date']} · catalogue products: "
        f"{report['catalogue_products']:,}",
        "",
        "| Field | Products | Listings | Target | Met |",
        "|---|---|---|---|---|",
        (
            f"| label_facts | {report['label_facts']['products']:,} "
            f"| {report['label_facts']['listings']:,} "
            f"| {TARGET_LABEL_FACTS:,} "
            f"| {'yes' if report['met']['label_facts'] else 'no'} |"
        ),
        (
            f"| photo (URL-queued) | {report['photo_url_coverage']['products']:,} "
            f"| {report['photo_url_coverage']['listings']:,} "
            f"| {TARGET_PHOTO:,} (decodable, verified at fetch) "
            f"| pending decode count |"
        ),
        "",
        "| Chain | label_facts | photo | listings |",
        "|---|---|---|---|",
    ]
    for chain, block in report["per_chain"].items():
        lines.append(
            f"| {chain} | {block['label_facts']['products']:,} "
            f"| {block['photo']['products']:,} "
            f"| {block['listings_total']:,} |"
        )
    lines.append("")
    lines.append(
        "_Photo target basis: image_url presence in the OFF dump; the "
        "≥ 20,900 target counts DECODABLE photos verified at fetch time._"
    )
    md_path.write_text("\n".join(lines) + "\n")
    return md_path, json_path


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="scripts.enrich.nightly",
        description="Nightly arrival outcomes + coverage scoreboard (cr#636).",
    )
    ap.add_argument("--dsn", default=None, help="DSN (default: audit env file)")
    ap.add_argument("--off-dump", type=Path, default=DEFAULT_OFF_DUMP)
    ap.add_argument("--snapshot-date", default=None)
    ap.add_argument("--out-dir", type=Path, default=Path("audit"))
    ap.add_argument(
        "--no-outcomes",
        action="store_true",
        help="scoreboard only; do not write enrich_outcome rows",
    )
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    dsn = args.dsn or read_dsn_from_env_file()
    if not dsn:
        print(
            "error: no DSN (pass --dsn or set it in the audit env file)",
            file=sys.stderr,
        )
        return 2
    snapshot = (
        date.fromisoformat(args.snapshot_date) if args.snapshot_date else date.today()
    )
    try:
        catalogue_rows = load_catalogue_rows(dsn, snapshot)
        off_fields = scan_off_matched(args.off_dump, snapshot)
        catalogue_eans = {e for _c, e, _l in catalogue_rows}
        off_matched = off_fields["label_facts"] | off_fields["photo"]
        inserted = 0
        if not args.no_outcomes:
            existing = load_outcomes(dsn)
            rows = classify_arrivals(existing, catalogue_eans, off_matched)
            inserted = write_outcomes(dsn, rows, snapshot)
        report = build_scoreboard(catalogue_rows, off_fields, snapshot)
        md_path, json_path = write_scoreboard(args.out_dir, report)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "snapshot_date": snapshot.isoformat(),
                "catalogue_products": len(catalogue_eans),
                "outcomes_inserted": inserted,
                "scoreboard": [str(md_path), str(json_path)],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
