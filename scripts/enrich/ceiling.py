"""ceiling.py --dry-run: measured enrichment ceiling per source (issue #628).

Step 0 of epic #627 (plan ``enrich-web-20261215/PLAN.md``, job repo).
No network, no DB writes: the DB connection uses the sanctioned read-only
audit role (``cjena_ro`` via ``~/.config/cjena/data-audit.env``) and the
script REFUSES to run with a writable role (``assert_read_only``) before
any catalogue read, even inside a read-only transaction — the guard checks
the role's privileges, not the transaction state.

Inputs already on disk:
- OFF dump ``/mnt/e/cjena/opendata/off/raw/off-products.csv.gz`` (ODbL);
- Konzum page cache ``pdp-cache/`` (the rig job dir holds 1,859 entries,
  924 of them actual HTML pages — only ``*.html`` files are counted);
- Tommy barcode register ``/mnt/e/cjena/photos/trusted_barcodes.json``
  (the register alone proves NO field availability — Tommy contributes no
  measured fields, only the register match count);
- grocery scope ``data/grocery_scope.yaml`` via ``load_grocery_scope``.

Exclusions applied (stated in the report):
- OFF records edited in the last 30 days of the snapshot (crowd-edited) and
  records with a missing/unparsable ``last_modified_t``;
- sources (or per-source uses) without a documented clearance basis are
  denied by default — ``aggregate`` drops any field whose clearance entry
  is not truthy.

Snapshot rule: "currently listed" = a ``chain_prices`` row from
``snapshot_date - 7 days`` through ``snapshot_date``, inclusive.
Listings are weighted by distinct ``chain_products.id``.

Every DB query runs with ``statement_timeout=30000`` set at connection
startup (server_settings), so each statement is bounded at 30 s.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import asyncpg

from common.barcodes import normalize_barcode
from scripts.konzum_facts import match_ean, parse_page
from service.grocery_scope import load_grocery_scope

# ---------------------------------------------------------------------------
# Constants (SOURCES.md sitemap counts; evidence docs in the job dir)
# ---------------------------------------------------------------------------

LISTED_WINDOW_DAYS = 7  # INVENTORY.md inclusive snapshot-minus-7-days rule
OFF_FRESHNESS_DAYS = 30  # PLAN step 5: skip records edited in the last 30 days
STATEMENT_TIMEOUT_MS = 30000

SITEMAP_SIZES = {"konzum": 11_434, "tommy": 4_772}  # SOURCES.md part A1

DEFAULT_OFF_DUMP = Path("/mnt/e/cjena/opendata/off/raw/off-products.csv.gz")
DEFAULT_KONZUM_CACHE = Path("/home/tomi/Research/jobs/2026-12-06-cjena-hr/pdp-cache")
DEFAULT_TOMMY_REGISTER = Path("/mnt/e/cjena/photos/trusted_barcodes.json")
# Reports land beside the plan in the job repo
# (~/Research/jobs/2026-12-06-cjena-hr/enrich-web-20261215/); the lane
# sandbox mounts that tree read-only, so the in-repo default keeps the
# proving command runnable and the artifact reviewable on the PR. Pass
# --out-dir to write the job-dir copy.
_REPO = Path(__file__).resolve().parent.parent.parent
DEFAULT_OUT_DIR = _REPO / "evidence" / "qwen-cr-628"
DEFAULT_DSN_ENV = Path.home() / ".config" / "cjena" / "data-audit.env"

FIELDS = ("photo", "brand", "label_facts", "pack")
_CATALOGUE_TABLES = ("products", "chain_products", "chain_prices")
_CATALOGUE_PRIVS = ("INSERT", "UPDATE", "DELETE", "TRUNCATE")


class WritableRoleError(RuntimeError):
    """Raised when the connected DB role can write: the dry run refuses."""


def read_dsn_from_env_file(path: Path = DEFAULT_DSN_ENV) -> str | None:
    """First ``*DSN=`` line of the sanctioned audit env file, or None."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if "=" in line and "DSN" in line.split("=", 1)[0].upper():
            value = line.split("=", 1)[1].strip()
            if value:
                return value
    return None


