#!/usr/bin/env python3
"""Open Food Facts (OFF) offline import for cjena-crawler — issue #178.

Streams an OFF offline CSV export (tab-separated, gzip-compressed), keeps
ONLY products whose `code` is an exact valid EAN (GS1 mod-10 check digit
valid; GTIN-8/12/13/14), and writes label facts (EU 1169/2011 scope) into
`product_info` in the target database, keyed by EAN.

Owner ruling (#178): facts are keyed by EAN and shown in EVERY chain that
sells it. Match = EXACT valid EAN only, never names. Products without a
valid EAN get facts only from their own chain's page — this script simply
skips them. FACTS ONLY: no marketing descriptions, no ratings, no chain
photos re-hosted. OFF images are referenced by URL + CC-BY-SA license only.

Usage:
    uv run python scripts/off_import.py \
        --csv /path/to/en.openfoodfacts.org.products.csv.gz \
        --dsn postgresql://...@127.0.0.1:5432/cjena_facts_off \
        [--limit N] [--ean-allowlist FILE] [--dry-run]

Writes go ONLY to the DSN given (the staging DB; never the live cjena).
Reads are confined to the --csv file and, with --ean-allowlist, a plain
text file of EANs (one per line).

Exit codes: 0 ok, 2 bad arguments/IO, 3 DB error.
"""

from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import gzip
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from collections.abc import Callable

from common.barcodes import is_restricted, is_valid_ean, normalize_barcode
from service.product_info import (
    OFF_ATTRIBUTION_HR,
    OFF_ODBL_NOTE_HR,
)

# --------------------------------------------------------------------------
# EAN validation (GS1 check digit, mod-10)
# --------------------------------------------------------------------------

VALID_GTIN_LENGTHS = (8, 12, 13, 14)  # EAN-8, UPC-A, EAN-13, GTIN-14


def ean_check_digit_ok(code: str) -> bool:
    """True iff `code` is all digits, a standard GTIN length, and its
    GS1 mod-10 check digit is valid. Whitespace is tolerated; anything
    else (internal codes, prefixes like 'studenac:000001', wrong length,
    bad check digit) is False."""
    code = code.strip()
    if not code.isdigit() or len(code) not in VALID_GTIN_LENGTHS:
        return False
    digits = [int(c) for c in code]
    total = 0
    # Weights alternate 3/1 from the left; the digit right before the
    # check digit always carries weight 3.
    for i, d in enumerate(digits[:-1]):
        total += d * (3 if (len(digits) - 2 - i) % 2 == 0 else 1)
    return (10 - total % 10) % 10 == digits[-1]


# --------------------------------------------------------------------------
# cr#632: freshness quarantine + allergen age (OFF dump rules)
# --------------------------------------------------------------------------


def dump_midnight_epoch(dump_date: str) -> int:
    """UTC midnight epoch of the dump date (``YYYY-MM-DD``)."""
    d = dt.date.fromisoformat(dump_date.strip())
    return calendar.timegm(
        dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timetuple()
    )


def _three_years_before(dump_date: str) -> int:
    """Epoch midnight of the dump date minus three CALENDAR years
    (Feb 29 clamps to Feb 28)."""
    d = dt.date.fromisoformat(dump_date.strip())
    try:
        past = d.replace(year=d.year - 3)
    except ValueError:  # Feb 29 -> Feb 28
        past = d.replace(year=d.year - 3, day=28)
    return calendar.timegm(
        dt.datetime(past.year, past.month, past.day, tzinfo=dt.timezone.utc).timetuple()
    )


