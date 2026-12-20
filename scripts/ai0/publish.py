"""AI0-ENRICH#5 (cjena-crawler#333): publish the reviewed AI-0 batch.

The publisher sits AFTER the #332 gate and the #331 validator. It:

1. verifies the BATCH APPROVAL before any write — the trusted review
   artifact (``packet_jsonl`` + its ``packet_sha256``), BOTH evaluation
   sets (the frozen reference set and the unseen holdout), the RC1/RC2/
   RC3/RC7 scoreboard (no regression), protected-field equality (EAN,
   prices, dates byte-identical) and the #338 rollback proof. Any missing
   or changed evidence voids the batch: zero writes;
2. runs the actual #332 :func:`~scripts.ai0.sample_review.gate` over the
   decisions, bound to the trusted artifact digest, and accepts only the
   INTERSECTION of explicitly approved, gate-passed identities and the
   closed [B25] allowlist;
3. transactionally upserts the allowlisted projection into the #551
   tables — ``cjena.ai_product_enrichment``, ``cjena.ai_synonyms``,
   ``cjena.ai_store_names`` — with the full #8 provenance
   (``batch_id``, ``source``, ``model_id``, ``prompt_version``,
   ``validator_version``, ``review_status``, ``reviewed_by``,
   ``reviewed_at``, ``product_kind_class``, ``search_exclusions``).
   Manual (``human``) and earlier-reviewed rows are preserved in the
   upsert predicate; a MANUALLY curated ``products.csv`` row for an EAN
   also keeps precedence — no AI enrichment row is inserted for it, so
   the DB never shadows the preserved manual fallback row (readers
   prefer DB rows); same-batch retries are idempotent (the check and
   the writes are serialized inside one transaction under a per-batch
   advisory lock); two approved entries with the SAME EAN inside one
   batch collapse to ONE reviewed row per barcode (the first approved
   occurrence wins) DOWNSTREAM of the original-digest approval gate —
   the collapse touches the publish projection (DB rows + CSV) only,
   never the reviewed artifact or decisions;
4. stages the #296 fallback (``products.csv`` — comma-delimited
   ``barcode,brand,name,unit,quantity`` with the RAW name/brand/unit/
   quantity and preserved EAN bytes) and the RC3 report
   (``pack_conflicts.csv`` — ``batch_id,work_key,ean,reason``) beside
   their destinations and atomically replaces each. Croatian diacritics
   are preserved UTF-8, never stripped.

Input shapes
------------
``validated`` is an iterable of mappings, one per validated item (the
shape ``validate()`` + the #329 row produce): ``chain``, ``category``,
``confidence``, an identity (``work_key`` or ``key``), a routing verdict
(``route``/``verdict``/``status``), the raw row fields (``ean``, ``unit``,
``quantity``, ``brand``, ``raw_name``, ``store``) and the ``proposal``
mapping. Malformed entries raise ``ValueError`` — fail-closed.

``decisions`` is an iterable of mappings: the #332 review decisions
(``stratum``, ``identity``, ``accepted``, ``bound_sha256``, optional
``proposal``) PLUS one batch-evidence record — a mapping carrying the
``batch_evidence`` key with ``packet_jsonl``, ``packet_sha256`` and the
``evaluation`` evidence (``reference``/``holdout`` sets, ``scoreboard``
rc1/rc2/rc3/rc7 before/after, ``protected_equal``, ``rollback_proven``).

``dsn``/``conn`` select the PostgreSQL boundary: a DSN opens an asyncpg
connection; a ``conn``-like object (asyncpg connection or a test fake
with ``transaction()``/``fetch()``/``execute()``) is used as-is. Without
either, the publish is file-only (fallback + RC3), never touching a DB.
"""

from __future__ import annotations

import csv
import json
import os
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from scripts.ai0.sample_review import (
    _derive_leaf_parent,
    _derive_pack_family,
    _project_publishable,
    _stratum_key,
    gate,
)
from scripts.ai0.validate import batch_sha256

__all__ = ["PublishResult", "publish"]

#: The #296 fallback columns (comma-delimited; service/enrichment_names.py).
PRODUCTS_COLUMNS: tuple[str, ...] = ("barcode", "brand", "name", "unit", "quantity")
#: The RC3 report columns (parent DECISION on #333: no notes).
PACK_CONFLICTS_COLUMNS: tuple[str, ...] = ("batch_id", "work_key", "ean", "reason")

#: The closed product-kind vocabulary of the #551 migration's
#: ``product_kind_class`` CHECK constraint. A proposal ``product_kind``
#: outside this set is stored as ``other`` (never invented).
_KIND_CLASSES: frozenset[str] = frozenset(
    {"fresh_fruit", "juice", "flavoured", "scented", "other"}
)

_BRANCH_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

_INSERT_ENRICHMENT = (
    "INSERT INTO cjena.ai_product_enrichment "
    "(batch_id, ean, display_name, brand, category, pack, bucket_tag, "
    "confidence, product_kind_class, search_exclusions, source, model_id, "
    "prompt_version, validator_version, review_status, reviewed_by, "
    "reviewed_at) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11, $12, "
    "$13, $14, $15, $16, $17::timestamptz)"
)
_INSERT_SYNONYM = (
    "INSERT INTO cjena.ai_synonyms "
    "(batch_id, term, kind, target, source, model_id, prompt_version, "
    "validator_version, review_status, reviewed_by, reviewed_at) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::timestamptz)"
)
_INSERT_STORE_NAME = (
    "INSERT INTO cjena.ai_store_names "
    "(batch_id, store_key, clean_name, source, model_id, prompt_version, "
    "validator_version, review_status, reviewed_by, reviewed_at) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::timestamptz)"
)


