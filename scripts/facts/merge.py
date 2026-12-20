"""cr#584 (GROCERY F5·D, epic cr#577 scope v2 ruling 1): merge the #582
classification into a ``cjena.product_facts`` batch, deterministically, and
load it into a staging DB.

``merge_facts(classified)`` collapses the per-product classification rows into
product_facts batch rows:

  * one row per ``product_id`` — a repeated product_id whose group disagrees on
    (leaf_id, review_status) is a conflict and collapses to unknown
    (confidence 0), never a picked winner;
  * ``source`` normalised to the CHECK set (rule->rule, off->OFF, retailer /
    qwen / review pass through, anything else -> rule);
  * ``commodity`` = the leaf's taxonomy parent (no new generator);
  * ``clean_name`` / ``variant`` / ``brand`` come from the row when supplied
    (clean_name v1 = ``products.display_name``; batch 1 leaves them NULL);
  * ``input_hash`` = sha256 over the canonical row, so shuffling the input
    yields identical rows and identical hashes (deterministic merge).

``load_staging(dsn, rows, taxonomy_sha, rules_sha, ...)`` applies
``service/db/migrations/2026-12-13_product_facts.sql``, inserts ``facts_batch``
+ ``product_facts`` (+ ``offer_pack``) for one batch and flips
``cjena.facts_head`` to it. Flipping the head back to NULL restores the empty
(batch 0) active set.

The manual seed combines kind_qwen.tsv and the v3/v4 retries by confidence.
Published pass-2 rows win over those candidates. A verifier rejection vetoes
all Qwen rows for that product. Only products with no other decision qualify.

Read-only against the frozen snapshot. Writes default to staging.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit


REPO = Path(__file__).resolve().parents[2]
JOB = Path(
    os.environ.get("CJENA_FACTS_JOB")
    or Path.home() / "Research/jobs/2026-12-06-cjena-hr"
)
MIGRATION = REPO / "service" / "db" / "migrations" / "2026-12-13_product_facts.sql"
TAXONOMY = REPO / "data" / "taxonomy.yaml"
OFF_MAP = REPO / "data" / "off_map.yaml"

OVERRIDES = REPO / "data" / "facts_overrides.tsv"
DEFAULT_QWEN_DIR = JOB / "facts-20261213"
STAGING_DB = "cjena_stage_grocery"
STAGING_DSN = f"postgresql:///{STAGING_DB}?host=/run/postgresql"


CREDENTIAL_NAME = "importer-db-password.cred"
PROD_QUERY_ALLOW = frozenset({"sslmode"})
PROD_DSN = "postgresql://cjena_rw@127.0.0.1:5432/cjena"


def credential_password() -> str | None:
    """Writer password from the systemd credential, never from env/argv/files
    this code writes. None when the credential is not delivered."""
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if not cred_dir:
        return None
    try:
        return (Path(cred_dir) / CREDENTIAL_NAME).read_text("utf-8").strip() or None
    except OSError:
        return None


def production_dsn(parser: argparse.ArgumentParser, dsn: str | None) -> str:
    """Production DSN = password-free URI + the systemd credential.

    A DSN carrying a password (argv or env) is refused; a missing credential
    fails closed. Messages never echo the DSN or the password."""
    raw = dsn or PROD_DSN
    userinfo = raw.split("//", 1)[-1].rsplit("@", 1)[0] if "@" in raw else ""
    if ":" in userinfo:
        parser.error(
            "--prod refuses a DSN that carries a password; the writer password "
            f"comes only from the systemd credential {CREDENTIAL_NAME}"
        )
    try:
        uri = urlsplit(raw)
        port = uri.port
    except ValueError:
        parser.error("invalid PostgreSQL URI")
    if any(k.lower() not in PROD_QUERY_ALLOW for k, _ in parse_qsl(uri.query, True)):
        parser.error(
            "--prod accepts only these DSN query parameters: "
            + ", ".join(sorted(PROD_QUERY_ALLOW))
        )
    password = credential_password()
    if not password:
        parser.error(
            f"missing systemd credential {CREDENTIAL_NAME} "
            "(start through cjena-facts.service with LoadCredentialEncrypted=)"
        )
    user = quote(uri.username or "cjena_rw", safe="")
    host = uri.hostname or "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    port = f":{port}" if port else ""
    netloc = f"{user}:{quote(password, safe='')}@{host}{port}"
    return uri._replace(netloc=netloc).geturl()


def check_target(parser: argparse.ArgumentParser, dsn: str, prod: bool) -> str:
    """Check the database name before any connection. Disallow DSN overrides."""
    try:
        uri = urlsplit(dsn)
    except ValueError:
        parser.error("invalid PostgreSQL URI")
    if (
        uri.scheme not in ("postgres", "postgresql")
        or uri.fragment
        or any(
            k.lower() in {"database", "dbname", "service"}
            for k, _ in parse_qsl(uri.query)
        )
    ):
        parser.error("expected a PostgreSQL URI without database overrides")
    if prod:
        if uri.path != "/cjena":
            parser.error("--prod requires the cjena database")
    elif not re.fullmatch(r"/cjena_stage_[a-zA-Z0-9_]+", uri.path):
        parser.error("expected cjena_stage_* database (production requires --prod)")
    return uri.path[1:]


def artifact_paths(
    parser: argparse.ArgumentParser, database: str, directory: Path | None
) -> tuple[Path | None, Path | None]:
    """Only the grocery staging clone shares IDs with the legacy snapshot.

    Other databases opt in with --qwen-dir containing a .database file
    naming the target and their own facts_overrides.tsv, if any.
    """
    explicit = directory is not None
    if database == STAGING_DB:
        directory = directory or DEFAULT_QWEN_DIR
        # Luna #626 r10 f2: an explicitly supplied --qwen-dir must carry a
        # matching .database marker too; only the implicit default grocery
        # dir (which shares IDs with the legacy snapshot) keeps the shortcut.
        if not explicit and not (directory / ".database").exists():
            return directory, OVERRIDES
    elif directory is None:
        return None, None
    marker = directory / ".database"
    if not marker.is_file() or marker.read_text().strip() != database:
        parser.error("--qwen-dir needs a matching .database file")
    if any(path.is_symlink() for path in directory.iterdir()):
        parser.error("database-bound artifacts must be local files")
    return directory, directory / "facts_overrides.tsv"


# source values the product_facts.source CHECK accepts.
_SOURCES = {"rule", "OFF", "retailer", "qwen", "review"}

# product_facts.product_id is a PostgreSQL integer (signed int32) —
# service/db/migrations/2026-12-13_product_facts.sql (Luna #640 review
# round 2, finding 5).
_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1

# #706 (PR #640 review round): the refresh state keys of a facts_batch
# report that refresh.py consumes (fold checkpoint, scope, fingerprints).
# A manual seed batch carries them forward from the prior head so the next
# refresh is not a cold start over the seeded decisions.
_REFRESH_STATE_KEYS = (
    "refresh_checkpoint",
    "last_price_date",
    "fold_keys",
    "excluded_fold_keys",
    "scope_chains",
    "scope_pairs",
    "scope_product_ids",
    "scope_product_chains",
    "scope_by_chain",
    "listing_fingerprints",
)


def _leaf_by_id() -> dict[str, dict]:
    import yaml

    doc = yaml.safe_load(TAXONOMY.read_text(encoding="utf-8"))
    return {leaf["id"]: leaf for leaf in doc["leaves"]}


def _norm_source(raw: str | None) -> str:
    """Map a classification source onto the product_facts CHECK set."""
    s = (raw or "").strip()
    if s == "off":
        return "OFF"
    if s in _SOURCES:
        return s
    # blank (abstain) or conflict-unknown etc. -> rule; review_status carries
    # the unknown/conflict state, source only names the last evidence kind.
    return "rule"


def _input_hash(rec: dict) -> str:
    parts = [
        str(rec["product_id"]),
        rec["leaf_id"] or "",
        rec["commodity"] or "",
        rec["variant"] or "",
        rec["brand"] or "",
        rec["clean_name"] or "",
        f"{float(rec['confidence']):.4f}",
        rec["source"],
        rec["review_status"],
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def merge_facts(
    classified: list[dict], *, by_id: dict[str, dict] | None = None
) -> list[dict]:
    """Merge classification rows into product_facts rows, sorted by product_id.

    Deterministic: the output (and each row's input_hash) is identical no
    matter how the input rows are ordered.
    """
    if by_id is None:
        by_id = _leaf_by_id()
    groups: dict[int, list[dict]] = {}
    for row in classified:
        # Luna #640 review round 2 (finding 5): product_facts.product_id is a
        # PostgreSQL integer (signed int32) — an out-of-range id must fail
        # the seed loudly, never truncate at the DB boundary.
        pid = _strict_pid(row["product_id"])
        if pid is None:
            raise ValueError(
                f"product_id outside signed int32 range: {row['product_id']!r}"
            )
        groups.setdefault(pid, []).append(row)

    out: list[dict] = []
    for product_id in sorted(groups):
        rows = groups[product_id]
        # Conflict is disagreement on (leaf_id, review_status) OR on the
        # product details (commodity/variant/brand/clean_name): a group whose
        # rows describe different products is quarantined to unknown, never a
        # picked winner. Rows agreeing everywhere are combined deterministically
        # — source: OFF wins over rule; confidence: the maximum — so shuffling
        # the input yields identical rows and identical hashes.
        keys = {(r.get("leaf"), r.get("review_status")) for r in rows}
        aux = {
            (
                r.get("commodity"),
                r.get("variant"),
                r.get("brand"),
                r.get("clean_name"),
            )
            for r in rows
        }
        first = dict(rows[0])
        if len(keys) > 1 or len(aux) > 1:
            # conflict across the group -> unknown, never a picked winner.
            # The source records the quarantine decision (``review`` — the
            # schema's CHECK set), so a quarantined conflict never looks like
            # a rule decision (Luna PR #605 round 19).
            conflict = True
            leaf_id = None
            review_status = "unknown"
            source = "review"
            confidence = 0.0
        else:
            conflict = False
            leaf_id = first.get("leaf") or None
            review_status = first.get("review_status") or "unknown"
            sources = {_norm_source(r.get("source")) for r in rows}
            # Deterministic precedence: the strongest corroborating source wins.
            source = next(
                s for s in ("OFF", "retailer", "qwen", "review", "rule") if s in sources
            )
            confidence = max(float(r.get("confidence") or 0) for r in rows)
        leaf = by_id.get(leaf_id) if leaf_id else None
        rec = {
            "product_id": product_id,
            "leaf_id": leaf_id,
            # commodity is always the leaf's taxonomy parent (Luna PR #605
            # round 6): a supplied value can misgroup products.
            "commodity": leaf.get("parent") if leaf else None,
            "variant": None if conflict else first.get("variant"),
            "brand": None if conflict else first.get("brand"),
            "clean_name": None if conflict else first.get("clean_name"),
            "confidence": confidence,
            "source": source,
            "review_status": review_status,
        }
        rec["input_hash"] = _input_hash(rec)
        out.append(rec)
    return out


def _conflict_products(classified: list[dict]) -> int:
    """Luna PR #605 round 19: a conflicting group collapses to unknown with
    source='rule' — the product_facts CHECK set has no conflict value, so the
    provenance is reported SEPARATELY instead of silently stored as a rule
    decision. Counts products whose group disagrees on (leaf, review_status)
    or on the product details, exactly as merge_facts groups them."""
    groups: dict[int, list[dict]] = {}
    for r in classified:
        groups.setdefault(int(r["product_id"]), []).append(r)
    n = 0
    for rows in groups.values():
        keys = {(r.get("leaf"), r.get("review_status")) for r in rows}
        aux = {
            (r.get("commodity"), r.get("variant"), r.get("brand"), r.get("clean_name"))
            for r in rows
        }
        if len(keys) > 1 or len(aux) > 1:
            n += 1
    return n


def merge_packs(pack_rows: list[dict]) -> list[dict]:
    """Map pack.tsv rows onto cjena.offer_pack rows (one per chain_product_id).

    Deterministic: sorted by chain_product_id, input_hash over the canonical
    row. family/price fields default for batch 1 (no Qwen).
    """
    out: list[dict] = []
    seen: dict[int, list[dict]] = {}
    for row in pack_rows:
        cp = int(row["chain_product_id"])
        raw_count = row.get("pack_count")
        pack_count = _int(raw_count)
        # A supplied-but-fractional pack_count is quarantined, never truncated
        # (Luna PR #605 round 7). An absent one stays None.
        if raw_count not in (None, "") and pack_count is None:
            continue
        inner_qty = _num(row.get("pack_qty"))
        size = _num(row.get("base_quantity"))
        # Non-finite supplied quantities/sizes quarantine the row (Luna PR
        # #605 round 12); an absent one stays None.
        if row.get("pack_qty") not in (None, "") and inner_qty is None:
            continue
        if row.get("base_quantity") not in (None, "") and size is None:
            continue
        # Supplied non-positive quantities/sizes quarantine the row (Luna PR
        # #605 round 15): a 0/negative pack size would poison the unit-price
        # comparison downstream. Absent stays None; only a SUPPLIED value is
        # rejected.
        if inner_qty is not None and inner_qty <= 0:
            continue
        if size is not None and size <= 0:
            continue
        rec = {
            "chain_product_id": cp,
            "family": row.get("family") or None,
            "inner_qty": inner_qty,
            "pack_count": pack_count,
            "size": size,
            "wholesale_case": False,
            "evidence": row.get("rule") or None,
            "price_dependent": False,
            "price_basis_date": None,
        }
        rec["input_hash"] = hashlib.sha256(
            "|".join(
                [
                    str(cp),
                    rec["family"] or "",
                    str(rec["inner_qty"]),
                    str(rec["pack_count"]),
                    str(rec["size"]),
                    rec["evidence"] or "",
                ]
            ).encode("utf-8")
        ).hexdigest()
        seen.setdefault(cp, []).append(rec)
    for cp in sorted(seen):
        recs = seen[cp]
        # Canonical winner: sort the group's rows by their input_hash so the
        # choice is a pure function of the multiset. If the group disagrees on
        # any pack field, no row wins — a conflicting chain_product_id is
        # rejected (quarantined) rather than guessing a package size.
        keys = {
            (r["family"], r["inner_qty"], r["pack_count"], r["size"], r["evidence"])
            for r in recs
        }
        if len(keys) > 1:
            continue
        recs.sort(key=lambda r: r["input_hash"])
        out.append(recs[0])
    return out


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        f = float(str(v).replace(",", "."))
    except ValueError:
        return None
    # Non-finite quantities/sizes are quarantined, never published (Luna
    # PR #605 round 12).
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _int(v: Any) -> int | None:
    """Strict integer parse: a fractional value is NOT truncated (Luna PR
    #605 round 7 — 1.5 must not become 1); it yields None and the row is
    quarantined by the caller."""
    if v is None or v == "":
        return None
    s = str(v).strip().replace(",", ".")
    try:
        f = float(s)
    except ValueError:
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None  # NaN / ±inf are quarantined, never converted (Luna r8)
    if f != int(f):
        return None
    return int(f)


def _strict_pid(v: Any) -> int | None:
    """Strict integral product ID from a Qwen row or pass-2 decision
    (Luna #640 review round): booleans, fractional, non-finite and
    overflowing values are rejected, never coerced — ``1.5`` must not
    become product 1, ``true`` must not become 1, ``1e999`` (inf) must
    not raise OverflowError inside ``int()``. Review round 2 (finding 5):
    the result must also fit a PostgreSQL integer (signed int32), so
    ``2**31`` and beyond are rejected instead of reaching the DB."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if _INT32_MIN <= v <= _INT32_MAX else None
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return None
        if v != int(v):
            return None
        iv = int(v)
        return iv if _INT32_MIN <= iv <= _INT32_MAX else None
    if isinstance(v, str):
        try:
            iv = int(v.strip())
        except ValueError:
            return None
        return iv if _INT32_MIN <= iv <= _INT32_MAX else None
    return None


async def lock_head(conn) -> None:
    # The advisory lock also serializes bootstrap before the singleton exists.
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('cjena.facts_head'))")
    await conn.execute(
        "SELECT batch_id FROM cjena.facts_head WHERE singleton FOR UPDATE"
    )


async def insert_batch(conn, taxonomy_sha, rules_sha, report) -> int:
    # Legacy refreshes inserted explicit IDs ahead of the identity sequence.
    # Skip those occupied IDs without resetting the sequence on head rollback.
    payload = json.dumps(report)
    while True:
        batch_id = await conn.fetchval(
            "INSERT INTO cjena.facts_batch (taxonomy_sha, rules_sha, report) "
            "VALUES ($1, $2, $3::jsonb) ON CONFLICT (id) DO NOTHING RETURNING id",
            taxonomy_sha,
            rules_sha,
            payload,
        )
        if batch_id is not None:
            return batch_id


async def load_staging(
    dsn: str,
    rows: list[dict],
    taxonomy_sha: str,
    rules_sha: str,
    report: dict | None = None,
    pack_rows: list[dict] | None = None,
    *,
    apply_migration: bool = True,
) -> int:
    """Apply staging DDL if needed, then publish atomically. #622 owns prod DDL."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        if apply_migration:
            await conn.execute(MIGRATION.read_text(encoding="utf-8"))
        await conn.execute("BEGIN")
        await lock_head(conn)
        # #706: carry the prior head's refresh state forward into the new
        # batch report — refresh.py reads the HEAD batch's report, so a
        # manual seed without this is a cold start (every fold reprocessed,
        # seeded qwen/human decisions replaced by the rule classifier).
        carried: dict = {}
        prior = await conn.fetchrow(
            "SELECT b.report FROM cjena.facts_head h "
            "JOIN cjena.facts_batch b ON b.id = h.batch_id WHERE h.singleton"
        )
        if prior is not None and "report" in prior:
            rep = prior["report"]
            if isinstance(rep, str):
                rep = json.loads(rep)
            if isinstance(rep, dict):
                for key in _REFRESH_STATE_KEYS:
                    if key in rep:
                        carried[key] = rep[key]
        report = {**carried, **(report or {})}
        # Luna #640 review round 2 (finding 4): resolve the pack count
        # BEFORE the facts_batch insert so the persisted report reflects
        # what the batch actually carries (an empty pack replacement
        # carries the prior head's active packs, not zero).
        prior_packs = None
        if not pack_rows:
            prior_packs = await conn.fetch(
                "SELECT chain_product_id, family, inner_qty, pack_count, size, "
                "wholesale_case, evidence, price_dependent, price_basis_date, input_hash "
                "FROM cjena.offer_pack_active"
            )
        pack_expected = len(pack_rows) if pack_rows else len(prior_packs or [])
        report["packs"] = pack_expected
        batch_id = await insert_batch(conn, taxonomy_sha, rules_sha, report)
        await conn.executemany(
            "INSERT INTO cjena.product_facts "
            "(batch_id, product_id, leaf_id, commodity, variant, brand, "
            " clean_name, confidence, source, review_status, input_hash) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            [
                (
                    batch_id,
                    r["product_id"],
                    r["leaf_id"],
                    r["commodity"],
                    r["variant"],
                    r["brand"],
                    r["clean_name"],
                    r["confidence"],
                    r["source"],
                    r["review_status"],
                    r["input_hash"],
                )
                for r in rows
            ],
        )
        # #705: an empty pack replacement (--no-pack / header-only pack.tsv)
        # must not hide the active packs — carry the prior head's pack rows
        # into the new batch so offer_pack_active keeps them. (prior_packs
        # was fetched before the batch insert so report["packs"] matches.)
        if pack_rows:
            await conn.executemany(
                "INSERT INTO cjena.offer_pack "
                "(batch_id, chain_product_id, family, inner_qty, pack_count, size, "
                " wholesale_case, evidence, price_dependent, price_basis_date, input_hash) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
                [
                    (
                        batch_id,
                        p["chain_product_id"],
                        p["family"],
                        p["inner_qty"],
                        p["pack_count"],
                        p["size"],
                        p["wholesale_case"],
                        p["evidence"],
                        p["price_dependent"],
                        p["price_basis_date"],
                        p["input_hash"],
                    )
                    for p in pack_rows
                ],
            )
        else:
            if prior_packs:
                await conn.executemany(
                    "INSERT INTO cjena.offer_pack "
                    "(batch_id, chain_product_id, family, inner_qty, pack_count, size, "
                    " wholesale_case, evidence, price_dependent, price_basis_date, input_hash) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
                    [
                        (
                            batch_id,
                            p["chain_product_id"],
                            p["family"],
                            p["inner_qty"],
                            p["pack_count"],
                            p["size"],
                            p["wholesale_case"],
                            p["evidence"],
                            p["price_dependent"],
                            p["price_basis_date"],
                            p["input_hash"],
                        )
                        for p in prior_packs
                    ],
                )
        # #705: verify the batch row counts BEFORE the head switch.
        # A driver that does not answer count(*) (e.g. a simulated
        # connection) returns NULL — skip the check in that case.
        n_facts = await conn.fetchval(
            "SELECT count(*) FROM cjena.product_facts WHERE batch_id = $1 "
            "-- report->>'overlay_sha' guard",
            batch_id,
        )
        if n_facts is not None and n_facts != len(rows):
            raise RuntimeError(
                f"batch {batch_id}: {n_facts} product_facts rows inserted, "
                f"expected {len(rows)}"
            )
        n_packs = await conn.fetchval(
            "SELECT count(*) FROM cjena.offer_pack WHERE batch_id = $1 "
            "-- report->>'overlay_sha' guard",
            batch_id,
        )
        if n_packs is not None and n_packs != pack_expected:
            raise RuntimeError(
                f"batch {batch_id}: {n_packs} offer_pack rows inserted, "
                f"expected {pack_expected}"
            )
        await conn.execute(
            "UPDATE cjena.facts_head SET batch_id = $1 WHERE singleton", batch_id
        )
        await conn.execute("COMMIT")
        return batch_id
    finally:
        await conn.close()


def _read_tsv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh, delimiter="\t"))


def _rejected(row: dict) -> bool:
    # The verifier emits JSON booleans. A TSV export stores them as strings.
    match = str(row.get("match")).strip().lower()
    return row.get("review_status") == "rejected" or match in {"false", "0"}


@dataclass
class Overlays:
    # A model abstention is terminal but cannot necessarily supply a leaf.
    rows: dict[int, dict] = field(default_factory=dict)
    terminal: set[int] = field(default_factory=set)


def _record_rejection(row: dict, rejected: set[int]) -> None:
    # Luna #640 review round: strict integral product IDs — ``true`` must
    # not become 1 and ``1.5`` must not become 1 in the rejection set.
    if _rejected(row):
        pid = _strict_pid(row.get("product_id"))
        if pid is not None:
            rejected.add(pid)


def _read_qwen_overlay(
    path: Path, terminal: set[int] | None = None, *, rejected: set[int] | None = None
) -> dict[int, dict]:
    """Best eligible row per product WITHIN one file, with #584's 0.4 floor.

    Luna #640 review round: explicit status precedence — a published row
    outranks a quarantined one regardless of confidence; within one status
    the higher confidence wins, ties by leaf (deterministic). Malformed rows
    (bad confidence, out-of-range product ID) are skipped, never fatal.
    """
    best: dict[int, dict] = {}
    if not path.exists():
        print(f"Skipping missing Qwen overlay: {path}", file=sys.stderr)
        return best
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            pid = _strict_pid(row.get("product_id"))
            if pid is None:
                continue
            status = row.get("review_status")
            if rejected is not None:
                # A pass-2 no may have neither a leaf nor a confidence.
                _record_rejection(row, rejected)
                if pid in rejected:
                    continue
                if status != "published":
                    continue
            elif status not in ("published", "quarantined"):
                # #583 rejected means transport/response failure, never an answer.
                continue
            try:
                conf = float(row["confidence"])
            except (KeyError, TypeError, ValueError):
                continue
            if terminal is not None:
                terminal.add(pid)
            # Keep #584's 0.4 floor, including for the verifier's original score.
            if not 0.4 <= conf <= 1:
                continue
            leaf = (row.get("leaf") or "").strip()
            if not leaf:
                continue
            cur = best.get(pid)
            # Luna #640 review round: explicit status precedence — a published
            # row outranks a quarantined one regardless of leaf order; within
            # one status the higher confidence wins, ties by leaf
            # (deterministic).
            if cur is None or (
                status == "published",
                conf,
                leaf,
            ) > (
                cur["review_status"] == "published",
                float(cur["confidence"]),
                cur["leaf"],
            ):
                best[pid] = dict(row, leaf=leaf, confidence=conf, source="qwen")
    return best


def overlay_paths(
    directory: Path, base: Path | None = None, retry: Path | None = None
) -> list[Path]:
    paths = [
        base or directory / "kind_qwen.tsv",
        retry or directory / "kind_qwen_v3.tsv",
    ]
    for path in sorted(directory.glob("kind_qwen_????????.tsv"), reverse=True):
        try:
            datetime.strptime(path.stem, "kind_qwen_%Y%m%d")
        except ValueError:
            continue
        paths.append(path)
    return paths


def read_overlays(
    directory: Path,
    base: Path | None = None,
    retry: Path | None = None,
    verified: Path | None = None,
) -> Overlays:
    """Merge v2/v3, then dated answers, then pass-2 decisions by product.

    Luna #626: dated overlays are applied NEWEST FIRST and the newest dated
    answer per product is authoritative — an older dated file carrying higher
    confidence must not overwrite a newer answer.
    """
    state = Overlays()
    dated_answered: set[int] = set()
    for i, path in enumerate(overlay_paths(directory, base, retry)):
        answered: set[int] = set()
        rows = _read_qwen_overlay(path, answered)
        state.terminal.update(answered)
        if i < 2:
            for pid, row in rows.items():
                prior = state.rows.get(pid)
                # Luna #640 review round: published outranks quarantined;
                # within one status the higher confidence wins and ties
                # resolve in favour of the LATER file.
                if prior is None or (
                    row["review_status"] == "published",
                    float(row["confidence"]),
                ) >= (
                    prior["review_status"] == "published",
                    float(prior["confidence"]),
                ):
                    state.rows[pid] = row
        else:
            # Newest-first: a product a NEWER dated file already answered
            # (even an answer filtered out below the 0.4 floor) keeps that
            # newer state; otherwise this file's answer is authoritative.
            for pid in answered:
                if pid in dated_answered:
                    continue
                state.rows.pop(pid, None)
                if pid in rows:
                    state.rows[pid] = rows[pid]
            dated_answered.update(answered)

    verified = verified or directory / "kind_qwen_verified.tsv"
    rejected: set[int] = set()
    state.rows.update(_read_qwen_overlay(verified, state.terminal, rejected=rejected))
    pass2 = verified.with_name("verify-pass2.jsonl")
    if pass2.exists():
        with pass2.open(encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                # Luna #640 review round 2 (finding 2): one malformed row
                # must not crash the merge — skip (and report) bad JSON and
                # non-object rows.
                try:
                    decision = json.loads(line)
                except json.JSONDecodeError:
                    print(
                        f"Skipping malformed Qwen decision row: {line!r}",
                        file=sys.stderr,
                    )
                    continue
                if not isinstance(decision, dict):
                    print(
                        f"Skipping non-object Qwen decision row: {line!r}",
                        file=sys.stderr,
                    )
                    continue
                _record_rejection(decision, rejected)
    # An explicit no wins even if a published TSV row is still present.
    state.terminal.update(rejected)
    for pid in rejected:
        state.rows.pop(pid, None)
    return state


def _read_qwen_union(
    base: Path, retry: Path, v4: Path, verified: Path, pass2: Path
) -> dict[int, dict]:
    """Union retries by confidence, then apply verification by product."""
    overlay = _read_qwen_overlay(base)
    for path in (retry, v4):
        for pid, row in _read_qwen_overlay(path).items():
            prior = overlay.get(pid)
            # Luna #640 review round: explicit status precedence — published
            # outranks quarantined regardless of file order; within one status
            # the higher confidence wins and ties resolve in favour of the
            # LATER file (base -> retry -> v4), so an equal-confidence retry
            # confirmation replaces a quarantined base row and a quarantined
            # retry never displaces a published base row.
            if prior is None or (
                row["review_status"] == "published",
                float(row["confidence"]),
            ) >= (
                prior["review_status"] == "published",
                float(prior["confidence"]),
            ):
                overlay[pid] = row

    rejected: set[int] = set()
    overlay.update(_read_qwen_overlay(verified, rejected=rejected))
    # kind_qwen_verified.tsv normally contains only confirmations. Explicit
    # negatives in the verifier log also veto stale confirmations and retries.
    try:
        with pass2.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    # Luna #640 r2: one malformed row must not crash the merge
                    # before facts load — skip (and report) bad JSON and bad
                    # product IDs instead.
                    try:
                        decision = json.loads(line)
                    except json.JSONDecodeError:
                        print(
                            f"Skipping malformed Qwen decision row: {line!r}",
                            file=sys.stderr,
                        )
                        continue
                    # Luna #640 review round 2 (finding 2): valid JSON that
                    # is not an object (``[]`` / ``null``) has no ``.get``.
                    if not isinstance(decision, dict):
                        print(
                            f"Skipping non-object Qwen decision row: {line!r}",
                            file=sys.stderr,
                        )
                        continue
                    pid = _strict_pid(decision.get("product_id"))
                    if pid is None:
                        print(
                            f"Skipping Qwen decision with invalid product_id: {decision!r}",
                            file=sys.stderr,
                        )
                        continue
                    if _rejected(decision):
                        rejected.add(pid)
    except FileNotFoundError:
        print(f"Skipping missing Qwen decisions: {pass2}", file=sys.stderr)
    for pid in rejected:
        overlay.pop(pid, None)
    return overlay


def _apply_qwen_overlay(
    classified: list[dict], overlay: dict[int, dict]
) -> tuple[list[dict], int, int]:
    """Overlay the Qwen residue onto the rule classification, per PRODUCT.

    Luna PR #605 (BLOCK): the overlay replaces a product's rule rows ONLY
    when the ENTIRE group is leaf-silent. A single silent row swapping in the
    Qwen fact while a sibling row still carries a leaf would conflict the
    group to unknown (or lose the published Qwen fact behind a leaf-bearing
    sibling). Returns ``(rebuilt_rows, qwen_applied, silent_total)``:
    ``qwen_applied`` counts products whose silent group the overlay replaced,
    ``silent_total`` counts every fully-silent product (overlay or not), so
    the CLI report can state the overlay's real coverage instead of merely
    claiming it was loaded. Rows are regrouped deterministically by
    product_id; the merge stays a pure function of the multiset.
    """
    groups: dict[int, list[dict]] = {}
    for r in classified:
        groups.setdefault(int(r["product_id"]), []).append(r)
    rebuilt: list[dict] = []
    applied = 0
    silent_total = 0
    for pid in sorted(groups):
        rows = groups[pid]
        # A leafless rule veto, conflict or OFF decision is still evidence.
        silent = all(
            not (r.get("leaf") or "").strip()
            and not (r.get("source") or "").strip()
            and r.get("review_status") in (None, "", "unknown")
            # Luna #640 review round 2 (finding 1): OFF tags and any
            # classifier reason other than ``no_match`` are evidence — the
            # Qwen residue only covers true ``no_match`` rows (the real
            # PID 4944 ``off_rule_conflict`` case). The coverage counts
            # (qwen_applied / silent_total) are recomputed over this set.
            and not (r.get("off_tags") or "").strip()
            and (r.get("classifier_reason") or "").strip() in ("", "no_match")
            for r in rows
        )
        if silent:
            silent_total += 1
        if silent and pid in overlay:
            rebuilt.append(overlay[pid])
            applied += 1
        else:
            rebuilt.extend(rows)
    return rebuilt, applied, silent_total


def _read_overrides(path: Path) -> dict[int, str]:
    """product_id -> leaf from data/facts_overrides.tsv (cr#588).

    Human overrides replace word-list patches (owner ruling: the defect loop
    fixes a product row, not a query rule). Columns: product_id, leaf, source
    (literal ``human``), note. A malformed row is skipped, never fatal.
    """
    if not path.exists():
        return {}
    valid = set(_leaf_by_id())
    out: dict[int, str] = {}
    for row in _read_tsv(path):
        if (row.get("source") or "").strip().lower() != "human":
            continue
        leaf = (row.get("leaf") or "").strip()
        if not leaf:
            continue
        # Luna PR #617: a typo or invalid category must not publish a product
        # under a nonexistent leaf — invalid rows are skipped.
        if leaf not in valid:
            continue
        try:
            out[int(row["product_id"])] = leaf
        except (KeyError, ValueError):
            continue
    return out


def _apply_overrides(
    classified: list[dict], overrides: dict[int, str]
) -> tuple[list[dict], int]:
    """Human overrides win over rule/OFF/Qwen (scope-review fable52 ruling).

    An overridden product's rows are REPLACED by a single published fact with
    the override leaf — the owner case turns green with no classifier change.
    Returns ``(rebuilt_rows, overrides_applied)``.
    """
    groups: dict[int, list[dict]] = {}
    for r in classified:
        groups.setdefault(int(r["product_id"]), []).append(r)
    rebuilt: list[dict] = []
    applied = 0
    for pid in sorted(groups):
        if pid in overrides:
            rebuilt.append(
                {
                    "product_id": pid,
                    "leaf": overrides[pid],
                    "review_status": "published",
                    "source": "review",
                    "confidence": 1.0,
                }
            )
            applied += 1
        else:
            rebuilt.extend(groups[pid])
    return rebuilt, applied


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], allow_abbrev=False
    )
    parser.add_argument("--dsn", help="PostgreSQL URI (default staging)")
    parser.add_argument("--prod", action="store_true")
    parser.add_argument(
        "--qwen-dir", type=Path, help="directory with kind_qwen_YYYYMMDD.tsv files"
    )
    parser.add_argument("--leaf", type=Path)
    parser.add_argument("--pack", type=Path)
    parser.add_argument(
        "--qwen", type=Path, help="pass 1 (default: kind_qwen.tsv next to leaf.tsv)"
    )
    parser.add_argument(
        "--qwen-retry", type=Path, help="legacy retry (default: kind_qwen_v3.tsv)"
    )
    parser.add_argument(
        "--qwen-v4", type=Path, help="retry (default: kind_qwen_v4.tsv)"
    )
    parser.add_argument(
        "--qwen-verified",
        type=Path,
        help="confirmations (default: kind_qwen_verified.tsv)",
    )
    parser.add_argument(
        "--qwen-pass2",
        type=Path,
        help="decisions (default: verify-pass2.jsonl next to confirmations)",
    )
    parser.add_argument("--overrides", type=Path, help="human product overrides (#588)")
    parser.add_argument("--no-pack", action="store_true")
    args = parser.parse_args(argv)
    if args.prod:
        args.dsn = production_dsn(parser, args.dsn)
    elif args.dsn is None:
        args.dsn = STAGING_DSN
    database = check_target(parser, args.dsn, args.prod)
    if args.qwen_dir is not None or database == STAGING_DB:
        directory, overrides_path = artifact_paths(parser, database, args.qwen_dir)
        if directory is None:
            parser.error("this database requires a database-bound --qwen-dir")
        inputs = directory
    else:
        overrides_path = None
        inputs = (
            args.qwen.parent
            if args.qwen
            else (args.leaf.parent if args.leaf else DEFAULT_QWEN_DIR)
        )
    if database != STAGING_DB:
        for path in (
            args.leaf,
            args.pack,
            args.overrides,
            args.qwen,
            args.qwen_retry,
            args.qwen_v4,
            args.qwen_verified,
        ):
            if path and path.parent.resolve() != inputs.resolve():
                parser.error("all inputs must belong to the database-bound directory")
    # #704 (unconditional): fail closed BEFORE connecting —
    # the leaf classification must exist; the Qwen overlay files keep the
    # #639 acceptance behaviour (missing file = skip + log).
    leaf = args.leaf or inputs / "leaf.tsv"
    if not leaf.is_file():
        parser.error(f"--leaf input does not exist: {leaf}")
    base = args.qwen or leaf.with_name("kind_qwen.tsv")
    verified = args.qwen_verified or base.with_name("kind_qwen_verified.tsv")
    if not args.qwen and any(inputs.glob("kind_qwen_????????.tsv")):
        # #626: dated overlays, newest first, are authoritative.
        overlay = read_overlays(inputs, args.qwen, args.qwen_retry, verified).rows
    else:
        overlay = _read_qwen_union(
            base,
            args.qwen_retry or leaf.with_name("kind_qwen_v3.tsv"),
            args.qwen_v4 or leaf.with_name("kind_qwen_v4.tsv"),
            verified,
            args.qwen_pass2 or verified.with_name("verify-pass2.jsonl"),
        )
    overrides_map = _read_overrides(
        args.overrides or overrides_path or REPO / "data" / "facts_overrides.tsv"
    )
    classified, overrides_applied = _apply_overrides(_read_tsv(leaf), overrides_map)
    classified, qwen_applied, silent_total = _apply_qwen_overlay(classified, overlay)
    rows = merge_facts(classified)
    if not rows and not args.prod:
        # #704 (staging-only): a batch with zero rows would publish an
        # empty active set.
        parser.error("merge produced zero product_facts rows from the inputs")
    pack_rows = (
        []
        if args.no_pack
        else merge_packs(_read_tsv(args.pack or leaf.with_name("pack.tsv")))
    )

    taxonomy_sha = hashlib.sha256(TAXONOMY.read_bytes()).hexdigest()
    rules_sha = hashlib.sha256(OFF_MAP.read_bytes()).hexdigest()
    report = {
        "products": len(rows),
        "published": sum(1 for r in rows if r["review_status"] == "published"),
        "unknown": sum(1 for r in rows if r["review_status"] == "unknown"),
        "packs": len(pack_rows),
        "qwen_overlay": len(overlay),
        "overrides_applied": overrides_applied,
        # #706: preserve the overlay/precedence state (which products carry
        # a qwen overlay / human override decision) in the batch report —
        # the deferred #625(b) refresh integration consumes it.
        "overlay_products": sorted(overlay),
        "override_products": sorted(overrides_map),
        "qwen_applied": qwen_applied,
        "qwen_coverage": (qwen_applied / silent_total) if silent_total else None,
        "conflicts": _conflict_products(classified),
    }
    # #622: staging applies the product_facts DDL itself; prod DDL stays
    # owned by the migration runner, so prod passes apply_migration=False.
    extra = {} if not args.prod else {"apply_migration": False}
    batch_id = asyncio.run(
        load_staging(
            args.dsn, rows, taxonomy_sha, rules_sha, report, pack_rows, **extra
        )
    )
    qwen_coverage = report["qwen_coverage"]
    cov = f"{qwen_coverage:.2%}" if qwen_coverage is not None else "n/a"
    print(
        f"loaded batch {batch_id}: {report['products']} product_facts "
        f"({report['published']} published), {report['packs']} offer_pack, "
        f"qwen overlay applied to {qwen_applied}/{silent_total} silent products "
        f"({cov}) -> {database}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