def parse_last_modified(get: Callable[[str], str]) -> int | None:
    """``last_modified_t`` as epoch seconds, or None when missing/malformed
    (fail closed)."""
    raw = (get("last_modified_t") or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def freshness_quarantine(ts: int | None, dump_midnight: int) -> bool:
    """True when the record must NOT load: missing/malformed timestamp,
    a FUTURE timestamp, or a record edited within the last 30 days of the
    dump (crowd-edited source). Exactly 30 days old (ts == midnight - 30d)
    QUALIFIES (the guide's edge case)."""
    if ts is None:
        return True
    if ts > dump_midnight:
        return True  # future relative to the dump
    return ts > dump_midnight - 30 * 86400


def allergens_too_old(ts: int | None, dump_date: str) -> bool:
    """True when the record is three or more calendar years old — allergens
    are suppressed for such records (they always ship with check_pack when
    displayed). Exactly three calendar years suppresses."""
    if ts is None:
        return True
    return ts <= _three_years_before(dump_date)


# --------------------------------------------------------------------------
# product_info DDL (issue #178, fixed schema)
# --------------------------------------------------------------------------

PRODUCT_INFO_DDL = """
CREATE TABLE IF NOT EXISTS product_info (
    ean           TEXT PRIMARY KEY,
    brand         TEXT,
    net_qty       TEXT,
    ingredients   TEXT,
    allergens     TEXT[],
    nutrition     JSONB,
    storage       TEXT,
    origin        TEXT,
    producer      TEXT,
    image_url     TEXT,
    image_license TEXT,
    sources       JSONB,
    categories_tags TEXT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# Columns written by the COPY, in order.
COPY_COLUMNS = [
    "ean",
    "brand",
    "net_qty",
    "ingredients",
    "allergens",
    "nutrition",
    "storage",
    "origin",
    "producer",
    "image_url",
    "image_license",
    "sources",
    "categories_tags",
]

# OFF image license (world.openfoodfacts.org/data: product images are
# CC-BY-SA; database contents ODbL). We store the URL + license only,
# never re-host the image file (owner ruling #178).
IMAGE_LICENSE = (
    "CC-BY-SA 3.0 (Open Food Facts); see https://world.openfoodfacts.org/data"
)

# Nutrition nutrients lifted from the *_100g columns into the nutrition
# JSONB (EU 1169/2011 declared values per 100 g/100 ml where present).
NUTRIENT_COLUMNS = [
    "energy-kcal_100g",
    "energy-kj_100g",
    "proteins_100g",
    "fat_100g",
    "saturated-fat_100g",
    "monounsaturated-fat_100g",
    "polyunsaturated-fat_100g",
    "carbohydrates_100g",
    "sugars_100g",
    "starch_100g",
    "fiber_100g",
    "sodium_100g",
    "salt_100g",
    "vitamin-a_100g",
    "vitamin-d_100g",
    "vitamin-e_100g",
    "vitamin-k_100g",
    "vitamin-c_100g",
    "vitamin-b1_100g",
    "vitamin-b2_100g",
    "vitamin-b6_100g",
    "vitamin-b9_100g",
    "vitamin-b12_100g",
    "potassium_100g",
    "calcium_100g",
    "phosphorus_100g",
    "iron_100g",
    "magnesium_100g",
    "zinc_100g",
    "iodine_100g",
]


def build_nutrition(get: Callable[[str], str]) -> dict | None:
    """Nutrition JSONB from *_100g columns; None when no nutrient value
    is present. Keys keep the OFF names minus the _100g suffix."""
    out: dict[str, object] = {"per": "100g/100ml"}
    found = False
    for col in NUTRIENT_COLUMNS:
        v = (get(col) or "").strip()
        if not v:
            continue
        try:
            out[col.removesuffix("_100g")] = float(v)
            found = True
        except ValueError:
            continue
    grade = (get("nutriscore_grade") or "").strip()
    if grade:
        out["nutriscore_grade"] = grade
        found = True
    return out if found else None


# --------------------------------------------------------------------------
# Row extraction
# --------------------------------------------------------------------------


def pg_array_literal(parts: list[str] | None) -> str | None:
    """Render a text[] as a Postgres array literal for COPY text format.
    Elements are double-quoted when they contain characters that would
    break the literal (commas, quotes, braces, whitespace, backslashes)."""
    if not parts:
        return None
    out = []
    for p in parts:
        if p == "" or any(ch in p for ch in ',{}"\\ '):
            out.append('"' + p.replace("\\", "\\\\").replace('"', '\\"') + '"')
        else:
            out.append(p)
    return "{" + ",".join(out) + "}"


def extract_facts(
    get: Callable[[str], str], code: str, dump_url: str, dump_date: str
) -> tuple[str | None, ...]:
    """Map one OFF CSV row (via a column getter) to a product_info COPY
    tuple. The EAN was already validated by the caller. cr#632: allergens
    only from records under three calendar years old, and always flagged
    ``check_pack`` when displayed; every row carries source, source date
    and licence (ODbL) in ``sources``."""
    brand = (get("brands") or "").strip() or None
    if brand:
        # OFF `brands` can hold several comma-separated brands; the first
        # is the product's brand of record.
        brand = brand.split(",")[0].strip() or None

    ingredients = (get("ingredients_text") or "").strip() or None
    nutrition = build_nutrition(get)

    raw_allergens = (get("allergens") or "").strip()
    # OFF allergen tags carry a locale prefix ("en:milk"); the displayed
    # allergens are the normalised tag (cr#632 fixture: en:milk -> milk).
    allergens = (
        [
            p.split(":")[-1].strip().lower()
            for p in raw_allergens.split(",")
            if p.strip()
        ]
        if raw_allergens
        else None
    )
    ts = parse_last_modified(get)
    check_pack = False
    allergens_suppressed = False
    # Staleness is decided by the record's timestamp, NOT by whether this
    # row carries an allergen value (Luna r12): a previously imported OFF
    # record that is now 3+ years old suppresses its allergens even when the
    # current row has none, so the prior OFF allergen fact is cleared.
    if allergens_too_old(ts, dump_date):
        allergens = None
        allergens_suppressed = True
    elif allergens:
        # cr#632: allergens ALWAYS carry the check-pack flag when shown.
        check_pack = True

    storage = (get("conservation_conditions") or "").strip() or None
    origin = (get("origins") or "").strip() or None
    # Closest factual "who made it" fields OFF exposes: manufacturing
    # place and emb codes (establishment numbers).
    producer = (get("manufacturing_places") or "").strip() or None

    image_url = (
        (get("image_front_url") or "").strip()
        or (get("image_url") or "").strip()
        or None
    )
    net_qty = (get("quantity") or "").strip() or None

    # cr#632 Luna r6: provenance is stored in the PER-FIELD shape that
    # filter_for_display reads (sources[field]["source"]), with the OFF
    # attribution / ODbL licence / share-alike note / check_pack stashed in
    # the same blob so the direct importer->display path exposes them
    # (fetch_product_info lifts them to the record top level).
    retrieved = dump_date
    sources = {
        "dump_url": dump_url,
        "dump_date": dump_date,
        "product_url": f"https://world.openfoodfacts.org/api/v2/product/{code}",
        "database_license": "ODbL 1.1",
        "attribution": OFF_ATTRIBUTION_HR,
        "database_license_note": OFF_ODBL_NOTE_HR,
    }
    for field, val in (
        ("brand", brand),
        ("net_qty", net_qty),
        ("ingredients", ingredients),
        ("allergens", allergens),
        ("storage", storage),
        ("origin", origin),
        ("producer", producer),
        ("image_url", image_url),
        ("image_license", image_url and IMAGE_LICENSE),
    ):
        if val is not None:
            sources[field] = {"source": "off", "retrieved": retrieved}
    if nutrition:
        sources["nutrition"] = {
            k: {"source": "off", "retrieved": retrieved} for k in nutrition
        }
    if check_pack:
        sources["check_pack"] = True
    if allergens_suppressed:
        # Marker so the upsert clears a PRIOR OFF allergen fact + provenance
        # while preserving allergens from other sources (Luna r11).
        sources["allergens_suppressed"] = True

    return (
        code,
        brand,
        net_qty,
        ingredients,
        # Suppressed allergens ship as an EMPTY array (not NULL) so the
        # upsert can tell "OFF suppressed" from "OFF supplied nothing".
        "{}" if allergens_suppressed else pg_array_literal(allergens),
        json.dumps(nutrition, ensure_ascii=False) if nutrition else None,
        storage,
        origin,
        producer,
        image_url,
        IMAGE_LICENSE if image_url else None,
        json.dumps(sources, ensure_ascii=False),
        (get("categories_tags") or "").strip() or None,
    )


# --------------------------------------------------------------------------
# DB writing via psql subprocess (psycopg may not be installed)
# --------------------------------------------------------------------------


def psql_run(dsn: str, sql: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-t", "-A"],
        input=sql.encode("utf-8"),
        capture_output=True,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        raise RuntimeError(f"psql failed rc={proc.returncode}")
    return proc


def _sanitize_field(s: bytes) -> bytes:
    """Escape a COPY-text field: backslash, tab/newline/CR via PG escapes,
    NUL dropped (PG text cannot store \\x00; it also truncates psql input),
    other control characters as octal escapes (\\ooo)."""
    out = bytearray()
    for b in s:
        if b == 0x5C:  # backslash
            out += b"\\\\"
        elif b == 0x09:  # tab
            out += b"\\t"
        elif b == 0x0A:  # newline
            out += b"\\n"
        elif b == 0x0D:  # CR
            out += b"\\r"
        elif b == 0x00:  # NUL: PG text cannot hold it
            out += b" "
        elif b < 0x20 or b == 0x7F:
            out += ("\\%03o" % b).encode("ascii")
        else:
            out.append(b)
    return bytes(out)


def copy_rows(dsn: str, tuples: list[tuple]) -> None:
    """COPY tuples into product_info via psql FROM STDIN (text format:
    tab-delimited, NULL as \\N, control characters escaped).
    No psycopg dependency."""
    out = bytearray()
    for t in tuples:
        fields = []
        for v in t:
            if v is None:
                fields.append(b"\\N")
            else:
                fields.append(_sanitize_field(str(v).encode("utf-8")))
        out += b"\t".join(fields) + b"\n"
    sql = (
        "COPY product_info ("
        + ", ".join(COPY_COLUMNS)
        + ") FROM STDIN WITH (FORMAT text, NULL '\\N')"
    )
    proc = subprocess.run(
        ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-c", sql],
        input=bytes(out),
        capture_output=True,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        raise RuntimeError("COPY FROM STDIN failed")


def _staging_setup_sql(table: str) -> str:
    """Create the run-isolated OFF staging table (cr#632 Luna r6 P2). A real
    table (not TEMP) so the COPY and the upsert can run as separate psql
    invocations on separate connections; the name is unique per upsert_rows
    call so concurrent imports never truncate each other's batch."""
    return f"CREATE TABLE {table} (LIKE product_info INCLUDING DEFAULTS);"


def _upsert_sql(table: str) -> str:
    """INSERT ... ON CONFLICT (ean) DO UPDATE from the staging table.

    OFF wins where it supplies a value, but NULL in the OFF row never
    erases an existing fact — COALESCE keeps the current value, so
    other-source facts survive every rerun. Provenance merges PER FIELD:
    the JSONB concat keeps every existing key and lets the OFF blob
    override only the keys it carries."""
    cols = ", ".join(COPY_COLUMNS)
    # Scalar/text columns: OFF wins where it supplies a value, NULL never
    # erases an existing fact. nutrition is JSONB and merges PER NUTRIENT
    # (Luna r7). allergens is special-cased (Luna r11): when the incoming
    # OFF row SUPPRESSES allergens (stale, 3+ years), a PRIOR OFF allergen
    # fact + provenance is cleared, while allergens from other sources are
    # preserved.
    assignments = ", ".join(
        f"{c} = COALESCE(EXCLUDED.{c}, product_info.{c})"
        for c in COPY_COLUMNS
        if c not in ("ean", "sources", "nutrition", "allergens")
    )
    return (
        f"INSERT INTO product_info ({cols}) SELECT {cols} FROM {table} "
        f"ON CONFLICT (ean) DO UPDATE SET {assignments}, "
        # allergens: OFF-suppressed clears a prior OFF allergen fact, keeps
        # other-source allergens; otherwise OFF wins / NULL never erases.
        "allergens = CASE "
        "WHEN EXCLUDED.sources ? 'allergens_suppressed' THEN "
        "CASE WHEN COALESCE(product_info.sources->'allergens'->>'source', '') = 'off' "
        "OR product_info.sources->>'source' = 'openfoodfacts' "
        "THEN NULL::text[] ELSE product_info.allergens END "
        "ELSE COALESCE(EXCLUDED.allergens, product_info.allergens) END, "
        "nutrition = COALESCE(product_info.nutrition, '{}'::jsonb) "
        "|| COALESCE(EXCLUDED.nutrition, '{}'::jsonb), "
        # sources merges top-level AND per nutrient; allergens provenance is
        # cleared alongside the fact when OFF suppresses it.
        "sources = (COALESCE(product_info.sources, '{}'::jsonb) "
        "|| COALESCE(EXCLUDED.sources, '{}'::jsonb)) "
        "|| jsonb_build_object("
        "'nutrition', COALESCE(product_info.sources->'nutrition', '{}'::jsonb) "
        "|| COALESCE(EXCLUDED.sources->'nutrition', '{}'::jsonb), "
        "'allergens', CASE "
        "WHEN EXCLUDED.sources ? 'allergens_suppressed' "
        "AND (COALESCE(product_info.sources->'allergens'->>'source', '') = 'off' "
        "OR product_info.sources->>'source' = 'openfoodfacts') "
        "THEN 'null'::jsonb "
        "ELSE COALESCE(product_info.sources->'allergens', '{}'::jsonb) "
        "|| COALESCE(EXCLUDED.sources->'allergens', '{}'::jsonb) END, "
        # check_pack rides with the allergens: cleared when OFF suppresses.
        "'check_pack', CASE WHEN EXCLUDED.sources ? 'allergens_suppressed' "
        "THEN 'null'::jsonb ELSE product_info.sources->'check_pack' END), "
        "updated_at = now();"
    )


def upsert_rows(dsn: str, tuples: list[tuple]) -> None:
    """Idempotent batch write (cr#632): COPY the batch into a persistent
    staging table, then upsert into product_info. Each step is a single
    psql invocation (COPY FROM STDIN needs the proven single-statement
    form; a multi-statement -f script does not feed stdin to COPY)."""
    out = bytearray()
    for t in tuples:
        fields = []
        for v in t:
            if v is None:
                fields.append(b"\\N")
            else:
                fields.append(_sanitize_field(str(v).encode("utf-8")))
        out += b"\t".join(fields) + b"\n"
    cols = ", ".join(COPY_COLUMNS)
    # cr#632 Luna r6 P2: a run-isolated staging table (unique name) so
    # concurrent imports never share/truncate one batch. Luna r10 P2: the
    # table is dropped in a finally block so a failed step never leaks it.
    table = f"_off_stg_{os.getpid()}_{uuid.uuid4().hex[:10]}"
    try:
        for sql, stdin in (
            (_staging_setup_sql(table), None),
            (
                f"COPY {table} ({cols}) FROM STDIN WITH (FORMAT text, NULL '\\N')",
                bytes(out),
            ),
            (_upsert_sql(table), None),
        ):
            proc = subprocess.run(
                ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-c", sql],
                input=stdin,
                capture_output=True,
            )
            if proc.returncode != 0:
                sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
                raise RuntimeError("upsert step failed")
    finally:
        subprocess.run(
            [
                "psql",
                dsn,
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
                "-c",
                f"DROP TABLE IF EXISTS {table};",
            ],
            capture_output=True,
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="OFF offline import into product_info (issue #178)"
    )
    ap.add_argument("--csv", required=True, help="OFF CSV export (.gz or plain)")
    ap.add_argument("--dsn", required=True, help="target DB DSN (staging only)")
    ap.add_argument(
        "--dump-url",
        default="https://static.openfoodfacts.org/data/en.openfoodfacts.org.products.csv.gz",
    )
    ap.add_argument(
        "--dump-date", default="", help="dump date stamp recorded in sources"
    )
    ap.add_argument(
        "--photo-queue",
        default="",
        help="JSONL photo queue file; one deduplicated line per "
        "(source, ean, image_url) for the photo fetchers (cr#632)",
    )
    ap.add_argument(
        "--limit", type=int, default=0, help="stop after N scanned rows (sampling)"
    )
    ap.add_argument(
        "--ean-allowlist",
        default="",
        help="file with one EAN per line; only these EANs are imported",
    )
    ap.add_argument("--batch", type=int, default=20000, help="rows per COPY batch")
    ap.add_argument(
        "--dry-run", action="store_true", help="parse+validate, do not write"
    )
    args = ap.parse_args(argv)

    allowlist: set[str] | None = None
    if args.ean_allowlist:
        with open(args.ean_allowlist, encoding="utf-8") as fh:
            allowlist = set()
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                key = normalize_barcode(line)
                allowlist.add(key if key else line)
        print(f"allowlist loaded: {len(allowlist)} EANs", flush=True)

    # cr#632: the dump date is REQUIRED — the freshness quarantine (records
    # edited within 30 days of the dump) and the allergen age rule both need
    # it. Fail closed on a missing/invalid date.
    if not args.dump_date.strip():
        sys.stderr.write("--dump-date is required (YYYY-MM-DD): cr#632 rules\n")
        return 2
    try:
        dump_midnight = dump_midnight_epoch(args.dump_date)
    except ValueError:
        sys.stderr.write(f"invalid --dump-date {args.dump_date!r}\n")
        return 2

    if not args.dry_run:
        try:
            psql_run(args.dsn, PRODUCT_INFO_DDL)
            # categories_tags is a newer column; CREATE TABLE IF NOT EXISTS
            # leaves an existing table without it, so add it idempotently
            # before the COPY (crawler#582).
            psql_run(
                args.dsn,
                "ALTER TABLE product_info ADD COLUMN IF NOT EXISTS categories_tags TEXT",
            )
        except RuntimeError as e:
            sys.stderr.write(f"DDL failed: {e}\n")
            return 3

    # Column index map built from the CSV header (positional access is
    # much faster than DictReader for multi-million-row exports).
    opener = gzip.open if args.csv.endswith(".gz") else open
    with opener(args.csv, "rt", encoding="utf-8", newline="") as fh:  # type: ignore[arg-type]
        header = next(csv.reader(fh, delimiter="\t"))
    col = {name: i for i, name in enumerate(header)}
    for required in ("code",):
        if required not in col:
            sys.stderr.write(f"CSV header lacks column '{required}'\n")
            return 2

    t0 = time.time()
    scanned = 0
    invalid_ean = 0
    not_in_allowlist = 0
    dup = 0
    quarantined = 0
    inserted = 0
    queued_images = 0
    seen: set[str] = set()
    queued_urls: set[tuple[str, str]] = set()
    # cr#632 Luna r1: dedup is cross-run — existing queue entries count, so
    # appending a rerun never duplicates (source, ean, image_url).
    if args.photo_queue and not args.dry_run:
        qpath = Path(args.photo_queue)
        if qpath.exists():
            with qpath.open(encoding="utf-8") as qfh:
                for line in qfh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if (
                        entry.get("source") == "off"
                        and entry.get("ean")
                        and entry.get("image_url")
                    ):
                        queued_urls.add((entry["ean"], entry["image_url"]))
    batch: list[tuple] = []
    field_counts: dict[str, int] = {}
    code_i = col["code"]

    with opener(args.csv, "rt", encoding="utf-8", newline="") as fh:  # type: ignore[arg-type]
        reader = csv.reader(fh, delimiter="\t")
        next(reader)  # header
        for fields in reader:
            scanned += 1
            if args.limit and scanned > args.limit:
                scanned -= 1
                break
            if len(fields) <= code_i:
                invalid_ean += 1
                continue
            code = fields[code_i].strip()
            # cr#632: exact normalised barcode match — validate the code AS
            # PUBLISHED, canonicalise (leading zeros stripped, GTIN-14 ->
            # base), and reject restricted circulation numbers.
            if not ean_check_digit_ok(code) or not is_valid_ean(code):
                invalid_ean += 1
                continue
            if is_restricted(code):
                invalid_ean += 1
                continue
            key = normalize_barcode(code)
            if key is None:
                invalid_ean += 1
                continue
            code = key
            if allowlist is not None and code not in allowlist:
                not_in_allowlist += 1
                continue
            if code in seen:
                dup += 1
                continue

            def get(name: str, _f=fields) -> str:
                i = col.get(name)
                return _f[i] if i is not None and i < len(_f) else ""

            # cr#632 freshness quarantine: missing/malformed/future
            # timestamps and records edited within 30 days of the dump do
            # NOT load. A quarantined duplicate code cannot suppress a later
            # eligible row for the same code (seen is only marked on load).
            ts = parse_last_modified(get)
            if freshness_quarantine(ts, dump_midnight):
                quarantined += 1
                continue
            seen.add(code)

            tup = extract_facts(get, code, args.dump_url, args.dump_date)
            for i, name in enumerate(COPY_COLUMNS):
                if tup[i] is not None:
                    field_counts[name] = field_counts.get(name, 0) + 1
            batch.append(tup)
            # cr#632: image URLs go to the photo queue with source `off`,
            # deduplicated by (source, ean, image_url).
            image_url = (get("image_front_url") or "").strip() or (
                get("image_url") or ""
            ).strip()
            if image_url and (code, image_url) not in queued_urls:
                queued_urls.add((code, image_url))
                queued_images += 1
                # cr#632 Luna r1: --dry-run promises no writes — the queue
                # is a write, so it only happens outside dry-run.
                if args.photo_queue and not args.dry_run:
                    with open(args.photo_queue, "a", encoding="utf-8") as qfh:
                        qfh.write(
                            json.dumps(
                                {
                                    "source": "off",
                                    "ean": code,
                                    "image_url": image_url,
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
            if len(batch) >= args.batch:
                if not args.dry_run:
                    upsert_rows(args.dsn, batch)
                inserted += len(batch)
                batch = []
                print(
                    f"  ... {scanned} rows scanned, {inserted} facts written "
                    f"({time.time() - t0:.0f}s)",
                    flush=True,
                )
    if batch:
        if not args.dry_run:
            upsert_rows(args.dsn, batch)
        inserted += len(batch)

    elapsed = time.time() - t0
    summary = {
        "rows_scanned": scanned,
        "invalid_or_non_ean_skipped": invalid_ean,
        "skipped_not_in_allowlist": not_in_allowlist,
        "duplicate_codes": dup,
        "quarantined_freshness": quarantined,
        "facts_written": inserted,
        "queued_images": queued_images,
        "field_non_null_counts": field_counts,
        "elapsed_seconds": round(elapsed, 1),
        "dry_run": args.dry_run,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
