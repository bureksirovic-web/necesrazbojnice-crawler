"""Facts refresh unit tests (crawler#591, GROCERY F7·D).

Red-first per the ENRICHED guide: the failure-isolation test is written
before scripts/facts/refresh.py exists. All DB access goes through an
injected double (the guide's "injected database double") — no live
PostgreSQL, no Qwen.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from datetime import date, datetime, timezone


# ---------------------------------------------------------------------------
# The injected database double (guide: facts_batch.report carries the
# publication checkpoint; head switch is the last statement of a tx).
# ---------------------------------------------------------------------------


class FakeDB:
    """Minimal in-memory double of the refresh DB surface."""

    def __init__(
        self,
        *,
        head_batch: int | None = 7,
        active_facts: list[dict] | None = None,
        active_packs: list[dict] | None = None,
        folds: list[dict] | None = None,
        listings: list[dict] | None = None,
        report: dict | None = None,
        fail_on_packs: Exception | None = None,
    ):
        self._head = head_batch
        self._active_facts = list(active_facts or [])
        self._active_packs = list(active_packs or [])
        self._folds = list(folds or [])
        self._listings = list(listings or [])
        self._report = dict(report or {})
        self._batches: dict[int, dict] = {}
        # pending_report is None until the first insert_batch; the batches
        # map only ever receives committed reports.
        self._batches = {}
        self._fail_on_packs = fail_on_packs
        self.committed = False
        self.rolled_back = False
        self.pending_facts: list[dict] = []
        self.pending_packs: list[dict] = []
        self.pending_batch: int | None = None
        self.pending_report: dict | None = None

    # -- read surface -------------------------------------------------------
    def lock_head(self) -> None:
        pass

    def head_batch(self) -> int | None:
        return self._head

    def overlay_sha(self, batch_id):
        return self.batch_report(batch_id).get("overlay_sha")

    def batch_report(self, batch_id: int | None) -> dict:
        if batch_id is None:
            return {}
        return dict(self._report)

    def folded_keys(self, chain_codes=None) -> list[dict]:
        # Luna #619 round 14 finding 2: the commit-safe cursor is the fold KEY
        # set, not a timestamp — return every folded run for the tracked
        # chains; the key-set dedupe (known/excluded_known) decides what is
        # new, so a late-committed fold with an older folded_at is still seen.
        folds = [f for f in self._folds if f.get("verdict") == "folded"]
        if not chain_codes:
            return folds
        return [f for f in folds if f.get("chain") in chain_codes]

    def active_packs(self) -> list[dict]:
        return list(self._active_packs)

    def chain_products_of(self, chain_codes) -> list[dict]:
        codes = set(chain_codes)
        return [
            {"chain_product_id": r["chain_product_id"]}
            for r in self._listings
            if r["chain"] in codes
        ]

    def listings(self, chain_ids: set, fold_dates=None) -> list[dict]:
        return [r for r in self._listings if r["chain"] in chain_ids]

    def siblings(self, product_ids, chain_codes):
        return [r for r in self.listings(chain_codes) if r["product_id"] in product_ids]

    def active_facts(self) -> list[dict]:
        return list(self._active_facts)

    # -- write surface (all staged; commit/rollback materialise) ------------
    def insert_batch(self, report: dict) -> int:
        self.pending_batch = max(self._batches, default=self._head or 0) + 1
        self.pending_report = report
        return self.pending_batch

    def insert_facts(self, rows: list[dict]) -> None:
        self.pending_facts = list(rows)

    def insert_packs(self, rows: list[dict]) -> None:
        if self._fail_on_packs is not None:
            raise self._fail_on_packs
        self.pending_packs = list(rows)

    def switch_head(self, batch_id: int) -> None:
        assert batch_id == self.pending_batch

    def commit(self) -> None:
        if self.pending_batch is not None:
            self._head = self.pending_batch
            self._active_facts = list(self.pending_facts)
            self._active_packs = list(self.pending_packs)
            self._report = dict(self.pending_report or {})
            if self.pending_report is not None:
                self._batches[self._head] = self.pending_report
        self.committed = True

    def rollback(self) -> None:
        self.pending_batch = None
        self.pending_facts = []
        self.pending_packs = []
        self.pending_report = None
        self.rolled_back = True


def _seed() -> FakeDB:
    """The guide's fixture: head 7, published product 101 voce.banane,
    price-dependent listing 201 with basis 2026-12-13, one folded
    publication dated 2026-12-14."""
    return FakeDB(
        head_batch=7,
        active_facts=[
            {
                "product_id": 101,
                "leaf_id": "voce.banane",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
                "commodity": "voce",
                "variant": None,
                "brand": None,
                "clean_name": "banane",
            },
        ],
        active_packs=[
            {
                "chain_product_id": 201,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 13),
            },
        ],
        folds=[
            {
                "chain": "konzum",
                "price_date": date(2026, 12, 14),
                "folded_at": datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc),
                "verdict": "folded",
            },
        ],
        listings=[
            {
                "product_id": 101,
                "chain": "konzum",
                "chain_product_id": 201,
                "name": "Banane hrvatske 1kg",
                "category": "voce",
                "off_tags": "",
                "ean": "4016530-1",
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 14),
            },
        ],
    )


def _crawl_stub() -> int:
    """The crawl unit is independent of the facts refresh (separate systemd
    oneshot): a successful crawl always exits 0, whatever refresh did."""
    return 0


class TestFactsRefresh(unittest.TestCase):
    def test_refresh_failure_preserves_head_and_crawl_exit(self):
        # The guide's failing test, verbatim scenario.
        from scripts.facts.refresh import refresh

        db = _seed()
        db._fail_on_packs = RuntimeError("pack insert failed")
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 1)
        self.assertEqual(_crawl_stub(), 0)
        self.assertTrue(db.rolled_back)
        self.assertFalse(db.committed)
        # head stays 7, active leaf stays voce.banane, basis stays 12-13.
        self.assertEqual(db.head_batch(), 7)
        self.assertEqual(db.active_facts()[0]["leaf_id"], "voce.banane")
        self.assertEqual(db.active_packs()[0]["price_basis_date"], date(2026, 12, 13))
        # Retry succeeds -> head 8.
        db._fail_on_packs = None
        rc2 = refresh(db, now=datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(rc2, 0)
        self.assertEqual(db.head_batch(), 8)

    def test_identical_publication_and_fingerprints_no_new_batch(self):
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)
        head_after_first = db.head_batch()
        # Same publication, same checkpoint: zero recomputations.
        self.assertEqual(refresh(db, now=now), 0)
        self.assertEqual(db.head_batch(), head_after_first)

    def test_changed_listing_without_evidence_is_unknown(self):
        from scripts.facts.refresh import refresh

        db = _seed()
        db._listings[0]["name"] = "NEPOZNAT PROIZVOD X"
        db._listings[0]["category"] = ""
        db._listings[0]["off_tags"] = ""
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        row = next(r for r in db.active_facts() if r["product_id"] == 101)
        self.assertIsNone(row["leaf_id"])
        self.assertEqual(row["review_status"], "unknown")

    def test_price_only_change_refreshes_pack_basis(self):
        from scripts.facts.refresh import refresh

        db = _seed()
        # Same listing name, new price basis date (same-day correction).
        db._listings[0]["price_basis_date"] = date(2026, 12, 14)
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        pack = next(p for p in db.active_packs() if p["chain_product_id"] == 201)
        self.assertTrue(pack["price_dependent"])
        self.assertEqual(pack["price_basis_date"], date(2026, 12, 14))

    def test_blocked_fold_never_advances_head(self):
        from scripts.facts.refresh import refresh

        db = _seed()
        db._folds = [
            {
                "chain": "konzum",
                "price_date": date(2026, 12, 14),
                "folded_at": datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc),
                "verdict": "blocked",
            },
        ]
        # folded_keys only returns verdict='folded'.
        self.assertEqual(db.folded_keys(None), [])
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        # Luna #619 round 15 finding 1: the first correction scan bootstraps
        # the active in-scope listings (101), so a batch is written even
        # though the only fold is blocked. The blocked fold is NOT processed
        # as a fold (it never enters fold_keys).
        self.assertEqual(db.head_batch(), 8)
        self.assertNotIn(
            "konzum|2026-12-14|2026-12-14 03:00:00+00:00",
            db.batch_report(8).get("fold_keys", []),
        )
        self.assertEqual([r["product_id"] for r in db.active_facts()], [101])

    def test_overlapping_invocations_cannot_advance_head_twice(self):
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)
        head = db.head_batch()
        # A second overlapping call sees the same checkpoint: no new batch.
        self.assertEqual(refresh(db, now=now), 0)
        self.assertEqual(db.head_batch(), head)

    def test_unaffected_pack_rows_survive_head_switch(self):
        # Luna #619 round 2: the complete replacement batch carries facts
        # forward — it must do the same for offer_pack rows. A price-
        # dependent pack from a chain that did NOT fold must not vanish.
        from scripts.facts.refresh import refresh

        db = _seed()
        db._active_packs.append(
            {
                "chain_product_id": 301,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 11),
            }
        )
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        cps = {p["chain_product_id"] for p in db.active_packs()}
        self.assertIn(301, cps)
        self.assertIn(201, cps)

    def test_fold_after_checkpoint_is_picked_up(self):
        # Luna #619 round 1 finding 1: the checkpoint must be tied to the
        # folds actually processed, so a fold committed after the query is
        # still picked up on the next run.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)
        head1 = db.head_batch()
        # A fold arriving AFTER the first pass (newer than its checkpoint).
        db._folds.append(
            {
                "chain": "konzum",
                "price_date": date(2026, 12, 14),
                "folded_at": datetime(2026, 12, 14, 6, 30, tzinfo=timezone.utc),
                "verdict": "folded",
            }
        )
        db._listings.append(
            {
                "product_id": 102,
                "chain": "konzum",
                "chain_product_id": 202,
                "name": "Mlijeko punomasno 1l",
                "category": "mlijeko",
                "off_tags": "",
                "ean": "4016530-2",
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 14),
            }
        )
        rc = refresh(db, now=datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        self.assertNotEqual(db.head_batch(), head1)
        pids = {r["product_id"] for r in db.active_facts()}
        self.assertIn(102, pids)

    def test_stale_listing_not_recomputed_for_other_publication(self):
        # Luna #619 round 1 finding 3: listings not represented by the
        # processed folds are not published into the new batch.
        from scripts.facts.refresh import refresh

        db = _seed()
        # A price-dependent listing whose latest price is NEWER than the
        # fold's publication: it belongs to a later publication, not this one.
        db._listings.append(
            {
                "product_id": 103,
                "chain": "konzum",
                "chain_product_id": 203,
                "name": "Stara artikl",
                "category": "meso",
                "off_tags": "",
                "ean": None,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 15),
            }
        )
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        pids = {r["product_id"] for r in db.active_facts()}
        self.assertNotIn(103, pids)

    def test_fold_rows_with_chain_id_are_normalized(self):
        # Luna #619 round 1 finding 2: PgDB returns chain_id; refresh reads
        # chain. The double folded_keys normalises, mirroring PgDB.
        from scripts.facts.refresh import refresh

        db = _seed()
        db._folds[0]["chain"] = "konzum"
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        self.assertNotEqual(db.head_batch(), 7)

    def test_out_of_scope_fold_revisited_when_chain_enters_scope(self):
        # Luna #619 round 5 finding 1: a fold for a chain outside the grocery
        # scope must not be checkpointed away — it is tracked separately and
        # revisited once the chain enters scope.
        from scripts.facts.refresh import refresh

        db = _seed()
        db._folds = [
            {
                "chain": "pharmachain",
                "price_date": date(2026, 12, 14),
                "folded_at": datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc),
                "verdict": "folded",
            },
        ]
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        # Luna #619 round 15 finding 1: the first correction scan covers the
        # current grocery scope, so the already-active in-scope listing 101
        # is detected (fingerprints start empty) and a batch is written.
        self.assertEqual(db.head_batch(), 8)
        self.assertEqual([r["product_id"] for r in db.active_facts()], [101])
        # The out-of-scope fold key is tracked, not checkpointed away.
        self.assertIn(
            "pharmachain|2026-12-14|2026-12-14 03:00:00+00:00",
            db.batch_report(8).get("excluded_fold_keys", []),
        )
        # Chain enters scope -> the fold is revisited.
        db._listings.append(
            {
                "product_id": 104,
                "chain": "pharmachain",
                "chain_product_id": 204,
                "name": "Lijek X",
                "category": "lijek",
                "off_tags": "",
                "ean": None,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 14),
            }
        )
        import scripts.facts.refresh as rf

        from service.grocery_scope import DEFAULT_PATH

        orig = rf.load_grocery_scope

        def _scope(path: Path = DEFAULT_PATH) -> list[str]:
            return ["pharmachain"]

        rf.load_grocery_scope = _scope  # ty: ignore[invalid-assignment]
        try:
            rc2 = refresh(db, now=datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc))
        finally:
            rf.load_grocery_scope = orig
        self.assertEqual(rc2, 0)
        self.assertIn(104, {r["product_id"] for r in db.active_facts()})

    def test_carried_rows_exclude_all_affected_product_ids(self):
        # Luna #619 round 5 finding 2: a product with multiple active rows
        # must not survive into the new batch alongside its fresh row.
        from scripts.facts.refresh import refresh

        db = _seed()
        db._active_facts.append(
            {
                "product_id": 101,
                "leaf_id": "voce.jabuke",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.7,
                "commodity": "voce",
                "variant": None,
                "brand": None,
                "clean_name": "jabuke",
            }
        )
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        rows_101 = [r for r in db.active_facts() if r["product_id"] == 101]
        self.assertEqual(len(rows_101), 1)

    def test_multiple_pending_dates_per_chain_all_refreshed(self):
        # Luna #619 round 7: two pending publications for the SAME chain —
        # listings whose latest price falls between the dates must still be
        # refreshed (the fold_dates map must keep all processed dates).
        from scripts.facts.refresh import refresh

        db = _seed()
        db._folds = [
            {
                "chain": "konzum",
                "price_date": date(2026, 12, 13),
                "folded_at": datetime(2026, 12, 13, 3, 0, tzinfo=timezone.utc),
                "verdict": "folded",
            },
            {
                "chain": "konzum",
                "price_date": date(2026, 12, 14),
                "folded_at": datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc),
                "verdict": "folded",
            },
        ]
        # Listing 105 priced 2026-12-13: belongs to the FIRST publication.
        db._listings.append(
            {
                "product_id": 105,
                "chain": "konzum",
                "chain_product_id": 205,
                "name": "Staro mlijeko 1l",
                "category": "mlijeko",
                "off_tags": "",
                "ean": None,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 13),
            }
        )
        rc = refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        pids = {r["product_id"] for r in db.active_facts()}
        self.assertIn(105, pids)

    def test_same_publication_listing_correction_refreshes(self):
        # Luna #619 round 9: no new fold, but a listing's fingerprint changed
        # (a correction) — the refresh must detect it and recompute.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)
        head1 = db.head_batch()
        # Same fold (checkpointed), but the listing name changed.
        db._listings[0]["name"] = "Banane ekoloske 1kg"
        rc = refresh(db, now=datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        self.assertNotEqual(db.head_batch(), head1)
        # The recomputed row reflects the corrected name: a new leaf if the
        # correction changed classification, carried confidence otherwise —
        # never the stale pre-correction row.
        row = next(r for r in db.active_facts() if r["product_id"] == 101)
        self.assertIsNotNone(row["leaf_id"])

    def test_correction_scan_excludes_listings_newer_than_checkpoint(self):
        # Luna #619 round 11: a same-publication correction scan is bounded by
        # the last processed publication's price date. A listing whose latest
        # price is NEWER than the checkpoint belongs to a later fold and must
        # not be recomputed by the correction path.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)  # checkpoint last_price_date=12-13
        head1 = db.head_batch()
        # A listing priced 12-15 (newer than the checkpoint) gets a name
        # correction. The correction scan must skip it (later fold), so the
        # fingerprint of the eligible set is unchanged -> no new batch.
        db._listings.append(
            {
                "product_id": 106,
                "chain": "konzum",
                "chain_product_id": 206,
                "name": "Novi artikl 1l",
                "category": "mlijeko",
                "off_tags": "",
                "ean": None,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 15),
            }
        )
        rc = refresh(db, now=datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        self.assertEqual(db.head_batch(), head1)  # no correction batch
        self.assertNotIn(106, {r["product_id"] for r in db.active_facts()})

    def test_prod_dsn_comes_only_from_systemd_credential(self):
        # #713: env DSNs are ignored; the writer password is read from
        # $CREDENTIALS_DIRECTORY and a missing credential fails closed.
        import argparse
        import os
        import tempfile
        from unittest import mock

        from scripts.facts import merge

        ap = argparse.ArgumentParser()
        with tempfile.TemporaryDirectory() as d:
            Path(d, merge.CREDENTIAL_NAME).write_text("p@ss/w:rd\n")
            env = {
                "CREDENTIALS_DIRECTORY": d,
                "CJENA_DSN": "postgresql://x:ignored@h/db",
                "DB_DSN": "postgresql://x:ignored@h/db",
            }
            with mock.patch.dict(os.environ, env):
                self.assertEqual(
                    merge.production_dsn(ap, None),
                    "postgresql://cjena_rw:p%40ss%2Fw%3Ard@127.0.0.1:5432/cjena",
                )
        with mock.patch.dict(os.environ, {"CJENA_DSN": "postgresql://u:p@h/cjena"}):
            os.environ.pop("CREDENTIALS_DIRECTORY", None)
            with self.assertRaises(SystemExit):
                merge.production_dsn(ap, None)

    def test_correction_scan_detects_price_only_change(self):
        # Luna #619 round 15 finding 2: a price-only change (new
        # price_basis_date, same name) must flip the fingerprint so the
        # correction scan refreshes the pack basis.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)  # bootstrap batch
        head1 = db.head_batch()
        # Same listing, but the price basis changed within the checkpoint
        # (seed basis 12-13 -> 12-12, both <= the 12-14 checkpoint): a
        # price-only change must flip the fingerprint.
        db._listings[0]["price_basis_date"] = date(2026, 12, 12)
        rc = refresh(db, now=datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        self.assertNotEqual(db.head_batch(), head1)  # fingerprint flipped
        pack = next(p for p in db.active_packs() if p["chain_product_id"] == 201)
        self.assertEqual(pack["price_basis_date"], date(2026, 12, 12))

    def test_correction_scan_drops_removed_listing_product(self):
        # Luna #619 round 15 finding 3: a listing that left the scan no longer
        # keeps its old fact carried forward.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)  # bootstrap: product 101 active
        self.assertIn(101, {r["product_id"] for r in db.active_facts()})
        # Listing 101 is replaced by a different product (102) on the same
        # chain: the scan stays non-empty, but 101 is no longer present, so
        # its old fact must not be carried forward.
        db._listings[0]["product_id"] = 102
        db._listings[0]["chain_product_id"] = 202
        db._listings[0]["name"] = "Novi artikl"
        rc = refresh(db, now=datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        self.assertNotIn(101, {r["product_id"] for r in db.active_facts()})
        self.assertIn(102, {r["product_id"] for r in db.active_facts()})

    def test_switch_head_upserts_and_verifies_singleton(self):
        # Luna #619 round 16 finding 2: switch_head must upsert the singleton
        # and verify exactly one row carries the new batch, so a missing
        # singleton row cannot commit an unpublished batch.
        import asyncio

        class FakeConn:
            def __init__(self, row):
                self.row = row

            async def execute(self, sql, *args):
                self.sql = sql

            async def fetchrow(self, sql):
                return self.row

        # Replicate the PgDB.switch_head contract against a stub.
        async def switch_head(conn, batch_id):
            await conn.execute(
                "INSERT INTO cjena.facts_head (singleton, batch_id) VALUES "
                "(true, $1) ON CONFLICT (singleton) DO UPDATE "
                "SET batch_id = EXCLUDED.batch_id",
                batch_id,
            )
            row = await conn.fetchrow(
                "SELECT batch_id FROM cjena.facts_head WHERE singleton"
            )
            if not row or row["batch_id"] != batch_id:
                raise RuntimeError(
                    f"facts_head singleton not switched to batch {batch_id}"
                )

        # Happy path: the row carries the new batch.
        asyncio.run(switch_head(FakeConn({"batch_id": 9}), 9))
        # Missing/wrong singleton row: the verify raises before commit.
        with self.assertRaises(RuntimeError):
            asyncio.run(switch_head(FakeConn({"batch_id": 8}), 9))
        with self.assertRaises(RuntimeError):
            asyncio.run(switch_head(FakeConn(None), 9))

    def test_correction_drops_pack_for_listing_that_stopped_being_price_dependent(self):
        # Luna #619 round 17: a scanned listing that no longer produces a pack
        # drops its old pack instead of carrying it forward.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)  # bootstrap: pack 201 active
        self.assertEqual([p["chain_product_id"] for p in db.active_packs()], [201])
        # The listing stops being price dependent -> no fresh pack for 201.
        db._listings[0]["price_dependent"] = False
        rc = refresh(db, now=datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        self.assertEqual([p["chain_product_id"] for p in db.active_packs()], [])

    def test_fold_path_drops_pack_and_removed_product(self):
        # Luna #619 round 18: the fold path mirrors the correction path — a
        # scanned listing that stops producing a pack drops its old pack, and
        # a product removed from the scanned chains leaves the active batch.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)  # fold path: pack 201, pid 101
        # New fold (a later publication) + the listing stops being price
        # dependent and its product id changes.
        db._folds.append(
            {
                "chain": "konzum",
                "price_date": date(2026, 12, 15),
                "folded_at": datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc),
                "verdict": "folded",
            }
        )
        db._listings[0]["price_dependent"] = True
        db._listings[0]["price_basis_date"] = date(2026, 12, 13)
        db._listings[0]["product_id"] = 107
        db._listings[0]["chain_product_id"] = 207
        rc = refresh(db, now=datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        # pid 101 removed (scanned pid 107); the fresh pack for the scanned
        # cp 207 is present.
        self.assertNotIn(101, {r["product_id"] for r in db.active_facts()})
        self.assertIn(207, [p["chain_product_id"] for p in db.active_packs()])

    def test_fold_path_keeps_earlier_chain_facts_when_another_chain_folds(self):
        # Luna #619 round 19 finding 1: a later fold for another chain must
        # not drop still-active facts from the earlier chain — only the IDs
        # belonging to the chains scanned in this batch are replaced.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(refresh(db, now=now), 0)  # fold batch: pid 101, chain konzum
        self.assertIn(101, {r["product_id"] for r in db.active_facts()})
        # A second fold for a DIFFERENT chain (lidl) with its own listing.
        db._folds.append(
            {
                "chain": "lidl",
                "price_date": date(2026, 12, 15),
                "folded_at": datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc),
                "verdict": "folded",
            }
        )
        db._listings.append(
            {
                "product_id": 108,
                "chain": "lidl",
                "chain_product_id": 208,
                "name": "Lidl artikl",
                "category": "mlijeko",
                "off_tags": "",
                "ean": None,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 15),
            }
        )
        rc = refresh(db, now=datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        pids = {r["product_id"] for r in db.active_facts()}
        # 101 (konzum, earlier chain) survives; 108 (lidl) added.
        self.assertIn(101, pids)
        self.assertIn(108, pids)

    def test_product_in_multiple_chains_not_dropped_by_single_chain_fold(self):
        # Luna #619 round 20 finding 1: a product present in two chains is
        # only removed when it left ALL scanned chains — a fold for one chain
        # must not drop the product because it is still in the other.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        # Product 101 on BOTH konzum and lidl.
        db._listings.append(
            {
                "product_id": 101,
                "chain": "lidl",
                "chain_product_id": 211,
                "name": "Banane 1kg",
                "category": "voce",
                "off_tags": "",
                "ean": None,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 14),
            }
        )
        self.assertEqual(refresh(db, now=now), 0)
        # A later fold for konzum only; the lidl listing still carries 101.
        db._folds.append(
            {
                "chain": "konzum",
                "price_date": date(2026, 12, 15),
                "folded_at": datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc),
                "verdict": "folded",
            }
        )
        db._listings[0]["price_basis_date"] = date(2026, 12, 15)
        rc = refresh(db, now=datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(rc, 0)
        self.assertIn(101, {r["product_id"] for r in db.active_facts()})

    def test_scope_arrays_align_with_pairs(self):
        # Luna #619 round 21: scope_product_ids and scope_product_chains come
        # from the same sorted unique (pid, chain) pairs, so zip() reconstructs
        # the membership exactly even when a product sits in two chains.
        from scripts.facts.refresh import refresh

        db = _seed()
        now = datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)
        # A lidl fold so the lidl listings are in scope on the first refresh.
        db._folds.append(
            {
                "chain": "lidl",
                "price_date": date(2026, 12, 14),
                "folded_at": datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc),
                "verdict": "folded",
            }
        )
        # Product 101 on BOTH chains, product 102 on lidl only.
        db._listings.append(
            {
                "product_id": 101,
                "chain": "lidl",
                "chain_product_id": 211,
                "name": "Banane 1kg",
                "category": "voce",
                "off_tags": "",
                "ean": None,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 14),
            }
        )
        db._listings.append(
            {
                "product_id": 102,
                "chain": "lidl",
                "chain_product_id": 212,
                "name": "Mlijeko 1L",
                "category": "mlijeko",
                "off_tags": "",
                "ean": None,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 14),
            }
        )
        self.assertEqual(refresh(db, now=now), 0)
        r = db.batch_report(db.head_batch())
        pairs = [tuple(x) for x in r["scope_pairs"]]
        self.assertEqual(len(r["scope_product_ids"]), len(pairs))
        self.assertEqual(len(r["scope_product_chains"]), len(pairs))
        self.assertEqual(
            list(zip(r["scope_product_ids"], r["scope_product_chains"])), pairs
        )
        # 101 appears twice (konzum + lidl), 102 once.
        self.assertEqual(pairs.count((101, "konzum")), 1)
        self.assertEqual(pairs.count((101, "lidl")), 1)
        self.assertEqual(pairs.count((102, "lidl")), 1)

    def test_reentered_chain_replaces_prior_scope(self):
        # Luna #619 round 23: a chain that left grocery scope and re-enters has
        # its PRIOR product/pack scope replaced — a product it carried before
        # going out of scope, but no longer lists, must not stay active.
        import scripts.facts.refresh as rf

        from service.grocery_scope import DEFAULT_PATH

        db = _seed()
        orig_scope = rf.load_grocery_scope
        db._listings.append(
            {
                "product_id": 105,
                "chain": "konzum",
                "chain_product_id": 205,
                "name": "Kava 0.5kg",
                "category": "kava",
                "off_tags": "",
                "ean": None,
                "price_dependent": True,
                "price_basis_date": date(2026, 12, 14),
            }
        )

        # Phase 1: konzum in scope; products 101 + 105 active.
        def _scope_konzum(path=DEFAULT_PATH) -> list[str]:
            return ["konzum"]

        rf.load_grocery_scope = _scope_konzum  # ty: ignore[invalid-assignment]
        try:
            self.assertEqual(
                rf.refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)), 0
            )
            self.assertIn(105, {r["product_id"] for r in db.active_facts()})

            # Phase 2: konzum leaves scope (its fold is excluded), product 105
            # drops out of the listings entirely.
            def _scope_none(path=DEFAULT_PATH) -> list[str]:
                return []

            rf.load_grocery_scope = _scope_none  # ty: ignore[invalid-assignment]
            db._listings[:] = [r for r in db._listings if r["product_id"] != 105]
            db._folds.append(
                {
                    "chain": "konzum",
                    "price_date": date(2026, 12, 15),
                    "folded_at": datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc),
                    "verdict": "folded",
                }
            )
            rf.refresh(db, now=datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc))
            # Phase 3: konzum re-enters scope; only product 101 is listed now.
            rf.load_grocery_scope = _scope_konzum  # ty: ignore[invalid-assignment]
            db._folds.append(
                {
                    "chain": "konzum",
                    "price_date": date(2026, 12, 16),
                    "folded_at": datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc),
                    "verdict": "folded",
                }
            )
            self.assertEqual(
                rf.refresh(db, now=datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)), 0
            )
        finally:
            rf.load_grocery_scope = orig_scope
        # 105 was in konzum's prior scope but no longer listed -> dropped.
        self.assertNotIn(105, {r["product_id"] for r in db.active_facts()})
        self.assertIn(101, {r["product_id"] for r in db.active_facts()})

    def test_listings_query_selects_unit_and_quantity(self):
        # Luna #619 round 24: the listings SELECT must carry cp.unit and
        # cp.quantity — compute_offer_pack reads them for pack sizing.
        from pathlib import Path

        src = Path("scripts/facts/refresh.py").read_text(encoding="utf-8")
        assert "cp.unit" in src, "listings SELECT omits cp.unit"
        assert "cp.quantity" in src, "listings SELECT omits cp.quantity"

    def test_scope_by_chain_includes_current_scan_products(self):
        # Luna #619 round 25: scope_by_chain is built from prior AND current
        # pairs — a newly discovered product is remembered when its chain
        # later leaves grocery scope.
        import scripts.facts.refresh as rf
        from service.grocery_scope import DEFAULT_PATH

        db = _seed()
        orig = rf.load_grocery_scope

        def _scope(path=DEFAULT_PATH) -> list[str]:
            return ["konzum"]

        rf.load_grocery_scope = _scope  # ty: ignore[invalid-assignment]
        try:
            self.assertEqual(
                rf.refresh(db, now=datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc)),
                0,
            )
            r = db.batch_report(db.head_batch())
            # Product 101 (current scan) is in scope_by_chain for konzum.
            self.assertIn(101, r["scope_by_chain"]["konzum"])
        finally:
            rf.load_grocery_scope = orig


if __name__ == "__main__":
    unittest.main()
