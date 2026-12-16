#!/usr/bin/env python3
"""cr#632 (ENRICH-WEB 5): OFF staging coverage report.

Reports the distinct CURRENTLY LISTED grocery-scope products bearing OFF
label facts and a decodable photo (image_url present in the dump; decoding
happens at photo-fetch time), against the numeric targets set by the parent
DECISION on cr#632: >= 90% of the measured #628 union ceilings
(label_facts 11,141 -> target 10,000; photo 23,254 -> target 20,900).

Reuses scripts/enrich/ceiling.py's load_catalogue / scan_off / _weighted —
same catalogue definition (currently listed, 7-day window, grocery scope)
and same freshness quarantine (records edited within 30 days excluded).

Read-only: the DB connection uses the sanctioned read-only DSN and refuses
a writable role; no network, no writes.

Usage:
    uv run python scripts/enrich/off_report.py --dry-run \
        --dsn postgresql://...@127.0.0.1:5432/cjena_stage_grocery \
        --off-dump /path/to/en.openfoodfacts.org.products.csv.gz \
        [--snapshot-date YYYY-MM-DD] [--out report.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path

import asyncpg

from scripts.enrich.ceiling import (
    DEFAULT_OFF_DUMP,
    STATEMENT_TIMEOUT_MS,
    _weighted,
    assert_read_only,
    load_catalogue,
    read_dsn_from_env_file,
    scan_off,
)
from service.grocery_scope import load_grocery_scope

# Parent DECISION on cr#632: targets = >= 90% of the measured #628 union
# ceilings (evidence/qwen-cr-628/CEILING.json, snapshot 2026-12-16).
TARGET_LABEL_FACTS = 10_000
TARGET_PHOTO = 20_900


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="scripts.enrich.off_report",
        description="OFF staging coverage vs the cr#632 targets (read-only).",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        required=True,
        help="required: this script never writes to the DB or the network",
    )
    ap.add_argument(
        "--dsn", default=None, help="read-only DSN (default: audit env file)"
    )
    ap.add_argument(
        "--snapshot-date", default=None, help="ISO snapshot date (default: today)"
    )
    ap.add_argument("--off-dump", type=Path, default=DEFAULT_OFF_DUMP)
    ap.add_argument(
        "--decoded-products",
        type=int,
        default=None,
        help="distinct products with a VERIFIED decodable photo (from the "
        "photo-fetch lane); required to evaluate the photo target",
    )
    ap.add_argument("--out", type=Path, default=None, help="write the JSON report here")
    return ap.parse_args(argv)


async def amain(argv: list[str] | None = None) -> int:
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

    conn = await asyncpg.connect(
        dsn, server_settings={"statement_timeout": str(STATEMENT_TIMEOUT_MS)}
    )
    try:
        await assert_read_only(conn)
        catalogue = await load_catalogue(conn, load_grocery_scope(), snapshot)
    finally:
        await conn.close()

    off_fields, off_stats = scan_off(args.off_dump, catalogue, snapshot)
    label = _weighted(off_fields["label_facts"], catalogue)
    photo = _weighted(off_fields["photo"], catalogue)
    decoded = args.decoded_products

    report = {
        "snapshot_date": snapshot.isoformat(),
        "targets": {"label_facts": TARGET_LABEL_FACTS, "photo": TARGET_PHOTO},
        "label_facts": label,
        # cr#632 Luna r3: the photo target is about DECODABLE photos; the
        # dump scan only proves image_url presence (queue-able). Report both
        # honestly — met.photo requires a verified decode count, which the
        # photo-fetch lane supplies via --decoded-products.
        "photo_url_coverage": photo,
        "photo_target_basis": "image_url presence in the OFF dump (queue-able)",
        "met": {
            "label_facts": label["products"] >= TARGET_LABEL_FACTS,
            # Evaluated only when the fetch lane supplies verified decodes.
            "photo": decoded is not None and decoded >= TARGET_PHOTO,
        },
        "decoded_products": decoded,
        "off_stats": off_stats,
        "note": (
            "photo_url_coverage counts image_url presence in the OFF dump; "
            "the >= 20,900 photo target is about DECODABLE photos, verified "
            "at photo-fetch time — pass --decoded-products once the fetch "
            "lane reports them. Measured #628 union ceilings: label_facts "
            "11,141 products, photo 23,254 products."
        ),
    }
    print(json.dumps(report, indent=2))
    if args.out:
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(amain(argv))


if __name__ == "__main__":
    sys.exit(main())