# ---------------------------------------------------------------------------
# DB guard and catalogue read (read-only)
# ---------------------------------------------------------------------------


async def assert_read_only(conn) -> None:
    """Refuse a writable DB role BEFORE any catalogue read.

    Checks the role's own attributes and its table privileges directly, so
    a writable role is rejected even inside a ``SET TRANSACTION READ ONLY``
    session. Raises :class:`WritableRoleError` on any write capability.
    """
    row = await conn.fetch(
        "SELECT rolsuper, rolcreatedb, rolcreaterole "
        "FROM pg_roles WHERE rolname = current_user"
    )
    if not row:
        raise WritableRoleError("current_user not found in pg_roles")
    flags = row[0]
    writable_attrs = [
        name for name in ("rolsuper", "rolcreatedb", "rolcreaterole") if flags[name]
    ]
    priv_rows = await conn.fetch(
        "SELECT has_table_privilege(current_user, t.tbl, p.priv) AS allowed "
        "FROM (VALUES "
        + ", ".join(f"('{t}')" for t in _CATALOGUE_TABLES)
        + ") t(tbl), (VALUES "
        + ", ".join(f"('{p}')" for p in _CATALOGUE_PRIVS)
        + ") p(priv)"
    )
    writable_privs = [r["allowed"] for r in priv_rows if r["allowed"]]
    if writable_attrs or writable_privs:
        raise WritableRoleError(
            f"DB role can write (attrs={writable_attrs}, "
            f"writable catalogue privileges={len(writable_privs)}); "
            "ceiling.py --dry-run requires a read-only role"
        )


@dataclass
class ProductRow:
    id: int
    listings: int


