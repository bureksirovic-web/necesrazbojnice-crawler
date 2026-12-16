#!/usr/bin/env python3
"""Dry run for the photo store (issue #388, epic #306).

Proves the shared photo helper end-to-end on a batch of real EANs:

1. Resolves each EAN's Open Food Facts product image (the ``x:image`` meta
   on the OFF product page) — robots.txt honoured, <= 1 req/s per host,
   generic User-Agent, via crawler.store.locator.LocatorHttp.
2. Downloads + stores the image and its 320 px WebP thumbnail under
   PHOTO_ROOT (default /mnt/e/cjena/photos), appending to progress.jsonl.
3. Writes one ``product_photo`` row per stored photo to the STAGING database
   (default cjena_facts_konzum), creating the table idempotently.
4. Prints per-source counts.
5. Prints photo coverage — EANs with a photo over priced EANs, overall and
   for the top-1000 (issue #306 AC4). The top-1000 ranking is the binding
   DECISION (parent, Claude 16.12): EANs ordered by the number of distinct
   chains with a price observation in the last 30 days (window ends at the
   run date), ties broken by the most recent observation, then the lower
   EAN. Both queries are pure SELECTs against the read-only live DB
   (CJENA_RO_DSN / --ro-dsn); with no DSN the coverage line is reported as
   unavailable. Exits NONZERO when fewer than the requested photos
   (``--limit``, default 50) are stored or indexed (guide at c7ea4a77).

Safety (issue #388 constraints):
* Writes ONLY to the staging DB (cjena_facts_konzum) — never prod ``cjena``,
  never a 5432 TCP connection to prod. The staging table is additive
  (CREATE TABLE IF NOT EXISTS); the local user has CREATE on schema public,
  so no admin rights are needed. Prod DDL ships separately as
  service/db/migrations/2026-12-11_product_photo.sql via the normal release.
* Writes image files ONLY under PHOTO_ROOT — never in the repo, never /tmp.
* Never re-hosts chain photos here: this dry run exercises the OFF source.
  Chain-page photo resolution is the job of #307/#308/#310/#312.

Usage:
    uv run python scripts/photo_store_dryrun.py --limit 50
    uv run python scripts/photo_store_dryrun.py --limit 50 --dry-db   # no staging write

The ``--dry-db`` flag runs the fetch + file store but skips the staging DB
write (useful to rehearse without touching staging).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import asyncpg  # noqa: E402

from crawler.store.locator import LocatorError, LocatorHttp  # noqa: E402
from crawler.store.photo_store import (  # noqa: E402
    OFF_SOURCE,
    PRODUCT_PHOTO_DDL,
    PHOTO_UPSERT_SQL,
    PhotoStore,
    PhotoStoreError,
    _VALID_EXTENSIONS,
    _file_sha256,
    _is_valid_image,
    is_valid_ean,
    is_valid_source,
    off_licence_from_metadata,
    original_path,
    thumb_path,
    validate_photo_root,
)

OFF_PRODUCT_URL = "https://world.openfoodfacts.org/product/{ean}"

#: Top-1000 ranking (binding DECISION, parent Claude 16.12): EANs ordered
#: by the number of DISTINCT chains with a price observation in the last 30
#: days (window ends at the run date — CURRENT_DATE at query time), ties
#: broken by the most recent observation, then the lower EAN. Pure SELECT
#: against the read-only live DB (products/chain_products/prices per
#: service/db/psql.sql; chain membership is chain_products.chain_id and
#: the EAN lives in chain_products.code). LIMIT is parameterised so the
#: same query serves --limit N over the rest of the priced catalogue after
#: the top-1000 run passes.
TOP1000_EANS_SQL = """
    SELECT cp.code AS ean,
           COUNT(DISTINCT cp.chain_id) AS chain_count,
           MAX(p.price_date) AS last_seen
    FROM prices p
    JOIN chain_products cp ON cp.id = p.chain_product_id
    WHERE p.price_date >= CURRENT_DATE - 30
    GROUP BY cp.code
    ORDER BY chain_count DESC, last_seen DESC, ean ASC
    LIMIT $1
"""

#: Denominator for the overall coverage line: the DISTINCT EANs with at
#: least one price observation in the same 30-day window. Pure SELECT.
PRICED_EANS_SQL = """
    SELECT DISTINCT cp.code
    FROM prices p
    JOIN chain_products cp ON cp.id = p.chain_product_id
    WHERE p.price_date >= CURRENT_DATE - 30