@dataclass
class PublishResult:
    """What a publish run did (and, when it did nothing, why)."""

    published: int = 0  # ai_product_enrichment rows inserted
    synonyms: int = 0  # ai_synonyms rows inserted
    store_names: int = 0  # ai_store_names rows inserted
    fallback_rows: int = 0  # rows appended to products.csv
    pack_conflicts: int = 0  # rows appended to pack_conflicts.csv
    wrote: bool = False
    reasons: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Entry parsing (fail-closed)
# ---------------------------------------------------------------------------


def _entry_field(entry: Mapping[str, Any], name: str) -> Any:
    if name in entry:
        return entry[name]
    proposal = entry.get("proposal")
    if isinstance(proposal, Mapping) and name in proposal:
        return proposal[name]
    return None


def _parse_entries(validated: Iterable[object]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for index, raw in enumerate(validated):
        if not isinstance(raw, Mapping):
            raise ValueError(f"validated entry #{index} is not a mapping: {raw!r}")
        identity = raw.get("work_key") or raw.get("key")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError(
                f"validated entry #{index}: identity (work_key or key) must "
                f"be a non-empty string, got {identity!r}"
            )
        chain = raw.get("chain")
        if not isinstance(chain, str) or not chain.strip():
            raise ValueError(
                f"validated entry #{index}: chain must be a non-empty string"
            )
        category = raw.get("category")
        if category is not None and not isinstance(category, str):
            raise ValueError(
                f"validated entry #{index}: category must be a string or null, "
                f"got {category!r}"
            )
        confidence = _entry_field(raw, "confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise ValueError(
                f"validated entry #{index}: confidence must be a number, "
                f"got {confidence!r}"
            )
        route = raw.get("route")
        if route is None:
            verdict = raw.get("verdict")
            if hasattr(verdict, "route"):
                route = verdict.route
            elif isinstance(verdict, Mapping):
                route = verdict.get("route")
            elif isinstance(verdict, str):
                route = verdict
        if route is None:
            route = raw.get("status")
        if route is None:
            route = "unknown"
        proposal = raw.get("proposal")
        if proposal is not None and not isinstance(proposal, Mapping):
            raise ValueError(
                f"validated entry #{index}: proposal must be a mapping or null"
            )
        # cr#589: derive the four-axis stratum key exactly the way
        # ``make_packet`` does for an entry carrying no explicit axis
        # fields, so the entry stratum matches the packet record's.
        source_raw = _entry_field(raw, "source")
        source = (
            source_raw
            if isinstance(source_raw, str) and source_raw.strip()
            else "unknown"
        )
        leaf_parent_raw = _entry_field(raw, "leaf_parent")
        leaf_parent = (
            leaf_parent_raw
            if isinstance(leaf_parent_raw, str) and leaf_parent_raw.strip()
            else _derive_leaf_parent(category)
        )
        entries.append(
            {
                "chain": chain,
                "category": category,
                "confidence": float(confidence),
                "identity": identity,
                "stratum": _stratum_key(
                    chain,
                    category,
                    leaf_parent,
                    source,
                    _derive_pack_family(raw, proposal),
                ),
                "route": str(route),
                "raw_name": raw.get("raw_name"),
                "ean": raw.get("ean"),
                "unit": raw.get("unit"),
                "quantity": raw.get("quantity"),
                "brand": raw.get("brand"),
                "store": raw.get("store"),
                "proposal": proposal,
            }
        )
    return entries


# ---------------------------------------------------------------------------
# Batch evidence
# ---------------------------------------------------------------------------


def _extract_evidence(
    decisions: Iterable[object],
) -> tuple[list[Mapping[str, Any]], Mapping[str, Any] | None]:
    review: list[Mapping[str, Any]] = []
    evidence: Mapping[str, Any] | None = None
    for index, decision in enumerate(decisions):
        if not isinstance(decision, Mapping):
            raise ValueError(f"decision #{index} is not a mapping: {decision!r}")
        if "batch_evidence" in decision:
            evidence = decision["batch_evidence"]
        else:
            review.append(decision)
    return review, evidence


def _verify_evidence(evidence: Mapping[str, Any] | None) -> list[str]:
    """The batch-approval check. Returns the void reasons (empty = OK)."""
    if not isinstance(evidence, Mapping):
        return ["batch_evidence missing"]
    reasons: list[str] = []
    jsonl = evidence.get("packet_jsonl")
    digest = evidence.get("packet_sha256")
    if not isinstance(jsonl, str):
        reasons.append("packet_jsonl missing or not a string")
    if not isinstance(digest, str) or not digest.strip():
        reasons.append("packet_sha256 missing")
    if isinstance(jsonl, str) and isinstance(digest, str) and digest.strip():
        if batch_sha256(jsonl) != digest:
            reasons.append(
                "packet artifact digest mismatch — a changed byte voids the approval"
            )
    evaluation = evidence.get("evaluation")
    if not isinstance(evaluation, Mapping):
        reasons.append("evaluation evidence missing")
        return reasons
    for name in ("reference", "holdout"):
        split = evaluation.get(name)
        if not isinstance(split, Mapping):
            reasons.append(f"evaluation.{name} missing")
            continue
        sha = split.get("sha256")
        if not isinstance(sha, str) or not sha.strip():
            reasons.append(f"evaluation.{name}.sha256 missing")
        count = split.get("n")
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            reasons.append(f"evaluation.{name}.n must be a positive integer")
    reference = evaluation.get("reference")
    holdout = evaluation.get("holdout")
    if (
        isinstance(reference, Mapping)
        and isinstance(holdout, Mapping)
        and reference.get("sha256") == holdout.get("sha256")
    ):
        reasons.append("reference and holdout must be distinct sets")
    scoreboard = evaluation.get("scoreboard")
    if not isinstance(scoreboard, Mapping):
        reasons.append("scoreboard missing")
    else:
        for rc in ("rc1", "rc2", "rc3", "rc7"):
            cell = scoreboard.get(rc)
            if (
                not isinstance(cell, Mapping)
                or "before" not in cell
                or "after" not in cell
            ):
                reasons.append(f"scoreboard.{rc} missing before/after")
            elif not (cell["after"] >= cell["before"]):
                reasons.append(
                    f"scoreboard.{rc} regressed ({cell['after']} < {cell['before']})"
                )
    if evaluation.get("protected_equal") is not True:
        reasons.append("protected-field equality (EAN/prices/dates) not proven")
    if evaluation.get("rollback_proven") is not True:
        reasons.append("rollback-by-batch_id proof (#338) missing")
    return reasons


def _packet_items(jsonl: str) -> dict[str, frozenset[str]]:
    items: dict[str, set[str]] = {}
    for line in jsonl.splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        items.setdefault(record["stratum"], set()).add(record["identity"])
    return {key: frozenset(values) for key, values in items.items()}


def _packet_records(jsonl: str) -> dict[tuple[str, str], Mapping[str, Any]]:
    """The approved artifact's full records keyed by (stratum, identity)."""
    records: dict[tuple[str, str], Mapping[str, Any]] = {}
    for line in jsonl.splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        records[(record["stratum"], record["identity"])] = record
    return records


#: The SOURCE-ONLY row fields a validated entry carries that the #332 gate
#: never compared (it checks stratum/identity coverage and digest bindings
#: only). Luna FIX round 5 on #333 (parent repro, hr#1611 comment
#: 7662433785): these bind to the reviewed source through the packet
#: record's ``review_context`` — the publisher compares each approved
#: entry's values against the approved artifact BEFORE deduplication.
#: Luna FIX round 6 on #333: ``unit`` joins the binding — it is written
#: to products.csv and the DB pack, so a revised copy changing only the
#: unit published against untouched evidence at a29dc6b4.
#: Luna FIX round 8 on #333 (finding at head ea6b4132): ``store`` joins
#: the binding — the publisher derives the branch store_key from it, so
#: a revised copy changing only the store wrote its branch rows under a
#: different store_key against untouched evidence.
_SOURCE_ONLY_FIELDS: tuple[str, ...] = (
    "raw_name",
    "brand",
    "ean",
    "unit",
    "quantity",
    "store",
)


def _verify_decision_binding(
    review: list[Mapping[str, Any]],
    digest: str,
    items: Mapping[str, frozenset[str]],
) -> list[str]:
    """The ORIGINAL-artifact approval check (Luna FIX round 3 on #333,
    finding at head bacccb8d). Every decision must be bound to the
    APPROVED artifact digest — the publisher may not rebind its way
    past the gate — and the decisions must cover the approved
    artifact's identities EXACTLY per stratum: a post-approval shrink,
    swap or extension of the identity set voids the batch. Returns the
    void reasons (empty = OK)."""
    reasons: list[str] = []
    seen: dict[str, set[str]] = {}
    for index, decision in enumerate(review):
        bound = decision.get("bound_sha256")
        if bound != digest:
            reasons.append(
                f"decision #{index} bound to {bound!r}, not the approved "
                f"artifact digest {digest!r} — post-approval rebinding "
                "voids the approval"
            )
        stratum = decision.get("stratum")
        identity = decision.get("identity")
        if isinstance(stratum, str) and isinstance(identity, str):
            seen.setdefault(stratum, set()).add(identity)
    for stratum, identities in items.items():
        if seen.get(stratum) != identities:
            reasons.append(
                f"stratum {stratum!r}: decisions do not cover the approved "
                "artifact exactly — the identity set changed after approval"
            )
    for stratum in seen:
        if stratum not in items:
            reasons.append(f"decision stratum {stratum!r} not in the approved artifact")
    return reasons


def _entry_batch_id(entry: Mapping[str, Any]) -> str:
    proposal = entry["proposal"] or {}
    provenance = proposal.get("provenance")
    batch_id = provenance.get("batch_id", "") if isinstance(provenance, Mapping) else ""
    return batch_id if isinstance(batch_id, str) else ""


def _row_identity(projected: Mapping[str, Any]) -> tuple[Any, ...]:
    """The publish-visible data of one PROJECTED entry: what would land
    in the DB row / products.csv for it. Two same-EAN entries whose row
    identities differ CONFLICT (parent directive, round 3 on #333).
    Luna FIX round 10 on #333 (finding at head 2ab12bcb): ``unit``,
    ``quantity`` and the reviewed pack data join raw_name/brand in the
    comparison — a same-EAN pair differing only in product size/pack
    must CONFLICT (the loser is recorded), never silently collapse to
    the first row's size."""
    return (
        projected["display_name"],
        projected["brand"],
        projected["unit"],
        projected["quantity"],
        projected["pack"],
    )


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _project_item(entry: dict[str, Any]) -> dict[str, Any]:
    """Project one gate-passed entry onto the publishable shape: the
    closed [B25] allowlist projection plus the raw row fields and the
    #8 provenance."""
    proposal = entry["proposal"] or {}
    publishable = _project_publishable(proposal)
    provenance = proposal.get("provenance")
    if not isinstance(provenance, Mapping):
        provenance = {}
    batch_id = provenance.get("batch_id")
    if not isinstance(batch_id, str) or not batch_id.strip():
        batch_id = None
    kind = publishable.get("product_kind")
    kind_class = kind if isinstance(kind, str) and kind in _KIND_CLASSES else "other"
    pack = publishable.get("pack")
    pack_json: str | None = None
    if isinstance(pack, Mapping):
        qty = pack.get("qty")
        unit = pack.get("unit")
        multipack = pack.get("multipack")
        if (
            isinstance(qty, (int, float))
            and not isinstance(qty, bool)
            and isinstance(unit, str)
            and (
                multipack is None
                or (isinstance(multipack, int) and not isinstance(multipack, bool))
            )
        ):
            pack_json = json.dumps(
                {"qty": qty, "unit": unit, "multipack": multipack},
                ensure_ascii=False,
            )
    exclusions = publishable.get("search_exclusions")
    if not isinstance(exclusions, list):
        exclusions = []
    return {
        "batch_id": batch_id,
        "ean": entry["ean"],
        "display_name": entry["raw_name"] if isinstance(entry["raw_name"], str) else "",
        "brand": entry["brand"] if isinstance(entry["brand"], str) else "",
        "category": entry["category"],
        "unit": entry["unit"],
        "quantity": entry["quantity"],
        "pack": pack_json,
        "bucket_tag": publishable.get("staple_bucket_tag"),
        "confidence": entry["confidence"],
        "product_kind_class": kind_class,
        "search_exclusions": json.dumps(exclusions, ensure_ascii=False),
        "source": "ai_proposal",
        "model_id": provenance.get("model_id"),
        "prompt_version": provenance.get("prompt_version"),
        "validator_version": provenance.get("validator_version"),
        "review_status": "reviewed",
        "reviewed_by": provenance.get("reviewed_by"),
        "reviewed_at": _parse_timestamp(provenance.get("reviewed_at")),
        "publishable": publishable,
        "branch": isinstance(proposal.get("branch_names"), list),
    }


# ---------------------------------------------------------------------------
# PostgreSQL boundary
# ---------------------------------------------------------------------------


async def _write_db(
    conn: Any,
    batch_id: str,
    products: list[dict[str, Any]],
    synonyms: list[dict[str, Any]],
    stores: list[dict[str, Any]],
    manual_csv_eans: frozenset[str] = frozenset(),
) -> tuple[int, int, int]:
    """One transaction: per-batch advisory lock, the manual/earlier-
    reviewed preservation checks and the inserts — serialized so a
    same-batch replay is idempotent. ``manual_csv_eans`` are the barcodes
    of the pre-existing (manually curated) products.csv rows: an AI
    enrichment row for such an EAN is skipped so the manual CSV row keeps
    precedence (Luna FIX round 10 on #333)."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", batch_id)

        eans = [p["ean"] for p in products]
        skip_ean: set[str] = set()
        # Luna FIX round 10 on #333 (finding at head 2ab12bcb): readers
        # prefer DB rows over the products.csv fallback, so a manual CSV
        # row with NO human DB row would still be shadowed by an AI DB
        # row — the manual barcodes skip the enrichment insert.
        skip_ean |= manual_csv_eans & set(eans)
        if eans:
            rows = await conn.fetch(
                "SELECT ean FROM cjena.ai_product_enrichment "
                "WHERE ean = ANY($1::text[]) AND batch_id <> $2 "
                "AND (source = 'human' OR review_status = 'reviewed')",
                eans,
                batch_id,
            )
            skip_ean |= {row["ean"] for row in rows}
            rows = await conn.fetch(
                "SELECT ean FROM cjena.ai_product_enrichment "
                "WHERE batch_id = $1 AND ean = ANY($2::text[])",
                batch_id,
                eans,
            )
            skip_ean |= {row["ean"] for row in rows}
        published = 0
        for product in products:
            if product["ean"] in skip_ean:
                continue
            await conn.execute(
                _INSERT_ENRICHMENT,
                batch_id,
                product["ean"],
                product["display_name"],
                product["brand"],
                product["category"],
                product["pack"],
                product["bucket_tag"],
                product["confidence"],
                product["product_kind_class"],
                product["search_exclusions"],
                product["source"],
                product["model_id"],
                product["prompt_version"],
                product["validator_version"],
                product["review_status"],
                product["reviewed_by"],
                product["reviewed_at"],
            )
            published += 1

        terms = sorted({synonym["term"] for synonym in synonyms})
        skip_syn: set[tuple[str, str, str]] = set()
        if terms:
            rows = await conn.fetch(
                "SELECT term, kind, target FROM cjena.ai_synonyms "
                "WHERE term = ANY($1::text[]) AND batch_id <> $2 "
                "AND (source = 'human' OR review_status = 'reviewed')",
                terms,
                batch_id,
            )
            skip_syn |= {(row["term"], row["kind"], row["target"]) for row in rows}
            rows = await conn.fetch(
                "SELECT term, kind, target FROM cjena.ai_synonyms "
                "WHERE batch_id = $1 AND term = ANY($2::text[])",
                batch_id,
                terms,
            )
            skip_syn |= {(row["term"], row["kind"], row["target"]) for row in rows}
        inserted_synonyms = 0
        for synonym in synonyms:
            key = (synonym["term"], synonym["kind"], synonym["target"])
            if key in skip_syn:
                continue
            await conn.execute(
                _INSERT_SYNONYM,
                batch_id,
                synonym["term"],
                synonym["kind"],
                synonym["target"],
                synonym["source"],
                synonym["model_id"],
                synonym["prompt_version"],
                synonym["validator_version"],
                synonym["review_status"],
                synonym["reviewed_by"],
                synonym["reviewed_at"],
            )
            inserted_synonyms += 1

        keys = sorted({store["store_key"] for store in stores})
        skip_store: set[str] = set()
        if keys:
            rows = await conn.fetch(
                "SELECT store_key FROM cjena.ai_store_names "
                "WHERE store_key = ANY($1::text[]) AND batch_id <> $2 "
                "AND (source = 'human' OR review_status = 'reviewed')",
                keys,
                batch_id,
            )
            skip_store |= {row["store_key"] for row in rows}
            rows = await conn.fetch(
                "SELECT store_key FROM cjena.ai_store_names "
                "WHERE batch_id = $1 AND store_key = ANY($2::text[])",
                batch_id,
                keys,
            )
            skip_store |= {row["store_key"] for row in rows}
        inserted_stores = 0
        for store in stores:
            if store["store_key"] in skip_store:
                continue
            await conn.execute(
                _INSERT_STORE_NAME,
                batch_id,
                store["store_key"],
                store["clean_name"],
                store["source"],
                store["model_id"],
                store["prompt_version"],
                store["validator_version"],
                store["review_status"],
                store["reviewed_by"],
                store["reviewed_at"],
            )
            inserted_stores += 1
        return published, inserted_synonyms, inserted_stores


# ---------------------------------------------------------------------------
# File outputs (staged beside the destination, atomically replaced)
# ---------------------------------------------------------------------------


def _read_existing(path: Path) -> list[tuple[str, ...]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        next(reader, None)  # header
        return [tuple(row) for row in reader]


def _atomic_write(
    path: Path, columns: tuple[str, ...], rows: list[tuple[str, ...]]
) -> None:
    staged = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    with staged.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        writer.writerows(rows)
    os.replace(staged, path)


def _write_files(
    out_dir: Path,
    products: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
) -> tuple[int, int]:
    # Luna FIX round 9 on #333 (finding at head 489cb619): each output
    # file is written ONLY when that batch has rows for it — an rc3-only
    # or quarantined batch (zero product rows) no longer atomic-replaces
    # products.csv (which clobbered existing fallback data with the merge
    # of the untouched file), and a product-only batch no longer touches
    # pack_conflicts.csv. A destination with no rows keeps its EXACT prior
    # bytes (or stays absent).
    appended = 0
    if products:
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / "products.csv"
        existing = _read_existing(dest)
        existing_keys = {row[0] for row in existing}
        merged = list(existing)
        for product in products:
            if product["ean"] in existing_keys:
                continue  # the existing (manual) row wins
            merged.append(
                (
                    product["ean"],
                    product["brand"],
                    product["display_name"],
                    str(product["unit"] or ""),
                    str(product["quantity"] or ""),
                )
            )
            # Luna finding on #333 (head 802f3de2): the seen-key set must be
            # updated AS rows are appended, not built once from the existing
            # file — otherwise two same-batch entries with the same EAN both
            # pass the check and both land in products.csv.
            existing_keys.add(product["ean"])
            appended += 1
        _atomic_write(dest, PRODUCTS_COLUMNS, merged)

    appended_conflicts = 0
    if conflicts:
        out_dir.mkdir(parents=True, exist_ok=True)
        conflicts_dest = out_dir / "pack_conflicts.csv"
        existing_conflicts = _read_existing(conflicts_dest)
        existing_conflict_keys = {(row[0], row[1]) for row in existing_conflicts}
        merged_conflicts = list(existing_conflicts)
        for conflict in conflicts:
            key = (conflict["batch_id"], conflict["work_key"])
            if key in existing_conflict_keys:
                continue
            merged_conflicts.append(
                (
                    conflict["batch_id"],
                    conflict["work_key"],
                    conflict["ean"],
                    conflict["reason"],
                )
            )
            appended_conflicts += 1
        _atomic_write(conflicts_dest, PACK_CONFLICTS_COLUMNS, merged_conflicts)
    return appended, appended_conflicts


# ---------------------------------------------------------------------------
# The publisher
# ---------------------------------------------------------------------------


async def publish(
    validated: Iterable[object],
    decisions: Iterable[object],
    out_dir: Path | str,
    *,
    dsn: str | None = None,
    conn: Any | None = None,
) -> PublishResult:
    """Publish one reviewed batch. See the module docstring for the
    contracts; ``out_dir`` receives ``products.csv`` and
    ``pack_conflicts.csv``."""
    out_dir = Path(out_dir)
    entries = _parse_entries(validated)
    review, evidence = _extract_evidence(decisions)

    void = _verify_evidence(evidence)
    if void:
        return PublishResult(reasons=tuple(void))
    assert evidence is not None

    # Luna FIX round 4 on #333 (finding at head 05043d40): the ORIGINAL
    # approval gate is the SOLE publication authority — ONE gate run
    # over the original artifact and the original decisions. No second
    # gate, no rebuilt artifact, no digest rebinding after the gate:
    # the same-EAN dedup operates SOLELY on the gate's approved write
    # rows. The previously rebound second gate let an approved batch
    # publish a modified identity set (e.g. a stratum that failed the
    # original ≥98 % review passed anyway at 100 % on the publisher's
    # own rebinding).
    original_jsonl = evidence["packet_jsonl"]
    original_digest = evidence["packet_sha256"]
    # Luna FIX round 9 on #333 (finding at head 489cb619): a digest-VALID
    # but MALFORMED packet (truncated JSON, a record missing the required
    # stratum/identity keys, a non-object record line) used to raise
    # JSONDecodeError/KeyError/TypeError out of _packet_items()/
    # _packet_records() instead of failing closed. Parse/schema errors
    # void the batch BEFORE any write.
    try:
        original_items = _packet_items(original_jsonl)
        original_records = _packet_records(original_jsonl)
    except (ValueError, KeyError, TypeError) as exc:
        return PublishResult(
            reasons=(
                f"approved artifact packet is malformed ({exc!r}) — the "
                "digest matches but the body does not parse; voided before "
                "any write",
            )
        )

    void = _verify_decision_binding(review, original_digest, original_items)
    if void:
        return PublishResult(reasons=tuple(void))

    try:
        publishable = gate(
            review,
            packet_sha256=original_digest,
            packet_items=original_items,
            packet_jsonl=original_jsonl,
        )
    except (ValueError, KeyError, TypeError) as exc:
        return PublishResult(reasons=(f"gate rejected the batch: {exc}",))

    # The original gate's approved write rows: the identities it
    # explicitly approved, looked up among the validated entries in
    # validated order.
    approved_ids: set[tuple[str, str]] = set()
    for stratum, stratum_decisions in publishable.items():
        for decision in stratum_decisions:
            approved_ids.add((stratum, decision["identity"]))
    items: list[dict[str, Any]] = [
        entry
        for entry in entries
        if entry["route"] == "publish_candidate"
        and (entry["stratum"], entry["identity"]) in approved_ids
    ]

    # Luna FIX round 5 on #333 (parent repro, hr#1611 comment
    # 7662433785): the reviewed projection AND the review context are
    # compared against the approved entry BEFORE deduplication. The gate
    # only checks identity coverage and digest bindings — a REVISED COPY of
    # a validated entry (same work_key/stratum) published its altered
    # source-only fields (raw_name, barcode/ean, quantity, brand) against
    # the untouched original evidence with published=1. Each approved
    # entry's source-only fields must equal the approved artifact record's
    # ``review_context`` bindings, and its closed-allowlist projection must
    # equal the record's ``publishable``; any discrepancy voids the batch
    # with zero writes (fail-closed — no post-approval rebinding).
    records = original_records  # parsed above, BEFORE the gate (round 9)
    binding_reasons: list[str] = []
    for entry in items:
        pair = (entry["stratum"], entry["identity"])
        record = records.get(pair)
        if record is None:
            binding_reasons.append(
                f"entry {entry['identity']!r}: no record in the approved "
                "artifact for its (stratum, identity)"
            )
            continue
        context = record.get("review_context")
        if not isinstance(context, Mapping):
            binding_reasons.append(
                f"entry {entry['identity']!r}: approved artifact record "
                "carries no review_context — source fields unbound"
            )
        else:
            for field in _SOURCE_ONLY_FIELDS:
                if entry.get(field) != context.get(field):
                    binding_reasons.append(
                        f"entry {entry['identity']!r}: source field {field!r} "
                        f"changed after review — validated {entry.get(field)!r}, "
                        f"reviewed {context.get(field)!r}"
                    )
        if _project_publishable(entry["proposal"]) != record.get("publishable"):
            binding_reasons.append(
                f"entry {entry['identity']!r}: reviewed projection changed "
                "after approval — the closed-allowlist projection differs "
                "from the approved artifact's record"
            )
    if binding_reasons:
        return PublishResult(reasons=tuple(binding_reasons))

    # Same-EAN dedup on the approved rows — no artifact rebuild, no
    # digest rebinding: the first approved occurrence wins the barcode
    # slot; a losing occurrence with DIFFERENT publish data is a
    # recorded conflict (parent directive, round 3), never a silent
    # drop. Identical-data duplicates collapse silently.
    winner_by_ean: dict[str, dict[str, Any]] = {}
    deduped_items: list[dict[str, Any]] = []
    collapse_conflicts: list[dict[str, str]] = []
    # Luna FIX round 7 on #333: the provenance batch_id of every entry
    # that EMITS a conflict row (the same-EAN losers here, the rc3_report
    # entries below) — the round-4 provenance verification covers these
    # emission paths too, not just the DB-row paths.
    conflict_entry_ids: list[str] = []
    for entry in items:
        ean = entry["ean"]
        if not isinstance(ean, str) or not ean:
            deduped_items.append(entry)
            continue
        projected = _project_item(entry)
        winner = winner_by_ean.get(ean)
        if winner is None:
            winner_by_ean[ean] = projected
            deduped_items.append(entry)
            continue
        if _row_identity(winner) != _row_identity(projected):
            collapse_conflicts.append(
                {
                    "batch_id": _entry_batch_id(entry),
                    "work_key": str(entry["identity"]),
                    "ean": ean,
                    "reason": "same_ean_conflict",
                }
            )
            conflict_entry_ids.append(_entry_batch_id(entry))
    items = deduped_items

    products: list[dict[str, Any]] = []
    synonyms: list[dict[str, Any]] = []
    stores: list[dict[str, Any]] = []
    # The provenance batch_id of every entry that contributes a row —
    # the batch_id resolution below validates these against the batch
    # evidence BEFORE any write (round 4, finding at head 05043d40).
    row_entry_ids: list[str] = []
    # Same-EAN conflicts (round 3, parent directive): the collapse
    # records a conflict row for each losing occurrence whose publish
    # data differs from the winner's — never a silent drop.
    conflicts: list[dict[str, Any]] = list(collapse_conflicts)
    for entry in entries:
        if entry["route"] == "rc3_report":
            proposal = entry["proposal"] or {}
            provenance = proposal.get("provenance")
            batch_id = (
                provenance.get("batch_id", "")
                if isinstance(provenance, Mapping)
                else ""
            )
            conflicts.append(
                {
                    "batch_id": batch_id if isinstance(batch_id, str) else "",
                    "work_key": entry["identity"],
                    "ean": entry["ean"] if isinstance(entry["ean"], str) else "",
                    "reason": "pack_conflict",
                }
            )
            conflict_entry_ids.append(_entry_batch_id(entry))
    for entry in items:
        projected = _project_item(entry)
        if projected["branch"]:
            proposal = entry["proposal"] or {}
            store = (
                entry["store"]
                if isinstance(entry["store"], str) and entry["store"]
                else entry["identity"]
            )
            store_key = f"{entry['chain']}:{store}"
            for name in proposal.get("branch_names") or []:
                if isinstance(name, str) and _BRANCH_SLUG_RE.match(name):
                    row_entry_ids.append(_entry_batch_id(entry))
                    stores.append(
                        {
                            "store_key": store_key,
                            "clean_name": name,
                            "source": "ai_proposal",
                            "model_id": projected["model_id"],
                            "prompt_version": projected["prompt_version"],
                            "validator_version": projected["validator_version"],
                            "review_status": "reviewed",
                            "reviewed_by": projected["reviewed_by"],
                            "reviewed_at": projected["reviewed_at"],
                        }
                    )
            continue
        if not isinstance(projected["ean"], str) or not projected["ean"]:
            continue
        proposal = entry["proposal"] or {}
        if proposal.get("product_kind") == "ambiguous":
            continue  # ambiguous never publishes
        row_entry_ids.append(_entry_batch_id(entry))
        products.append(projected)
        brand = projected["brand"] or (
            projected["publishable"].get("brand")
            if isinstance(projected["publishable"].get("brand"), str)
            else ""
        )
        for synonym in projected["publishable"].get("synonyms") or []:
            if isinstance(synonym, str) and synonym.strip():
                synonyms.append(
                    {
                        "term": synonym,
                        "kind": "synonym",
                        "target": projected["ean"],
                        "source": "ai_proposal",
                        "model_id": projected["model_id"],
                        "prompt_version": projected["prompt_version"],
                        "validator_version": projected["validator_version"],
                        "review_status": "reviewed",
                        "reviewed_by": projected["reviewed_by"],
                        "reviewed_at": projected["reviewed_at"],
                    }
                )
        for alias in projected["publishable"].get("brand_aliases") or []:
            if isinstance(alias, str) and alias.strip():
                synonyms.append(
                    {
                        "term": alias,
                        "kind": "brand_alias",
                        "target": brand,
                        "source": "ai_proposal",
                        "model_id": projected["model_id"],
                        "prompt_version": projected["prompt_version"],
                        "validator_version": projected["validator_version"],
                        "review_status": "reviewed",
                        "reviewed_by": projected["reviewed_by"],
                        "reviewed_at": projected["reviewed_at"],
                    }
                )

    # Luna FIX round 4 on #333 (finding at head 05043d40): batch_id is
    # derived from the VERIFIED batch evidence (authoritative) and the
    # rows' provenance — never from the products list alone, so a batch
    # of ONLY store names or ONLY synonyms still writes its rows under
    # the verified batch_id (provenance and batch-based rollback stay
    # intact). Inconsistent non-empty identifiers are rejected BEFORE
    # any write. Luna FIX round 7 on #333 (finding at head a5e73ff6):
    # the same verification covers EVERY conflict-row emission path
    # (same-EAN losers, rc3_report entries) — their entry provenance is
    # validated against the evidence too, and every emitted conflict row
    # carries the VERIFIED batch ID.
    evidence_batch_id = evidence.get("batch_id")
    if evidence_batch_id is not None and (
        not isinstance(evidence_batch_id, str) or not evidence_batch_id.strip()
    ):
        return PublishResult(
            reasons=(
                "batch evidence batch_id must be a non-empty string, got "
                f"{evidence_batch_id!r}",
            )
        )
    nonempty_row_ids = {rid for rid in row_entry_ids if rid}
    nonempty_conflict_ids = {rid for rid in conflict_entry_ids if rid}
    all_provenance_ids = nonempty_row_ids | nonempty_conflict_ids
    if evidence_batch_id:
        batch_id = evidence_batch_id
        inconsistent = all_provenance_ids - {evidence_batch_id}
        if inconsistent:
            return PublishResult(
                reasons=(
                    "row provenance batch_id(s) "
                    f"{sorted(inconsistent)} inconsistent with the batch "
                    f"evidence batch_id {evidence_batch_id!r} — rejected "
                    "before any write",
                )
            )
    elif len(all_provenance_ids) > 1:
        return PublishResult(
            reasons=(
                f"row provenance batch_ids {sorted(all_provenance_ids)} disagree "
                "and the batch evidence carries no batch_id — rejected "
                "before any write",
            )
        )
    elif all_provenance_ids:
        batch_id = next(iter(all_provenance_ids))
    else:
        batch_id = ""

    # Luna FIX round 7 on #333: EVERY emitted conflict row (same_ean_conflict
    # AND rc3_report pack_conflict) carries the VERIFIED batch ID — an
    # empty or per-entry provenance no longer writes the conflict under ""
    # or under a stale identifier (the inconsistency rejection above makes
    # the stamping safe: any non-empty provenance already equals the
    # verified batch_id, an empty one is replaced by it).
    for conflict in conflicts:
        conflict["batch_id"] = batch_id

    # Luna finding on #333 (head 802f3de2): two approved entries with the
    # SAME EAN inside one batch must collapse to ONE reviewed row per
    # barcode — the first approved occurrence wins — BEFORE either
    # boundary sees them. Otherwise the CSV writer appended the EAN twice
    # (its seen-key set was built once from the existing file) and the DB
    # transaction could hit a unique-EAN duplicate-key failure and roll
    # the whole batch back.
    seen_eans: set[str] = set()
    deduped_products: list[dict[str, Any]] = []
    for product in products:
        if product["ean"] in seen_eans:
            continue
        seen_eans.add(product["ean"])
        deduped_products.append(product)
    products = deduped_products

    seen_syn: set[tuple[str, str, str]] = set()
    deduped_synonyms: list[dict[str, Any]] = []
    for synonym in synonyms:
        key = (synonym["term"], synonym["kind"], synonym["target"])
        if key in seen_syn:
            continue
        seen_syn.add(key)
        deduped_synonyms.append(synonym)
    synonyms = deduped_synonyms

    seen_store: set[tuple[str, str]] = set()
    deduped_stores: list[dict[str, Any]] = []
    for store in stores:
        key = (store["store_key"], store["clean_name"])
        if key in seen_store:
            continue
        seen_store.add(key)
        deduped_stores.append(store)
    stores = deduped_stores

    # Luna FIX round 10 on #333 (finding at head 2ab12bcb): a MANUALLY
    # curated products.csv row for an EAN must keep manual precedence
    # even when the DB carries NO human row — readers prefer DB rows over
    # the CSV fallback, so an AI enrichment row for such an EAN would
    # publish the AI name over the preserved manual one. The existing
    # fallback barcodes are collected BEFORE the upsert and skip the DB
    # enrichment insert (the CSV merge below already preserves them).
    manual_csv_eans: set[str] = set()
    existing_products_csv = out_dir / "products.csv"
    if existing_products_csv.exists():
        for csv_row in _read_existing(existing_products_csv):
            if csv_row and csv_row[0]:
                manual_csv_eans.add(csv_row[0])

    published = synonyms_inserted = stores_inserted = 0
    if conn is None and dsn is None:
        # File-only boundary: the published count is the allowlisted
        # projection handed to the fallback (no DB rows to count).
        published = len(products)
    elif conn is not None:
        published, synonyms_inserted, stores_inserted = await _write_db(
            conn, batch_id, products, synonyms, stores, frozenset(manual_csv_eans)
        )
    else:
        import asyncpg

        pg_conn = await asyncpg.connect(dsn)
        try:
            published, synonyms_inserted, stores_inserted = await _write_db(
                pg_conn,
                batch_id,
                products,
                synonyms,
                stores,
                frozenset(manual_csv_eans),
            )
        finally:
            await pg_conn.close()

    fallback_rows, pack_conflicts = _write_files(out_dir, products, conflicts)
    # Luna FIX round 9 on #333: ``wrote`` reports whether ANY row landed
    # anywhere — a zero-row batch (e.g. quarantined-only) touched no
    # destination and reports wrote=False.
    return PublishResult(
        published=published,
        synonyms=synonyms_inserted,
        store_names=stores_inserted,
        fallback_rows=fallback_rows,
        pack_conflicts=pack_conflicts,
        wrote=bool(
            published
            or synonyms_inserted
            or stores_inserted
            or fallback_rows
            or pack_conflicts
        ),
    )