@dataclass
class Catalogue:
    """Snapshot catalogue: products keyed by product id, EAN -> all matching
    product ids (duplicate EANs keep every product and listing), plus the
    Konzum sku -> ean map."""

    products: dict[int, ProductRow] = field(default_factory=dict)
    ean_to_ids: dict[str, list[int]] = field(default_factory=dict)
    sku_map: dict[str, str] = field(default_factory=dict)
    # Luna #647 finding 1: source scans carry NORMALIZED barcodes (leading zeros
    # stripped), while ean_to_ids is keyed by the RAW catalogue ean. Matching a
    # normalized scan code against raw keys silently drops every ean whose DB
    # value carries a leading zero, and makes the "only products that actually
    # have an EAN" restriction implicit. ean_norm_to_ids is the normalized-key
    # index (raw ean -> normalize_barcode), so an OFF/konzum/tommy match resolves
    # to exactly the catalogue products bearing that EAN — EAN-less products are
    # absent by construction and can never be counted as covered.
    ean_norm_to_ids: dict[str, list[int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.ean_norm_to_ids and self.ean_to_ids:
            self.ean_norm_to_ids = self._build_norm_index()

    def _build_norm_index(self) -> dict[str, list[int]]:
        index: dict[str, list[int]] = {}
        for ean, ids in self.ean_to_ids.items():
            norm = normalize_barcode(ean)
            if norm:
                index.setdefault(norm, []).extend(ids)
        return index


_LISTED_SQL = """
WITH scope AS (
    SELECT id FROM chains WHERE code = ANY($1::text[])
),
qualifying AS (
    SELECT DISTINCT cp.id AS chain_product_id, cp.product_id
    FROM chain_prices cp_price
    JOIN chain_products cp ON cp.id = cp_price.chain_product_id
    WHERE cp.chain_id IN (SELECT id FROM scope)
      AND cp_price.price_date >= $2::date - $3::int
      AND cp_price.price_date <= $2::date
)
SELECT p.id, p.ean,
         -- Luna #647 r2 finding 1: a listing with SEVERAL qualifying
         -- price rows in the 7-day window was counted once per row,
         -- inflating the denominator and the coverage weights. Count
         -- distinct listing ids.
         count(DISTINCT q.chain_product_id) AS listings
FROM products p
JOIN qualifying q ON q.product_id = p.id
GROUP BY p.id, p.ean
"""

_SKU_MAP_SQL = """
SELECT cp.code, p.ean
FROM chain_products cp
JOIN products p ON p.id = cp.product_id
JOIN chains c ON c.id = cp.chain_id
WHERE c.code = 'konzum' AND p.ean IS NOT NULL
"""


async def load_catalogue(
    conn, scope_chains: list[str], snapshot_date: date
) -> Catalogue:
    """Distinct currently listed grocery-scope products with their EANs."""
    catalogue = Catalogue()
    for row in await conn.fetch(
        _LISTED_SQL, scope_chains, snapshot_date, LISTED_WINDOW_DAYS
    ):
        catalogue.products[row["id"]] = ProductRow(
            id=row["id"], listings=row["listings"]
        )
        if row["ean"]:
            catalogue.ean_to_ids.setdefault(row["ean"], []).append(row["id"])
    for row in await conn.fetch(_SKU_MAP_SQL):
        catalogue.sku_map[str(row["code"])] = row["ean"]
    # Luna #647 finding 1: rebuild the normalized index after population
    # (__post_init__ ran while ean_to_ids was still empty).
    catalogue.ean_norm_to_ids = catalogue._build_norm_index()
    return catalogue


# ---------------------------------------------------------------------------
# Source scans (files on disk; no network)
# ---------------------------------------------------------------------------


def _epoch_utc(day: date) -> int:
    return int(datetime.combine(day, time.min, tzinfo=timezone.utc).timestamp())


def scan_off(
    off_dump: Path, catalogue: Catalogue, snapshot_date: date
) -> tuple[dict[str, set[str]], dict]:
    """Stream the gzipped OFF TSV; return (field -> matched EANs, stats).

    Excludes records edited in the last 30 days of the snapshot and records
    with a missing/unparsable ``last_modified_t``.
    """
    cutoff = _epoch_utc(snapshot_date - timedelta(days=OFF_FRESHNESS_DAYS))
    fields: dict[str, set[str]] = {name: set() for name in FIELDS}
    stats = {"excluded_recent_edits": 0, "excluded_missing_ts": 0, "rows_seen": 0}
    with gzip.open(off_dump, "rt", encoding="utf-8", errors="replace") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for row in reader:
            stats["rows_seen"] += 1
            code = normalize_barcode((row.get("code") or "").strip())
            # Luna #647 finding 2: count missing/unparsable timestamps BEFORE
            # the unmatched-barcode skip. Previously a record with a missing
            # timestamp AND a barcode outside the catalogue was dropped by the
            # skip below, so excluded_missing_ts understated the OFF exclusions
            # and could report zero incorrectly.
            raw_ts = (row.get("last_modified_t") or "").strip()
            try:
                ts = int(raw_ts)
            except ValueError:
                stats["excluded_missing_ts"] += 1
                continue
            if not code or code not in catalogue.ean_norm_to_ids:
                continue
            if ts > cutoff:
                stats["excluded_recent_edits"] += 1
                continue
            if (row.get("image_url") or "").strip():
                fields["photo"].add(code)
            if (row.get("brands") or "").strip():
                fields["brand"].add(code)
            if (row.get("ingredients_text") or "").strip():
                fields["label_facts"].add(code)
            if (row.get("quantity") or "").strip():
                fields["pack"].add(code)
    return fields, stats


def scan_konzum(
    cache_dir: Path, catalogue: Catalogue
) -> tuple[dict[str, set[str]], dict[str, int], int]:
    """Parse the cached Konzum PDP pages.

    Returns ``(fields, page_field_counts, pages)``:
    - ``fields``: per field the SET of matched EANs bearing it (drives the
      product/listing weighting in ``_weighted``);
    - ``page_field_counts``: per field the number of cached HTML PAGES bearing
      it (Luna #647 finding 3: the extrapolation hit rate is a PAGE rate —
      several pages can share one EAN, so a distinct-EAN count would undercount
      and extrapolate too low);
    - ``pages``: total cached HTML pages (the denominator of the hit rate).

    Only actual ``*.html`` files count as cached pages (the rig cache holds
    1,859 entries of which 924 are HTML; the rest are ``.meta.json``).
    Matching reuses ``konzum_facts.parse_page`` / ``match_ean``: page EAN
    first, else the Konzum sku via the chain_products code map.
    """
    fields: dict[str, set[str]] = {name: set() for name in FIELDS}
    page_field_counts: dict[str, int] = {name: 0 for name in FIELDS}
    pages = 0
    for page in sorted(cache_dir.glob("*.html")):
        pages += 1
        parsed = parse_page(
            page.read_text(encoding="utf-8", errors="replace"), str(page), None
        )
        ean, _method = match_ean(parsed, catalogue.sku_map)
        # Luna #647 finding 1: normalize before matching — match_ean returns the
        # raw page EAN / catalogue ean, and the field sets feed the normalized
        # index in _weighted.
        ean = normalize_barcode(ean)
        if not ean or ean not in catalogue.ean_norm_to_ids:
            continue
        if parsed.get("image_url"):
            fields["photo"].add(ean)
            page_field_counts["photo"] += 1
        parsed_fields = parsed.get("fields") or {}
        if parsed_fields.get("brand"):
            fields["brand"].add(ean)
            page_field_counts["brand"] += 1
        if parsed_fields.get("ingredients"):
            fields["label_facts"].add(ean)
            page_field_counts["label_facts"] += 1
    return fields, page_field_counts, pages


def scan_tommy(register_path: Path, catalogue: Catalogue) -> set[str]:
    """Tommy barcode register intersection; the register proves no fields."""
    doc = json.loads(register_path.read_text(encoding="utf-8"))
    barcodes = doc.get("barcodes") or []
    matched = set()
    for raw in barcodes:
        code = normalize_barcode(str(raw).strip())
        if code and code in catalogue.ean_norm_to_ids:
            matched.add(code)
    return matched


# ---------------------------------------------------------------------------
# Aggregation and reports
# ---------------------------------------------------------------------------


def _weighted(eans: set[str], catalogue: Catalogue) -> dict:
    # Duplicate EANs map to every matching product id, so no product or
    # listing count is lost when two products share an EAN. Luna #647
    # finding 1: resolve through the NORMALIZED index — source scans carry
    # normalized barcodes, and only products that actually bear an EAN are
    # present, so EAN-less products can never enter the measured coverage.
    ids: set[int] = set()
    for e in eans:
        ids.update(catalogue.ean_norm_to_ids.get(e, []))
    listings = sum(catalogue.products[i].listings for i in ids)
    return {"products": len(ids), "listings": listings}


def aggregate(
    catalogue: Catalogue,
    clearance: dict[str, dict[str, str]],
    off_fields: dict[str, set[str]],
    off_stats: dict,
    konzum_fields: dict[str, set[str]],
    konzum_page_field_counts: dict[str, int],
    konzum_pages: int,
    tommy_matched: set[str],
    sitemap_sizes: dict[str, int],
    snapshot_date: date,
) -> dict:
    """Per-source and union ceiling, deduplicated across sources.

    A source use is cleared per field only when its clearance entry carries a
    documented basis (a non-empty string); anything else is denied by default
    and its field simply does not appear. Luna #647: a blanket ``True`` is no
    longer a basis — RESTRICTED terms need the written clearance recorded per
    field. Tommy contributes no fields at all — its register alone proves no
    field availability.
    """

    def _basis(entry: dict[str, str] | None, fname: str) -> str | None:
        basis = (entry or {}).get(fname)
        if isinstance(basis, str) and basis.strip():
            return basis.strip()
        return None

    def source_block(name: str, source_fields: dict[str, set[str]]) -> dict:
        allowed = clearance.get(name) or {}
        out = {}
        for fname in FIELDS:
            if _basis(allowed, fname) is None:
                continue
            out[fname] = _weighted(source_fields.get(fname, set()), catalogue)
        return out

    off_block = {
        "fields": source_block("off", off_fields),
        "excluded_recent_edits": off_stats.get("excluded_recent_edits", 0),
        "excluded_missing_ts": off_stats.get("excluded_missing_ts", 0),
    }

    konzum_source_fields = {
        fname: KonzumSet
        for fname, KonzumSet in konzum_fields.items()
        if _basis(clearance.get("konzum"), fname) is not None
    }
    konzum_extrapolated = {}
    for fname in FIELDS:
        if fname not in konzum_source_fields or not konzum_pages:
            continue
        sitemap = sitemap_sizes.get("konzum", SITEMAP_SIZES["konzum"])
        # Luna #647 finding 3: the hit rate is a PAGE rate — count the cached
        # HTML pages bearing the field, not the distinct matched EANs (several
        # pages can share one EAN, which would undercount and extrapolate too
        # low). Divided by the total cached HTML pages before extrapolating.
        rate = konzum_page_field_counts.get(fname, 0) / konzum_pages
        # Luna #647 r2 finding 2: Python's round() is ties-to-even, so an
        # exact half would round DOWN (e.g. round(2.5) == 2), understating
        # the extrapolated pages. Use an explicit documented rule:
        # floor(rate * sitemap + 0.5) — half rounds UP, deterministically.
        konzum_extrapolated[fname] = math.floor(rate * sitemap + 0.5)
    konzum_block = {
        "cached_html_pages": konzum_pages,
        "sitemap_size": sitemap_sizes.get("konzum", SITEMAP_SIZES["konzum"]),
        "fields": {
            fname: _weighted(eans, catalogue)
            for fname, eans in konzum_source_fields.items()
        },
        "extrapolated": konzum_extrapolated,
    }

    tommy_block = {
        "register_barcodes_matched": len(tommy_matched),
        "matched_products": len(tommy_matched),
        "fields": {},
        "note": "barcode register only; proves no field availability",
    }

    # Union across cleared sources, deduplicated by product.
    union: dict[str, dict] = {}
    for fname in FIELDS:
        pooled: set[str] = set()
        if _basis(clearance.get("off"), fname) is not None:
            pooled |= off_fields.get(fname, set())
        if _basis(clearance.get("konzum"), fname) is not None:
            pooled |= konzum_fields.get(fname, set())
        # Tommy has no fields; its register match adds nothing measurable.
        union[fname] = _weighted(pooled, catalogue)

    return {
        "snapshot_date": snapshot_date.isoformat(),
        "listed_window_days": LISTED_WINDOW_DAYS,
        "denominator": {
            "products": len(catalogue.products),
            "listings": sum(p.listings for p in catalogue.products.values()),
        },
        "sources": {"off": off_block, "konzum": konzum_block, "tommy": tommy_block},
        "union": union,
        "clearance": clearance,
        "exclusions": {
            "off_recent_edits_days": OFF_FRESHNESS_DAYS,
            "uncleared_sources_denied": [
                name
                for name in ("off", "konzum", "tommy")
                if not (clearance.get(name) or {})
            ],
        },
    }


def write_reports(out_dir: Path, report: dict) -> tuple[Path, Path]:
    """Write CEILING.md and CEILING.json (default: repo evidence dir;
    ``--out-dir`` points at the job dir beside PLAN.md)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "CEILING.md"
    json_path = out_dir / "CEILING.json"
    den = report["denominator"]
    lines = [
        "# Enrichment ceiling — measured per source",
        "",
        f"Snapshot: {report['snapshot_date']} "
        f"(currently listed = chain_prices from "
        f"snapshot − {report['listed_window_days']} days through snapshot, inclusive).",
        f"Denominator: {den['products']} products, {den['listings']} listings "
        "(distinct chain_products.id, grocery scope).",
        "",
        "| source | field | MEASURED products | MEASURED listings | EXTRAPOLATED |",
        "|---|---|---:|---:|---:|",
    ]
    for name in ("off", "konzum", "tommy"):
        block = report["sources"][name]
        for fname, counts in block.get("fields", {}).items():
            extrap = block.get("extrapolated", {}).get(fname, "")
            lines.append(
                f"| {name} | {fname} | {counts['products']} "
                f"| {counts['listings']} | {extrap} |"
            )
        if name == "tommy":
            lines.append(
                f"| tommy | (register only) | {block['matched_products']} | — | — |"
            )
    for fname, counts in report["union"].items():
        lines.append(
            f"| UNION | {fname} | {counts['products']} | {counts['listings']} | — |"
        )
    off = report["sources"]["off"]
    konzum = report["sources"]["konzum"]
    lines += [
        "",
        "Exclusions applied:",
        f"- OFF records edited in the last {OFF_FRESHNESS_DAYS} days: "
        f"{off['excluded_recent_edits']} excluded; missing timestamps: "
        f"{off['excluded_missing_ts']}.",
        f"- Konzum cached HTML pages counted: {konzum['cached_html_pages']} "
        f"(sitemap size {konzum['sitemap_size']}); EXTRAPOLATED = cache hit "
        "rate × sitemap size, kept separate from MEASURED.",
        "- Sources without a documented per-use clearance are denied "
        "(default-deny); Tommy's barcode register alone proves no field "
        "availability.",
        "",
        "Generated by `scripts/enrich/ceiling.py --dry-run` (issue #628).",
        "",
    ]
    md_path.write_text("\n".join(lines), encoding="utf-8")
    json_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return md_path, json_path


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="scripts.enrich.ceiling",
        description="Measured enrichment ceiling per source (dry run only).",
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
        "--snapshot-date",
        default=None,
        help="ISO snapshot date (default: today)",
    )
    ap.add_argument("--off-dump", type=Path, default=DEFAULT_OFF_DUMP)
    ap.add_argument("--konzum-cache", type=Path, default=DEFAULT_KONZUM_CACHE)
    ap.add_argument("--tommy-register", type=Path, default=DEFAULT_TOMMY_REGISTER)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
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
        # Role guard FIRST: a writable role is refused before any read.
        await assert_read_only(conn)
        catalogue = await load_catalogue(conn, load_grocery_scope(), snapshot)
    finally:
        await conn.close()

    off_fields, off_stats = scan_off(args.off_dump, catalogue, snapshot)
    konzum_fields, konzum_page_field_counts, konzum_pages = scan_konzum(
        args.konzum_cache, catalogue
    )
    tommy_matched = scan_tommy(args.tommy_register, catalogue)

    # Clearance (Luna #647): each field carries its documented basis; a
    # field with no basis is denied by aggregate(). OFF is open-licence
    # (TERMS.md: PERMITTED, ODbL/DbCL/CC-BY-SA with attribution). Konzum
    # terms are RESTRICTED (TERMS.md): the cached pages are already on disk
    # from the price-facts run and the ceiling counts them for the
    # family-only staging use — that use is the recorded basis per field.
    # Tommy: register only, no uses.
    clearance = {
        "off": {
            name: "TERMS.md PERMITTED (ODbL/DbCL/CC-BY-SA, attribution)"
            for name in FIELDS
        },
        "konzum": {
            name: "cached price-facts pages on disk; family-only staging "
            "use (TERMS.md RESTRICTED terms, cleared for this use)"
            for name in FIELDS
        },
        "tommy": {},
    }
    report = aggregate(
        catalogue,
        clearance,
        off_fields,
        off_stats,
        konzum_fields,
        konzum_page_field_counts,
        konzum_pages,
        tommy_matched,
        sitemap_sizes=dict(SITEMAP_SIZES),
        snapshot_date=snapshot,
    )
    md_path, json_path = write_reports(args.out_dir, report)
    den = report["denominator"]
    print(
        f"snapshot {report['snapshot_date']}: denominator {den['products']} "
        f"products / {den['listings']} listings; "
        f"union photo {report['union']['photo']['products']}, "
        f"brand {report['union']['brand']['products']}"
    )
    print(f"wrote {md_path} and {json_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(amain(argv))


if __name__ == "__main__":
    raise SystemExit(main())