"""


def coverage_counts(photo_eans: set[str], priced_eans: set[str]) -> tuple[int, int]:
    """``(priced EANs with a photo, priced EANs)`` — issue #306 AC4.

    The numerator counts DISTINCT priced EANs that have a photo: an EAN
    stored from several sources counts ONCE (guide edge case), and a photo
    for an EAN outside the priced window never inflates coverage.
    """
    return (len(photo_eans & priced_eans), len(priced_eans))


def _stored_pair_is_valid(path: Path, thumb: Path, sha256: str) -> bool:
    """A cache hit can still have a readable header but truncated pixels."""
    try:
        return (
            _file_sha256(path) == sha256
            and _is_valid_image(path)
            and _is_valid_image(thumb)
        )
    except OSError:
        return False


def stored_progress_eans(root: Path) -> set[str]:
    """Logged EANs with an intact original and thumbnail from the same source."""
    root = root.resolve()
    log = root / "progress.jsonl"
    eans: set[str] = set()
    try:
        with open(log, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict) or not all(
                    isinstance(record.get(key), str)
                    for key in ("ean", "source", "path", "thumb", "sha256")
                ):
                    continue
                ean, source = record["ean"], record["source"]
                if ean in eans or not is_valid_ean(ean) or not is_valid_source(source):
                    continue
                # Only read the store's own paths, never arbitrary log targets.
                path, thumb = Path(record["path"]), Path(record["thumb"])
                if (
                    path.suffix in _VALID_EXTENSIONS
                    and path == original_path(root, source, ean, path.suffix)
                    and thumb == thumb_path(root, ean, source)
                    and _stored_pair_is_valid(path, thumb, record["sha256"])
                ):
                    eans.add(ean)
    except OSError:
        return set()
    return eans


def coverage_line(n_photo: int, n_priced: int) -> str:
    """One coverage line, ``x/y (pct%)``; zero priced EANs reports ``0/0``
    without a division error (guide edge case)."""
    if n_priced == 0:
        return "0/0 (no priced EANs in the 30-day window)"
    return f"{n_photo}/{n_priced} ({100.0 * n_photo / n_priced:.1f}%)"


async def fetch_coverage_sets(ro_dsn: str) -> tuple[set[str], set[str]]:
    """Pure-SELECT coverage inputs from the read-only live DB.

    Returns ``(priced_eans, top1000_eans)``: every EAN with a price
    observation in the 30-day window (the overall denominator) and the
    top-1000 EANs in the DECISION's ranking order (a set; the order is
    only needed if a future run scans it).
    """
    conn = await asyncpg.connect(ro_dsn)
    try:
        priced_rows = await conn.fetch(PRICED_EANS_SQL)
        top_rows = await conn.fetch(TOP1000_EANS_SQL, 1000)
    finally:
        await conn.close()
    return (
        {row["code"] for row in priced_rows},
        {row["ean"] for row in top_rows},
    )


class _OFFMetaParser(HTMLParser):
    """Pull the product-image and licence URLs out of an OFF product page.

    The page carries the product image in ``<meta name="x:image">`` (og:image
    is sometimes the OFF logo, not the product image — issue #388 probe
    2026-12-11) and the image licence in ``<meta itemprop="license">``.

    Matching is done with an HTML parser, NOT regex: attribute names are
    compared case-insensitively (HTMLParser lower-cases them and we lower-case
    the values) and any quoting style is accepted. The old double-quoted,
    lower-case-only regexes silently reported "no image" for valid
    single-quoted or differently-cased attributes (Luna FIX round 5, PR #395
    finding 2). Attribute order is irrelevant to a parser.
    """

    def __init__(self) -> None:
        super().__init__()
        self.image_url: str | None = None
        self.licence_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        attr = {name.lower(): (value or "") for name, value in attrs}
        content = attr.get("content", "")
        if not content:
            return
        if attr.get("name", "").lower() == "x:image" and self.image_url is None:
            self.image_url = content
        if attr.get("itemprop", "").lower() == "license" and self.licence_url is None:
            self.licence_url = content


def parse_off_meta(html: str) -> tuple[str | None, str | None]:
    """Return ``(image_url, licence_url)`` parsed from an OFF product page;
    either is None when the page does not carry that meta."""
    parser = _OFFMetaParser()
    parser.feed(html)
    return parser.image_url, parser.licence_url


def resolve_off_metadata(ean: str, http: LocatorHttp) -> tuple[str, str | None] | None:
    """Return ``(image_url, licence_url)`` for ``ean``, or None if OFF has no
    image for it.

    Fetches the OFF product page (robots + throttle enforced by LocatorHttp)
    and parses the ``x:image`` and ``license`` metas. A 404 / no-image page
    yields None. The licence URL is the image's ACTUAL licence metadata, used
    downstream so the stored version is never hardcoded (Luna FIX round 5,
    PR #395 finding 1).
    """
    url = OFF_PRODUCT_URL.format(ean=ean)
    try:
        resp = http.get(url)
    except LocatorError as exc:
        print(f"  {ean}: page fetch failed ({exc})", file=sys.stderr)
        return None
    if resp.status_code != 200:
        return None
    image_url, licence_url = parse_off_meta(resp.text)
    if image_url is None:
        return None
    return image_url, licence_url


def resolve_off_image_url(ean: str, http: LocatorHttp) -> str | None:
    """Return the OFF product-image URL for ``ean``, or None if OFF has none.

    Thin wrapper over :func:`resolve_off_metadata` for callers that only need
    the image URL.
    """
    result = resolve_off_metadata(ean, http)
    return result[0] if result is not None else None


def read_eans(csv_path: Path, limit: int | None) -> list[str]:
    """Valid, deduped EANs from the enrichment CSV (barcode column)."""
    eans: list[str] = []
    seen: set[str] = set()
    with open(csv_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            ean = (row.get("barcode") or "").strip()
            if not is_valid_ean(ean) or ean in seen:
                continue
            seen.add(ean)
            eans.append(ean)
            if limit and len(eans) >= limit:
                break
    return eans


async def write_staging_rows(dsn: str, records: list) -> int:
    """Create product_photo (idempotent) and upsert one row per record.

    Returns the number of rows written. Additive only — no prod DDL.
    """
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(PRODUCT_PHOTO_DDL)
        for rec in records:
            await conn.execute(
                PHOTO_UPSERT_SQL,
                rec.ean,
                rec.source,
                rec.source_url,
                rec.sha256,
                rec.width,
                rec.height,
                rec.licence,
                str(rec.path.relative_to(rec.path.parent.parent)),
                str(rec.thumb_path.relative_to(rec.thumb_path.parent.parent.parent)),
                rec.thumb_sha256 or None,
            )
    finally:
        await conn.close()
    return len(records)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--csv", default=str(_REPO_ROOT / "enrichment" / "products.csv"))
    ap.add_argument("--limit", type=int, default=50, help="target number of photos")
    ap.add_argument(
        "--max-scan",
        type=int,
        default=200,
        help="cap on EANs scanned before giving up on the target",
    )
    ap.add_argument(
        "--root",
        default="/mnt/e/cjena/photos",
        help="photo store root (never the repo, never inside /tmp)",
    )
    ap.add_argument(
        "--staging-dsn",
        default="postgresql:///cjena_facts_konzum",
        help="staging DB DSN (default: our own staging DB)",
    )
    ap.add_argument(
        "--dry-db",
        action="store_true",
        help="fetch + store files but skip the staging DB write",
    )
    ap.add_argument(
        "--ro-dsn",
        default=os.environ.get("CJENA_RO_DSN", ""),
        help="READ-ONLY live DB DSN for the coverage queries (pure SELECTs; "
        "default: CJENA_RO_DSN env; empty = coverage reported unavailable)",
    )
    args = ap.parse_args()

    # The shared guard (Luna FIX round 6, PR #395): reject the repo root
    # AND any root inside /tmp (resolved prefix, not string equality), so
    # --root /tmp/photos can no longer slip through and write images under
    # /tmp. PhotoStore enforces the same rule, so this cannot be bypassed
    # by constructing the store directly.
    try:
        root = validate_photo_root(args.root)
    except PhotoStoreError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    # Scan EANs until we have `limit` stored photos (or hit max-scan).
    # One shared LocatorHttp enforces robots + throttle + retries for both
    # the product-page lookups and the image downloads.
    http = LocatorHttp(
        log_path=_REPO_ROOT / "evidence" / "photo-store-388" / "dryrun-fetch-log.txt"
    )
    store = PhotoStore(root=root, http=http)
    records = []
    scanned = 0
    no_image = 0
    try:
        for ean in read_eans(Path(args.csv), args.max_scan):
            scanned += 1
            metadata = resolve_off_metadata(ean, http)
            if metadata is None:
                no_image += 1
                continue
            image_url, licence_url = metadata
            # Derive the licence from the image's ACTUAL OFF metadata so the
            # stored version is never hardcoded (Luna FIX round 5, PR #395
            # finding 1). Falls back to the unconfirmed base when the page
            # carries no parsable licence meta — never CC-BY-SA (round 9).
            licence = off_licence_from_metadata(licence_url)
            try:
                rec = store.fetch(ean, OFF_SOURCE, image_url, licence=licence)
            except Exception as exc:  # noqa: BLE001 - dry run reports, never aborts
                print(f"  {ean}: store failed ({exc})", file=sys.stderr)
                continue
            if not _stored_pair_is_valid(rec.path, rec.thumb_path, rec.sha256):
                print(f"  {ean}: invalid stored photo or thumbnail", file=sys.stderr)
                continue
            records.append(rec)
            if len(records) >= args.limit:
                break
    finally:
        store.close()

    # Per-source counts (issue #388 AC2).
    counts = Counter(rec.source for rec in records)
    print(
        f"\nScanned {scanned} EANs; {no_image} had no OFF image; "
        f"{len(records)} photos stored."
    )
    print("Per-source counts:")
    for source, n in sorted(counts.items()):
        print(f"  {source}: {n}")
    print(f"Photos root: {root}")
    print(f"  originals: {sum(1 for r in records if r.path.is_file())}")
    print(f"  thumbs:    {sum(1 for r in records if r.thumb_path.is_file())}")
    print(f"  progress log: {root / 'progress.jsonl'}")

    # Coverage (issue #306 AC4): EANs with a photo / priced EANs, overall
    # and top-1000. Both denominators come from pure SELECTs against the
    # read-only live DB; the numerator counts DISTINCT priced EANs with a
    # photo (several sources count once per priced EAN).
    # Luna FIX (PR #669): the numerator counts photos stored by THIS run and
    # by earlier runs alike — the staged photo index is the progress log.
    photo_eans = {rec.ean for rec in records} | stored_progress_eans(root)
    # Luna FIX (PR #669): coverage is part of the run — a missing DSN or a
    # failed coverage query is a FAILED run, not a silent pass.
    if not args.ro_dsn:
        print(
            "Coverage: FAILED (no CJENA_RO_DSN/--ro-dsn; coverage is "
            "mandatory for this run).",
            file=sys.stderr,
        )
        return 1
    try:
        priced_eans, top_eans = asyncio.run(fetch_coverage_sets(args.ro_dsn))
    except Exception as exc:  # noqa: BLE001 - coverage failure fails the run
        print(f"Coverage: FAILED ({exc})", file=sys.stderr)
        return 1
    overall = coverage_counts(photo_eans, priced_eans)
    top = coverage_counts(photo_eans, top_eans)
    print(
        "Coverage (priced EANs with a photo / priced EANs): "
        f"overall {coverage_line(*overall)}; "
        f"top-1000 {coverage_line(*top)}"
    )

    if args.dry_db:
        print("\n--dry-db: skipped staging DB write.")
        # Luna FIX (PR #669): --dry-db must not succeed on the record count
        # alone. BOTH the stored count (original + thumbnail still on disk and
        # valid) and the staged index (progress.jsonl) must back at least
        # `limit` photos before the run reports success.
        stored_ok = sum(
            1
            for r in records
            if r.path.is_file()
            and r.thumb_path.is_file()
            and _stored_pair_is_valid(r.path, r.thumb_path, r.sha256)
        )
        indexed_eans = stored_progress_eans(root)
        indexed_ok = sum(1 for r in records if r.ean in indexed_eans)
        return (
            0
            if (
                len(records) >= args.limit
                and stored_ok >= args.limit
                and indexed_ok >= args.limit
            )
            else 1
        )

    written = (
        asyncio.run(write_staging_rows(args.staging_dsn, records)) if records else 0
    )
    print(f"\nWrote {written} rows to staging ({args.staging_dsn}).")
    # Guide at c7ea4a77: nonzero when fewer than the requested photos
    # (default 50) are stored OR indexed.
    if len(records) < args.limit or written < args.limit:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
