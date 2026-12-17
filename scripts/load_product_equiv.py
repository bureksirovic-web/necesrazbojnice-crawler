"""Load reviewed barcode pairs from the TSV register. Staging only.

    python scripts/load_product_equiv.py --db cjena_stage_scan

Each row is resolved against `public.products`, stored sorted (a < b) so a
reversed identical approval is idempotent, and validated with
`cjena.product_equiv_valid` inside ONE transaction: any failure (unknown EAN,
incompatible pack/kind/flavour facts, synthetic chain codes, a pair that now
contradicts the catalogue) rolls the whole load back.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import os
from pathlib import Path
import re
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
TSV = ROOT / "data" / "product_equiv.tsv"
STAGE_NAME = re.compile(r"cjena_stage_[a-z0-9_]{1,51}")
HEADER = ["ean_a", "ean_b", "evidence_class", "evidence_ref", "approved_by"]


def read_tsv(path=TSV) -> list[tuple[str, str, str, str, str]]:
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh, delimiter="\t")
        if next(reader) != HEADER:
            raise ValueError(f"{path}: expected header {HEADER}")
        rows: list[tuple[str, str, str, str, str]] = []
        for row in reader:
            if row:
                if len(row) != len(HEADER):
                    raise ValueError(
                        f"{path}: row has {len(row)} columns, expected "
                        f"{len(HEADER)}: {row}"
                    )
                rows.append((row[0], row[1], row[2], row[3], row[4]))
        return rows


def _dsn_database(dsn: str) -> str | None:
    """Database named in a DSN (URL or key=value form), else None."""
    if not dsn:
        return None
    if "://" in dsn:
        return urlparse(dsn).path.lstrip("/") or None
    for part in dsn.split():
        if part.startswith("dbname="):
            return part.split("=", 1)[1].strip("'\"") or None
    return None


def _literal(value) -> str:
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


async def _exec(conn, sql):
    result = conn.execute(sql)
    if hasattr(result, "__await__"):
        await result


async def load_pairs(conn, rows):
    """Insert reviewed pairs transactionally; a raise rolls the load back."""
    await _exec(conn, "BEGIN;")
    try:
        await _insert_pairs(conn, rows)
        await _exec(conn, "COMMIT;")
    except BaseException:
        await _exec(conn, "ROLLBACK;")
        raise


async def _insert_pairs(conn, rows):
    for ean_a, ean_b, cls, ref, by in rows:
        if ean_a == ean_b:
            raise ValueError(f"identical EANs in pair {ean_a}/{ean_b}")
        found_a = await conn.fetch(
            "SELECT id FROM public.products WHERE ean = $1", ean_a
        )
        found_b = await conn.fetch(
            "SELECT id FROM public.products WHERE ean = $1", ean_b
        )
        if len(found_a) != 1 or len(found_b) != 1:
            raise ValueError(f"unknown EAN pair {ean_a}/{ean_b}")
        id_a, id_b = int(found_a[0]["id"]), int(found_b[0]["id"])
        if id_a == id_b:
            raise ValueError(
                f"pair {ean_a}/{ean_b} resolves to the same product {id_a}"
            )
        a, b = sorted((id_a, id_b))
        ok = await conn.fetch(f"SELECT cjena.product_equiv_valid({a}, {b}) AS ok")
        if ok[0]["ok"] is not True:
            raise ValueError(f"incompatible or unverified barcode pair ({a}, {b})")
        await _exec(
            conn,
            "INSERT INTO cjena.product_equiv "
            "(product_id_a, product_id_b, evidence_class, evidence_ref, approved_by) "
            f"VALUES ({a}, {b}, {_literal(cls)}, {_literal(ref)}, {_literal(by)}) "
            "ON CONFLICT (product_id_a, product_id_b) DO NOTHING;",
        )
        # Check the winning row even when a concurrent insert won the race.
        saved = await conn.fetch(
            "SELECT (evidence_class, evidence_ref, approved_by) = ($3, $4, $5) AS ok "
            "FROM cjena.product_equiv WHERE product_id_a = $1 AND product_id_b = $2 "
            "FOR UPDATE",
            a,
            b,
            cls,
            ref,
            by,
        )
        if not saved or saved[0]["ok"] is not True:
            raise ValueError(f"conflicting approval for barcode pair ({a}, {b})")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", default="cjena_stage_scan")
    parser.add_argument("--tsv", default=str(TSV))
    parser.add_argument("--dsn", default=os.environ.get("CJENA_EQUIV_DSN", ""))
    args = parser.parse_args(argv)
    if not STAGE_NAME.fullmatch(args.db):
        parser.error("--db must be a cjena_stage_* name")
    rows = read_tsv(args.tsv)
    # Luna cr#681 r5 (finding 3): an empty register must not report a
    # successful 0-row load — the required approval rows would silently
    # disappear. Reject before connecting.
    if not rows:
        parser.error(f"{args.tsv}: no reviewed pairs (empty register)")
    # Luna cr#681 r5 (finding 4): --db alone does not enforce staging-only
    # writes; a DSN can name a different (e.g. production) database. Resolve
    # the DSN's actual target and refuse a mismatch.
    dsn_db = _dsn_database(args.dsn)
    if dsn_db is not None and dsn_db != args.db:
        parser.error(
            f"DSN targets database {dsn_db!r} but --db is {args.db!r}; "
            "refusing to write outside the validated cjena_stage_* database"
        )
    import asyncpg

    async def run():
        conn = await asyncpg.connect(args.dsn or None, database=args.db)
        try:
            await load_pairs(conn, rows)
        finally:
            await conn.close()

    asyncio.run(run())
    print(f"Loaded {len(rows)} reviewed pairs into {args.db}")


if __name__ == "__main__":
    main()
