"""Facts refresh unit after the crawl (crawler#591, GROCERY F7·D).

Runs as an independent systemd oneshot AFTER cjena-crawl.service: reads
newly folded publications from ``cjena.fold_runs`` (``verdict='folded'``)
since the last checkpoint, recomputes the affected product_facts rows via
``classify_offer`` + ``merge_facts`` and the affected offer_pack rows via
``compute_offer_pack``, builds the COMPLETE candidate batch and switches
``cjena.facts_head`` LAST within one transaction.

Failure isolation (guide acceptance 2): a refresh failure rolls the whole
transaction back, leaves the previous batch active and exits 1 — the crawl
unit is a separate process and keeps its own exit code.

Checkpoint + fold keys persist in ``cjena.facts_batch.report`` (guide
IMPLEMENTATION ruling: existing hashes cover derived outputs only). The
head is locked for the duration; overlapping invocations see the moved
checkpoint and produce no second batch. Bootstrap without a checkpoint is
conservative: every folded publication is recomputed.

Do NOT call ``load_staging()`` (scripts/facts/merge.py) — it applies DDL
and publishes independently.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import sys
from datetime import date, datetime, timezone
from typing import Any

from scripts.ai0.kind_rules import classify_offer
from scripts.facts.merge import merge_facts
from service.grocery_scope import load_grocery_scope
from service.pack_facts import compute_offer_pack


def _fold_key(fold: dict) -> str:
    """Canonical identity of one publication (chain + price date + fold ts)."""
    return "|".join(
        [
            str(fold.get("chain")),
            str(fold.get("price_date")),
            str(fold.get("folded_at")),
        ]
    )


def listing_fingerprint(row: dict) -> str:
    """Canonical hash of the RAW listing (guide: persisted in
    facts_batch.report; the derived-output hashes in merge.py do not cover
    the raw input)."""
    parts = [
        str(row.get("chain")),
        str(row.get("chain_product_id")),
        # Luna #619 round 15 finding 2: product_id + the price-dependence
        # fields belong in the raw fingerprint — a price-only change (a new
        # price_basis_date) must flip the fingerprint so the batch refreshes
        # and offer_pack is not left stale.
        str(row.get("product_id") or ""),
        str(row.get("name") or ""),
        str(row.get("category") or ""),
        str(row.get("off_tags") or ""),
        str(row.get("ean") or ""),
        str(row.get("quantity") or ""),
        str(row.get("unit") or ""),
        str(row.get("price_dependent") or ""),
        str(row.get("price_basis_date") or ""),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _parse_checkpoint(report: dict) -> datetime | None:
    raw = report.get("refresh_checkpoint")
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _classify(row: dict) -> dict:
    """One listing row -> a merge_facts classified row."""
    cls = classify_offer(
        str(row.get("name") or ""),
        category=str(row.get("category") or ""),
        off_tags=str(row.get("off_tags") or ""),
        ean=row.get("ean"),
    )
    out = {"product_id": int(row["product_id"]), **cls}
    return out


def _pack_rows(listings: list[dict]) -> list[dict]:
    """offer_pack rows for the price-dependent listings (compute_offer_pack
    is the canonical projection — the same one /v2/search publishes)."""
    out: list[dict] = []
    seen: set[int] = set()
    for row in listings:
        cp = row.get("chain_product_id")
        if cp is None or int(cp) in seen:
            continue
        if not row.get("price_dependent"):
            continue
        seen.add(int(cp))
        pack = compute_offer_pack(
            row,
            None,
            row.get("chain"),
            row.get("name"),
        )
        rec = {
            "chain_product_id": int(cp),
            "family": None,
            "inner_qty": pack.pack_qty,
            "pack_count": pack.pack_count,
            "size": pack.base_quantity,
            "wholesale_case": False,
            "evidence": pack.rule or None,
            "price_dependent": True,
            "price_basis_date": row.get("price_basis_date"),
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
                    str(rec["price_basis_date"]),
                ]
            ).encode("utf-8")
        ).hexdigest()
        out.append(rec)
    return out


async def _m(db: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    """Call a db-surface method; await it when it is a coroutine (the async
    PgDB) and pass the value through when it is sync (the test double)."""
    result = getattr(db, name)(*args, **kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


async def _arefresh(db: Any, *, now: datetime | None = None) -> int:
    """One refresh pass; returns the process exit code (0 ok, 1 failure)."""
    now = now or datetime.now(timezone.utc)
    try:
        await _m(db, "lock_head")
        head = await _m(db, "head_batch")
        report = await _m(db, "batch_report", head)
        known = set(report.get("fold_keys") or [])
        scope0 = set(load_grocery_scope())
        # Excluded keys whose chain has since entered scope become new again
        # (the fold is revisited); keys of still-out-of-scope chains stay put.
        excluded_known = {
            k
            for k in (report.get("excluded_fold_keys") or [])
            if k.split("|", 1)[0] not in scope0
        }
        # Luna #619 round 14 finding 2: a fold committed AFTER a timestamp
        # query ran but whose folded_at is older than the saved checkpoint
        # would be missed forever by a >= checkpoint filter. The commit-safe
        # cursor is the fold KEY set, not the timestamp: fetch every folded
        # run and let the key-set dedupe (known/excluded_known) decide what
        # is new. No chain bound — out-of-scope chains must still be seen so
        # they can be tracked as excluded and revisited when they enter scope.
        folds = [
            f for f in await _m(db, "folded_keys", None) if f.get("verdict") == "folded"
        ]
        new_folds = [
            f
            for f in folds
            if _fold_key(f) not in known and _fold_key(f) not in excluded_known
        ]
        scope = scope0
        # Luna #619 round 5 finding 1: folds for chains outside the grocery
        # scope are tracked separately (excluded_fold_keys) so they are
        # revisited when the chain enters scope; only in-scope folds are
        # checkpointed.
        in_scope = [f for f in new_folds if f.get("chain") in scope]
        excluded = [f for f in new_folds if f.get("chain") not in scope]
        # Luna #619 round 9: even WITHOUT a new fold, a listing whose
        # fingerprint changed (a same-publication correction) must be
        # recomputed — compare the current fingerprints with the stored set;
        # only a real change earns a new batch. With no new fold the affected
        # chains are the ones in scope whose listings we can cheaply diff.
        if not in_scope:
            # Luna #619 round 9/10: a same-publication correction (fingerprint
            # changed) with no new fold recomputes the affected products over
            # the tracked chains and stores the new fingerprints; the fold
            # checkpoint is kept (no fold changed). A carry-only batch (no
            # fingerprint change) preserves the prior report state.
            nb = (head or 0) + 1
            # Luna #619 round 13 finding 3: track ALL processed chains (the
            # excluded ones plus the prior scope), so later correction checks
            # never miss a listing change on an in-scope chain.
            # Luna #619 round 15 finding 1: on the FIRST run the excluded set
            # and prior scope_chains are both empty, so the scan must also
            # cover the current grocery scope — otherwise an already-active
            # in-scope listing correction with no new fold is never seen.
            # Luna #619 round 22: the correction scan must stay inside the
            # grocery scope — excluded (out-of-scope) chains' listings are
            # never classified/published here; they stay tracked in
            # excluded_fold_keys for when the chain enters scope.
            chain_ids_fp = scope0
            # Luna #619 round 11: the correction scan is bounded by the last
            # processed publication's price date — listings whose latest
            # price is newer belong to a later fold, not this correction.
            last_pd = report.get("last_price_date")
            corr_dates = {c: (last_pd or date.max) for c in chain_ids_fp}
            listings_fp = [
                r
                for r in (
                    await _m(db, "listings", chain_ids_fp, corr_dates)
                    if chain_ids_fp
                    else []
                )
                if not r.get("price_dependent")
                or r.get("price_basis_date") is None
                or last_pd is None
                or str(r.get("price_basis_date")) <= str(last_pd)
            ]
            fp_now = {listing_fingerprint(r) for r in listings_fp}
            fp_prev = set(report.get("listing_fingerprints") or [])
            current_pids0 = {int(r["product_id"]) for r in listings_fp}
            prior_pids0 = {int(p) for p in (report.get("scope_product_ids") or [])}
            removed_pids = prior_pids0 - current_pids0
            if not fp_now and not removed_pids:
                # Nothing scanned and nothing removed: zero recomputations,
                # no new batch.
                return 0
            if fp_now == fp_prev and not removed_pids:
                # Identical eligible publications AND fingerprints: zero
                # recomputations, no new batch (a listing newer than the
                # checkpoint belongs to a later fold, not this scan).
                return 0
            classified_fp = [_classify(r) for r in listings_fp]
            fresh_fp = merge_facts(classified_fp)
            # Luna #619 round 15 finding 3: a listing that left the current
            # scan would otherwise keep its old fact carried forward. Track
            # the prior scan's product IDs and treat the ones no longer
            # present as affected too — they are recomputed if still listed,
            # otherwise dropped from the new batch.
            affected_fp = {r["product_id"] for r in fresh_fp} | removed_pids
            carried_fp = [
                r
                for r in await _m(db, "active_facts")
                if r["product_id"] not in affected_fp
            ]
            facts_rows_fp = sorted(
                fresh_fp + carried_fp, key=lambda r: int(r["product_id"])
            )
            fresh_packs_fp = _pack_rows(listings_fp)
            fresh_cps_fp = {int(r["chain_product_id"]) for r in fresh_packs_fp}
            # Luna #619 round 17: a scanned listing that no longer produces a
            # pack (e.g. it stopped being price dependent) must drop its old
            # pack, not carry it forward. Track the scanned chain product IDs
            # and drop old packs for scanned listings with no fresh pack.
            scanned_cps_fp = {int(r["chain_product_id"]) for r in listings_fp}
            carried_packs_fp = [
                r
                for r in await _m(db, "active_packs")
                if int(r["chain_product_id"]) not in fresh_cps_fp
                and int(r["chain_product_id"]) not in scanned_cps_fp
            ]
            pack_rows_fp = sorted(
                fresh_packs_fp + carried_packs_fp,
                key=lambda r: int(r["chain_product_id"]),
            )
            fp_report = dict(report)
            fp_report["listing_fingerprints"] = sorted(fp_now)
            fp_report["excluded_fold_keys"] = sorted(
                excluded_known | {_fold_key(f) for f in excluded}
            )
            fp_report["fold_keys"] = sorted(known)
            fp_report["scope_chains"] = sorted(chain_ids_fp)
            # Luna #619 round 20 finding 2: preserve the prior product->chain
            # membership for chains NOT scanned in this batch; replace only
            # the mappings for the scanned chains. Aligned (pid, chain) pairs
            # (finding 1) keep a product in multiple chains.
            prior_pairs = {
                (int(p), str(c))
                for p, c in zip(
                    report.get("scope_product_ids") or [],
                    report.get("scope_product_chains") or [],
                )
            } | {(int(p), str(c)) for p, c in (report.get("scope_pairs") or [])}
            scanned_pairs = {
                (int(r["product_id"]), str(r.get("chain"))) for r in listings_fp
            }
            unscanned_chains = set(report.get("scope_chains") or []) - chain_ids_fp
            kept_pairs = {pair for pair in prior_pairs if pair[1] in unscanned_chains}
            # Luna #619 round 21: both arrays from the same sorted unique
            # pairs — zip() reconstructs the membership exactly.
            _pairs_fp = sorted(kept_pairs | scanned_pairs)
            fp_report["scope_pairs"] = _pairs_fp
            fp_report["scope_product_ids"] = [p for p, _ in _pairs_fp]
            fp_report["scope_product_chains"] = [c for _, c in _pairs_fp]
            # Luna #619 round 23: retain per-chain scope for revisits.
            _cbc: dict[str, set] = {}
            for _p, _c in _pairs_fp:
                _cbc.setdefault(_c, set()).add(_p)
            fp_report["scope_by_chain"] = {c: sorted(v) for c, v in _cbc.items()}
            await _m(db, "insert_batch", nb, fp_report)
            await _m(db, "insert_facts", facts_rows_fp)
            await _m(db, "insert_packs", pack_rows_fp)
            await _m(db, "switch_head", nb)
            await _m(db, "commit")
            return 0
        # Luna #619 round 20 finding 2: track the chains from the PRIOR scope
        # too, so a product carried from an earlier chain stays in the scan
        # (and its membership is preserved) instead of being dropped when a
        # later fold processes a different chain.
        chain_ids = {f["chain"] for f in in_scope} | set(
            report.get("scope_chains") or []
        )
        # Luna #619 round 1 finding 3: recompute ONLY the products and offers
        # represented by the processed folds — a price-dependent listing joins
        # the batch when its price_basis_date is one of the folds' price dates
        # for its chain; stale listings from other publications stay carried.
        # Luna #619 round 6 finding 1: a pending older fold must not be
        # starved by a newer publication — a price-dependent listing joins
        # the batch when its latest price date is <= the fold's publication
        # date (the fold's price basis), not only on exact equality.
        # Luna #619 round 7: ALL processed publications per chain — the
        # dict must keep the LATEST price_date per chain (an unordered fold
        # result must not drop an earlier processed date).
        fold_dates: dict[str, Any] = {}
        for f in in_scope:
            cur = fold_dates.get(f["chain"])
            pd = f.get("price_date")
            if cur is None or (pd is not None and pd > cur):
                fold_dates[f["chain"]] = pd
        # Luna #619 round 20 finding 2: chains carried from the prior scope
        # have no fold in this batch; bound them by the last processed price
        # date so their listings are still scanned (and their facts carried).
        last_pd_bound = report.get("last_price_date")
        for c in chain_ids:
            if c not in fold_dates:
                fold_dates[c] = (
                    date.fromisoformat(str(last_pd_bound))
                    if last_pd_bound
                    else date.max
                )
        listings = []
        for r in await _m(db, "listings", chain_ids, fold_dates) if chain_ids else []:
            if not r.get("price_dependent"):
                listings.append(r)
                continue
            fd = fold_dates.get(r.get("chain"))
            if fd is None:
                continue
            pbd = r.get("price_basis_date")
            if pbd is None or pbd <= fd:
                listings.append(r)
        classified = [_classify(r) for r in listings]
        fresh = merge_facts(classified)
        # Complete replacement batch: recomputed rows for the affected
        # products, unchanged active rows carried over for the rest.
        # Luna #619 round 18 finding 2: products removed from the scanned
        # chains must not remain active — track the prior product IDs and
        # exclude the removed ones from the carry set (as the correction
        # path does).
        # Luna #619 round 19 finding 1: track the FULL prior scope, not just
        # the chains processed in this batch — a later fold for another chain
        # must not drop still-active facts from the earlier chain. Only the
        # IDs belonging to the chains scanned in THIS batch are replaced.
        # Luna #619 round 20 finding 1: product->chain membership from the
        # aligned pairs; a product in multiple chains is only removed when it
        # left ALL scanned chains.
        prior_pairs = {
            (int(p), str(c))
            for p, c in zip(
                report.get("scope_product_ids") or [],
                report.get("scope_product_chains") or [],
            )
        } | {(int(p), str(c)) for p, c in (report.get("scope_pairs") or [])}
        # Luna #619 round 23: a chain that left grocery scope and re-enters
        # must have its PRIOR product/pack scope replaced — the prior report
        # only stores the CURRENT scope, so keep a per-chain map of the last
        # known scope of every chain (including ones now out of scope) and
        # drop a revisited chain's stale facts/packs on re-entry.
        prior_scope_by_chain = {
            str(c): v for c, v in (report.get("scope_by_chain") or {}).items()
        }
        # Luna #619 round 25: build the map from prior AND current pairs so a
        # newly discovered product is remembered when its chain leaves scope.
        _cur_pairs_fold = {
            (int(r["product_id"]), str(r.get("chain"))) for r in listings
        }
        _by_chain: dict[str, set] = {}
        for _p, _c in prior_pairs | _cur_pairs_fold:
            _by_chain.setdefault(_c, set()).add(_p)
        prior_scope_by_chain.update({c: sorted(v) for c, v in _by_chain.items()})
        scanned_chains = {str(c) for c in chain_ids}
        current_pids_for_chains = {
            int(r["product_id"])
            for r in listings
            if str(r.get("chain")) in scanned_chains
        }
        removed_pids_fold = {
            p
            for p, c in prior_pairs
            if c in scanned_chains and p not in current_pids_for_chains
        }
        # Luna #619 round 23: chains with a new fold this batch are revisited
        # (or newly scanned); their PRIOR scope (even if the current report
        # dropped it when the chain went out of scope) is replaced.
        revisited_chains = {str(f["chain"]) for f in in_scope}
        for _c in revisited_chains:
            for _p in prior_scope_by_chain.get(_c, []):
                if _p not in current_pids_for_chains:
                    removed_pids_fold.add(_p)
        affected = {r["product_id"] for r in fresh} | removed_pids_fold
        carried = [
            r
            for r in await _m(
                db,
                "active_facts",
            )
            if r["product_id"] not in affected
        ]
        facts_rows = sorted(fresh + carried, key=lambda r: int(r["product_id"]))
        fresh_packs = _pack_rows(listings)
        # Luna #619 round 2: the complete replacement batch replaces ONLY
        # the pack rows represented by the processed folds; unchanged active
        # pack rows are carried forward so a chain that did not fold keeps
        # its pack/unit information.
        fresh_cps = {int(r["chain_product_id"]) for r in fresh_packs}
        # Luna #619 round 18 finding 1: a scanned listing that no longer
        # produces a pack drops its old pack (as the correction path does).
        scanned_cps_fold = {int(r["chain_product_id"]) for r in listings}
        # Luna #619 round 23: drop stale packs of revisited chains. A pack row
        # is stale for a revisited chain when its chain_product belongs to that
        # chain (public.chain_products) and it is not in the fresh scan.
        revisited_cps = set()
        if revisited_chains:
            for r in await _m(db, "chain_products_of", sorted(revisited_chains)):
                revisited_cps.add(int(r["chain_product_id"]))
        carried_packs = [
            r
            for r in await _m(
                db,
                "active_packs",
            )
            if int(r["chain_product_id"]) not in fresh_cps
            and int(r["chain_product_id"]) not in scanned_cps_fold
            and int(r["chain_product_id"]) not in revisited_cps
        ]
        pack_rows = sorted(
            fresh_packs + carried_packs, key=lambda r: int(r["chain_product_id"])
        )
        batch_id = (head or 0) + 1
        # Luna #619 round 1 finding 1: the checkpoint is tied to the folds
        # ACTUALLY processed (max folded_at), not wall-clock now — a fold
        # committed after the query but before commit would otherwise be
        # stranded between the query boundary and the checkpoint. The >=
        # overlap on the next pass is deduped by fold_keys.
        checkpoint_next = max((f["folded_at"] for f in in_scope), default=now)
        # Luna #619 round 11: store the last processed publication's price
        # date so a later correction scan can bound its listings.
        # Luna #619 round 13 finding 2: ignore null dates when computing the
        # max — a mix of None and dates would raise TypeError.
        _pd_values = [f.get("price_date") for f in in_scope]
        _pd_values = [d for d in _pd_values if d is not None]
        last_price_date = max(_pd_values, default=None)
        _scope_pairs_fold = sorted(
            {(int(r["product_id"]), str(r.get("chain"))) for r in listings}
        )
        await _m(
            db,
            "insert_batch",
            batch_id,
            {
                "refresh_checkpoint": checkpoint_next.isoformat(),
                "last_price_date": (
                    last_price_date.isoformat() if last_price_date else None
                ),
                "fold_keys": sorted(known | {_fold_key(f) for f in in_scope}),
                "excluded_fold_keys": sorted(
                    excluded_known | {_fold_key(f) for f in excluded}
                ),
                "scope_chains": sorted(chain_ids),
                # Luna #619 round 15 finding 3: store the tracked product IDs
                # so a later correction scan can drop products that left the
                # scan instead of carrying their old facts forward.
                # Luna #619 round 21: both arrays come from the SAME sorted
                # unique (pid, chain) pairs — one entry per membership, so
                # zip() reconstructs the membership exactly (a product in two
                # chains appears twice in each array).
                "scope_pairs": _scope_pairs_fold,
                "scope_product_ids": [p for p, _ in _scope_pairs_fold],
                "scope_product_chains": [c for _, c in _scope_pairs_fold],
                # Luna #619 round 23: retain the per-chain product scope (even
                # for chains that leave grocery scope) so a revisited chain's
                # prior scope is replaced, not carried.
                "scope_by_chain": {
                    **prior_scope_by_chain,
                    **{c: sorted(p) for c, p in _by_chain.items()},
                },
                "listing_fingerprints": sorted(
                    {listing_fingerprint(r) for r in listings}
                ),
                "products": len(facts_rows),
                "published": sum(
                    1 for r in facts_rows if r.get("review_status") == "published"
                ),
                "recomputed": len(fresh),
            },
        )
        await _m(db, "insert_facts", facts_rows)
        await _m(db, "insert_packs", pack_rows)
        # The pointer switch is the LAST statement of the transaction.
        await _m(db, "switch_head", batch_id)
        await _m(db, "commit")
        return 0
    except Exception:
        await _m(db, "rollback")
        return 1


def refresh(db: Any, *, now: datetime | None = None) -> int:
    """Synchronous entry point (the tests' surface). Runs ``_arefresh`` on a
    fresh event loop; works with the sync test double and, from ``main()``
    inside a running loop, callers await ``_arefresh`` directly."""
    return __import__("asyncio").run(_arefresh(db, now=now))


def _resolve_dsn() -> str | None:
    """Luna #619 round 14 finding 1: the oneshot unit gets no CJENA_DSN of its
    own, so resolve the DSN the same way ops/run-crawl.sh does — explicit
    --dsn, else $CJENA_DSN, else $DB_DSN, else the writer credential from the
    systemd credential store. Returns None when no DSN can be resolved."""
    dsn = os.environ.get("CJENA_DSN") or os.environ.get("DB_DSN")
    if dsn:
        return dsn
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    pw = None
    if cred_dir:
        for name in ("importer-db-password.cred", "cjena-rw-password"):
            path = os.path.join(cred_dir, name)
            if os.access(path, os.R_OK):
                try:
                    pw = open(path, encoding="utf-8").read().strip()
                    if pw:
                        break
                except OSError:
                    pw = None
    if not pw:
        try:
            import subprocess

            pw = subprocess.run(
                [
                    "systemd-creds",
                    "decrypt",
                    "/etc/cjena/importer-db-password.cred",
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            pw = None
    if not pw:
        return None
    return f"postgresql://cjena_rw:{pw}@127.0.0.1:5432/cjena"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="scripts.facts.refresh")
    ap.add_argument(
        "--dsn",
        default=_resolve_dsn(),
        help="PostgreSQL DSN (default $CJENA_DSN / $DB_DSN / systemd cred)",
    )
    args = ap.parse_args(argv)
    if not args.dsn:
        print("no DSN: pass --dsn or set CJENA_DSN", file=sys.stderr)
        return 2

    import asyncpg

    class PgDB:
        def __init__(self, conn):
            self.conn = conn
            self._batch: int | None = None

        async def lock_head(self):
            # Luna #619 round 12 finding 1: a transaction-scoped advisory lock
            # is guaranteed even when the facts_head singleton row is absent,
            # so concurrent first refreshes cannot race on the same batch ID.
            await self.conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('cjena.facts_head'))"
            )
            await self.conn.execute(
                "SELECT batch_id FROM cjena.facts_head WHERE singleton FOR UPDATE"
            )

        async def head_batch(self):
            row = await self.conn.fetchrow(
                "SELECT batch_id FROM cjena.facts_head WHERE singleton"
            )
            return row["batch_id"] if row else None

        async def batch_report(self, batch_id):
            if batch_id is None:
                return {}
            row = await self.conn.fetchrow(
                "SELECT report FROM cjena.facts_batch WHERE id = $1", batch_id
            )
            return dict(row["report"]) if row else {}

        async def folded_keys(self, chain_codes):
            # Luna #619 round 14 finding 2: the commit-safe cursor is the fold
            # KEY set, not a timestamp — return EVERY folded run for the
            # tracked chains (no >= checkpoint filter), so a fold committed
            # late with an older folded_at is still seen and deduped by key.
            # fold_runs.chain_id is an integer FK; refresh reads the chain
            # CODE (grocery_scope is keyed by code). Join.
            codes = sorted(c for c in (chain_codes or ()) if c)
            if not codes:
                rows = await self.conn.fetch(
                    "SELECT c.code AS chain, fr.price_date, fr.folded_at, "
                    "fr.verdict FROM cjena.fold_runs fr "
                    "JOIN public.chains c ON c.id = fr.chain_id "
                    "WHERE fr.verdict = 'folded'"
                )
            else:
                rows = await self.conn.fetch(
                    "SELECT c.code AS chain, fr.price_date, fr.folded_at, "
                    "fr.verdict FROM cjena.fold_runs fr "
                    "JOIN public.chains c ON c.id = fr.chain_id "
                    "WHERE fr.verdict = 'folded' AND c.code = ANY($1)",
                    codes,
                )
            return [dict(r) for r in rows]

        async def listings(self, chain_codes, fold_dates=None):
            # The real listing surface: chain_products (name/category) joined
            # to products (ean/brand) and the observations in public.prices.
            # Luna #619 round 12 finding 2: the price basis is the LATEST
            # observation AS OF each processed publication's price date — not
            # the current max — so an earlier pending fold is never starved by
            # a later publication whose prices have already advanced.
            if not chain_codes:
                return []
            fold_dates = fold_dates or {}
            chains = [c for c in sorted(chain_codes) if fold_dates.get(c)]
            if not chains:
                return []
            dates = [fold_dates[c] for c in chains]
            rows = await self.conn.fetch(
                "SELECT cp.product_id, c.code AS chain, cp.id AS "
                "chain_product_id, cp.name, cp.category, cp.unit, cp.quantity, '' AS off_tags, "
                "p.ean, "  # Luna #619 round 24: pack
                # sizing reads these (compute_offer_pack); omitting them gave
                # refreshed offers the wrong unit/pack size.
                "(MAX(pr.price_date) IS NOT NULL) AS price_dependent, "
                "MAX(pr.price_date) AS price_basis_date "
                "FROM chain_products cp "
                "JOIN public.chains c ON c.id = cp.chain_id "
                "LEFT JOIN public.products p ON p.id = cp.product_id "
                "JOIN UNNEST($2::text[], $3::date[]) AS fb(code, pd) "
                "  ON fb.code = c.code "
                "LEFT JOIN public.prices pr ON pr.chain_product_id = cp.id "
                "  AND pr.price_date <= fb.pd "
                "WHERE c.code = ANY($1) "
                "GROUP BY cp.id, cp.product_id, c.code, cp.name, cp.category, "
                "cp.unit, cp.quantity, p.ean",
                sorted(chain_codes),
                chains,
                dates,
            )
            return [dict(r) for r in rows]

        async def active_facts(self):
            rows = await self.conn.fetch(
                "SELECT product_id, leaf_id, review_status, source, "
                "confidence, commodity, variant, brand, clean_name "
                "FROM cjena.product_facts_active"
            )
            return [dict(r) for r in rows]

        async def active_packs(self):
            rows = await self.conn.fetch(
                "SELECT chain_product_id, family, inner_qty, pack_count, "
                "size, wholesale_case, evidence, price_dependent, "
                "price_basis_date, input_hash "
                "FROM cjena.offer_pack_active"
            )
            return [dict(r) for r in rows]

        async def insert_batch(self, batch_id, report):
            self._batch = batch_id
            await self.conn.execute(
                "INSERT INTO cjena.facts_batch (id, taxonomy_sha, rules_sha, report) "
                "VALUES ($1, '', '', $2::jsonb)",
                batch_id,
                json.dumps(report),
            )

        async def insert_facts(self, rows):
            for r in rows:
                await self.conn.execute(
                    "INSERT INTO cjena.product_facts "
                    "(batch_id, product_id, leaf_id, commodity, variant, brand, "
                    "clean_name, confidence, source, review_status, input_hash) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
                    self._batch,
                    r["product_id"],
                    r.get("leaf_id"),
                    r.get("commodity"),
                    r.get("variant"),
                    r.get("brand"),
                    r.get("clean_name"),
                    float(r.get("confidence") or 0),
                    r.get("source") or "rule",
                    r.get("review_status") or "unknown",
                    r.get("input_hash") or "",
                )

        async def insert_packs(self, rows):
            for r in rows:
                await self.conn.execute(
                    "INSERT INTO cjena.offer_pack "
                    "(batch_id, chain_product_id, family, inner_qty, pack_count, "
                    "size, wholesale_case, evidence, price_dependent, "
                    "price_basis_date, input_hash) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
                    self._batch,
                    r["chain_product_id"],
                    r.get("family"),
                    r.get("inner_qty"),
                    r.get("pack_count"),
                    r.get("size"),
                    r.get("wholesale_case", False),
                    r.get("evidence"),
                    r.get("price_dependent", False),
                    r.get("price_basis_date"),
                    r.get("input_hash") or "",
                )

        async def switch_head(self, batch_id):
            # Luna #619 round 16/19 finding 2: upsert the singleton (a bare
            # UPDATE on a missing row affects 0 rows and the batch would
            # commit unpublished), then verify exactly one row carries the
            # new batch before committing.
            await self.conn.execute(
                "INSERT INTO cjena.facts_head (singleton, batch_id) VALUES "
                "(true, $1) ON CONFLICT (singleton) DO UPDATE "
                "SET batch_id = EXCLUDED.batch_id",
                batch_id,
            )
            row = await self.conn.fetchrow(
                "SELECT batch_id FROM cjena.facts_head WHERE singleton"
            )
            if not row or row["batch_id"] != batch_id:
                raise RuntimeError(
                    f"facts_head singleton not switched to batch {batch_id}"
                )

        async def commit(self):
            await self.conn.execute("COMMIT")

        async def rollback(self):
            await self.conn.execute("ROLLBACK")

    async def run() -> int:
        conn = await asyncpg.connect(args.dsn)
        try:
            await conn.execute("BEGIN")
            db = PgDB(conn)
            return await _arefresh(db)
        finally:
            await conn.close()

    return __import__("asyncio").run(run())


if __name__ == "__main__":
    raise SystemExit(main())
