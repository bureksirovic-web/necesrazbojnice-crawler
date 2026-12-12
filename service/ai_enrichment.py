"""AI0-ENRICH#9 (cjena-crawler#337, epic #305): readers for the reviewed
enrichment tables.

Two cached, read-only loader interfaces over the #336 review tables
(``cjena.ai_product_enrichment`` and ``cjena.ai_synonyms``):

* :func:`load_reviewed_names` — the RC7 ``display_name`` input. Rows are
  keyed by :func:`common.barcodes.global_ean_key` and carry the reviewed
  display name + brand. Precedence is manual (``source='human'``) >
  reviewed (``review_status='reviewed'``) > auto_validated > raw: the
  table rows outrank the #296 comma-separated ``products.csv`` fallback
  (:mod:`service.enrichment_names`), which fills the remaining keys; an
  absent/unreadable table falls back to that CSV, and an absent/malformed
  CSV leaves the key simply missing. Never an exception, never a guess.
* :func:`load_synonyms` — the RC2 query-expansion input. Only the #333
  kind allowlist (``synonym``, ``colloquial``, ``brand_alias``) and the
  approved statuses (``reviewed``, ``auto_validated``) are visible;
  ``proposed``/``quarantined``/``rejected``/``rolled_back`` never surface.
  There is no file fallback for synonyms: an absent table yields {}.

Contract (ticket #337):

* LAZY + CACHED — nothing is read at import time; the first call that
  needs a table loads it once per process and publishes an immutable
  snapshot (:func:`invalidate_cache` / ``refresh=True`` replace it whole,
  atomically — readers never see a partial table);
* TABLE WHEN PRESENT — the review tables are read when they exist; a
  missing table (or any fetch failure) degrades to the #296 CSV for names
  and to nothing for synonyms;
* HOT PATH PURE — :func:`lookup_reviewed_name` / :func:`lookup_synonym`
  are dict lookups on the published snapshot: no DB, no filesystem, no
  network, no model call after preload (the request-path p95 is the
  integration check's, not this module's);
* PROVENANCE CARRIED — every entry keeps its ``source``,
  ``review_status`` and ``batch_id`` so the rollback drill (#338) can
  prove a rolled-back batch disappears; ties inside one tier are broken
  deterministically by ``(batch_id, id)``, never by row order;
* NO LLM — this module never calls a model; the names arrive pre-reviewed.

Values are stored as published: Croatian diacritics preserved UTF-8
(Dječja, Čokolino), leading zeros stripped in the EAN KEY (via
``global_ean_key``) and preserved in the published value.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from common.barcodes import global_ean_key
from service.enrichment_names import enrichment_names_table

logger = logging.getLogger(__name__)

#: Review statuses whose rows are approved to surface. ``proposed`` is
#: unreviewed, ``quarantined`` uncertain, ``rejected``/``rolled_back``
#: withdrawn — none of them ever becomes visible (owner final review
#: 2026-12-10: uncertain items are quarantined, not published).
VISIBLE_STATUSES = ("reviewed", "auto_validated")

#: The #333 kind allowlist for synonyms — the ONLY publishable kinds.
VISIBLE_SYN_KINDS = ("synonym", "colloquial", "brand_alias")

#: Tier ranks, higher wins. manual (source=human) outranks reviewed,
#: which outranks auto_validated; the #296 CSV rows are the raw tier.
_TIER_RANK = {"manual": 3, "reviewed": 2, "auto_validated": 1, "raw": 0}

_NAMES_SQL = (
    "SELECT ean, display_name, brand, source, review_status, batch_id, id "
    "FROM cjena.ai_product_enrichment "
    "WHERE review_status IN ('reviewed', 'auto_validated')"
)

_SYNONYMS_SQL = (
    "SELECT term, kind, target, source, review_status, batch_id, id "
    "FROM cjena.ai_synonyms "
    "WHERE review_status IN ('reviewed', 'auto_validated') "
    "AND kind IN ('synonym', 'colloquial', 'brand_alias')"
)

#: The loader's read contract: ``fetch(sql) -> list[dict]`` (one dict per
#: row, values as the database delivers them). An asyncpg-backed fetch or
#: a test double; raising (e.g. relation does not exist) means "table
#: absent" and degrades to the fallback, never to an error.
RowFetch = Callable[[str], list[dict]]

_lock = threading.Lock()
#: Published snapshots; ``None`` = not loaded yet. A published snapshot is
#: never mutated after publication (atomic whole-dict replacement on
#: invalidate/refresh), so lock-free reads of a published entry are safe.
_names_cache: dict[str, ReviewedName] | None = None
_synonyms_cache: dict[str, Synonym] | None = None


@dataclass(frozen=True)
class ReviewedName:
    """One reviewed display-name row, keyed by global EAN key."""

    display_name: str
    brand: str | None
    source: str
    review_status: str
    batch_id: str
    #: Precedence tier: manual | reviewed | auto_validated | raw.
    tier: str

    def to_enrichment(self) -> tuple[str, str]:
        """The #296 ``(brand, name)`` shape the RC7 display_name hook
        consumes as ``canonical_name(enrichment=...)``."""
        return (self.brand or "", self.display_name)


@dataclass(frozen=True)
class Synonym:
    """One approved synonym row for the RC2 query-expansion hook."""

    term: str
    kind: str
    target: str
    source: str
    review_status: str
    batch_id: str


def _row_id(row: dict) -> int:
    """Numeric row id for the deterministic tie-break; unparsable -> 0."""
    try:
        return int(str(row.get("id") or 0))
    except ValueError:
        return 0


def _status_tier(source: str, status: str) -> str:
    if source == "human":
        return "manual"
    if status == "reviewed":
        return "reviewed"
    return "auto_validated"


def _build_names_table(rows: list[dict]) -> dict[str, ReviewedName]:
    """Reduce fetched rows to the key -> entry table.

    Rows with no global EAN key, an invisible review status or no usable
    display name are skipped (never guessed). Same-key rows are resolved
    by ``(tier rank, batch_id, id)`` — a pure function of the rows, never
    of their order.
    """
    best: dict[str, tuple[tuple[int, str, int], ReviewedName]] = {}
    for row in rows:
        key = global_ean_key(row.get("ean"))
        if key is None:
            continue
        status = (row.get("review_status") or "").strip()
        if status not in VISIBLE_STATUSES:
            continue
        name = (row.get("display_name") or "").strip()
        if not name:
            continue
        source = (row.get("source") or "").strip()
        tier = _status_tier(source, status)
        batch_id = (row.get("batch_id") or "").strip()
        rank = (_TIER_RANK[tier], batch_id, _row_id(row))
        entry = ReviewedName(
            display_name=name,
            brand=(row.get("brand") or "").strip() or None,
            source=source,
            review_status=status,
            batch_id=batch_id,
            tier=tier,
        )
        current = best.get(key)
        if current is None or rank > current[0]:
            best[key] = (rank, entry)
    return {key: value[1] for key, value in best.items()}


def _build_synonyms_table(rows: list[dict]) -> dict[str, Synonym]:
    """Reduce fetched synonym rows to the term -> entry table.

    Defensive re-filter on the #333 kind allowlist and the approved
    statuses (the SQL filters too); an empty term or target is skipped.
    Deterministic winner per term: ``(status rank, batch_id, id)``.
    """
    best: dict[str, tuple[tuple[int, str, int], Synonym]] = {}
    for row in rows:
        term = (row.get("term") or "").strip()
        target = (row.get("target") or "").strip()
        kind = (row.get("kind") or "").strip()
        status = (row.get("review_status") or "").strip()
        if (
            not term
            or not target
            or kind not in VISIBLE_SYN_KINDS
            or status not in VISIBLE_STATUSES
        ):
            continue
        batch_id = (row.get("batch_id") or "").strip()
        rank = (2 if status == "reviewed" else 1, batch_id, _row_id(row))
        entry = Synonym(
            term=term,
            kind=kind,
            target=target,
            source=(row.get("source") or "").strip(),
            review_status=status,
            batch_id=batch_id,
        )
        current = best.get(term)
        if current is None or rank > current[0]:
            best[term] = (rank, entry)
    return {term: value[1] for term, value in best.items()}


def load_reviewed_names(
    fetch: RowFetch | None = None,
    *,
    refresh: bool = False,
    csv_path: Path | None = None,
) -> dict[str, ReviewedName]:
    """Return the reviewed display-name table ``global_ean_key -> entry``.

    Reads ``cjena.ai_product_enrichment`` through ``fetch`` when it is
    present; on any fetch failure (including a missing table) and for keys
    the table does not cover, falls back to the #296 ``products.csv`` raw
    rows (``csv_path`` overrides the default location). An absent table
    AND an absent/malformed CSV yield an empty table, never an exception.
    Cached per process; ``refresh=True`` or :func:`invalidate_cache`
    replaces the snapshot. The returned mapping must be treated as
    read-only.
    """
    global _names_cache
    if not refresh:
        cached = _names_cache
        if cached is not None:
            return cached
    with _lock:
        if not refresh and _names_cache is not None:
            return _names_cache
        table: dict[str, ReviewedName] = {}
        rows: list[dict] | None = None
        if fetch is not None:
            try:
                rows = fetch(_NAMES_SQL)
            except Exception as exc:  # noqa: BLE001 - table absent / loader
                logger.warning(
                    "ai_enrichment: reviewed-names table unreadable "
                    "(%s); falling back to the #296 CSV",
                    exc,
                )
        if rows is not None:
            table = _build_names_table(rows)
        # Raw tier: the #296 CSV fills the keys the table does not cover.
        for key, (brand, name) in enrichment_names_table(csv_path).items():
            if key in table or not name:
                continue
            table[key] = ReviewedName(
                display_name=name,
                brand=brand or None,
                source="retailer_raw",
                review_status="raw",
                batch_id="",
                tier="raw",
            )
        _names_cache = table
        return table


def load_synonyms(
    fetch: RowFetch | None = None, *, refresh: bool = False
) -> dict[str, Synonym]:
    """Return the approved synonym table ``term -> entry``.

    Reads ``cjena.ai_synonyms`` through ``fetch`` when it is present; an
    absent table (or any fetch failure) yields an empty table — synonyms
    have no file fallback. Only the #333 kind allowlist and the approved
    statuses are visible. Cached per process; ``refresh=True`` or
    :func:`invalidate_cache` replaces the snapshot. Read-only.
    """
    global _synonyms_cache
    if not refresh:
        cached = _synonyms_cache
        if cached is not None:
            return cached
    with _lock:
        if not refresh and _synonyms_cache is not None:
            return _synonyms_cache
        rows: list[dict] | None = None
        if fetch is not None:
            try:
                rows = fetch(_SYNONYMS_SQL)
            except Exception as exc:  # noqa: BLE001 - table absent / loader
                logger.warning(
                    "ai_enrichment: synonyms table unreadable (%s); "
                    "yielding an empty table",
                    exc,
                )
        _synonyms_cache = _build_synonyms_table(rows or [])
        return _synonyms_cache


def invalidate_cache() -> None:
    """Drop the process caches; the next call re-reads (whole-snapshot
    replacement). Intended for the rollback drill (#338), tests and
    process-level reloads — never the request path."""
    global _names_cache, _synonyms_cache
    with _lock:
        _names_cache = None
        _synonyms_cache = None


def lookup_reviewed_name(ean: str | None) -> ReviewedName | None:
    """Hot-path lookup on the published snapshot (no I/O after preload).

    ``None`` when the snapshot was never loaded, the code carries no
    global EAN key, or no reviewed row covers it — callers degrade to the
    legacy raw name, never to a guess.
    """
    table = _names_cache
    if table is None:
        return None
    key = global_ean_key(ean)
    if key is None:
        return None
    return table.get(key)


def lookup_synonym(term: str | None) -> Synonym | None:
    """Hot-path synonym lookup on the published snapshot (no I/O)."""
    table = _synonyms_cache
    if table is None or not term:
        return None
    return table.get(term.strip())
