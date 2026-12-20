"""cr#584 (GROCERY F5·D): deterministic merge of the #582 classification into
a product_facts batch + staging load / head flip.

Red-first: ``test_merge_is_deterministic_under_shuffle`` fails at import
(``ModuleNotFoundError: scripts.facts.merge``) before the module exists.
"""

from __future__ import annotations

import os
import random
import unittest
from argparse import ArgumentParser
from pathlib import Path

from scripts.facts.merge import (
    _apply_qwen_overlay,
    artifact_paths,
    load_staging,
    merge_facts,
)

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "service"
    / "db"
    / "migrations"
    / "2026-12-13_product_facts.sql"
)

# Minimal taxonomy the merge needs for commodity (leaf -> parent).
_BY_ID = {
    "voce.banane": {"id": "voce.banane", "parent": "voce_povrce"},
    "meso.piletina": {"id": "meso.piletina", "parent": "meso"},
}

ROWS = [
    {
        "product_id": 1,
        "leaf": "voce.banane",
        "review_status": "published",
        "source": "rule",
        "confidence": 0.8,
    },
    {
        "product_id": 2,
        "leaf": "meso.piletina",
        "review_status": "published",
        "source": "off",
        "confidence": 0.9,
    },
    {
        "product_id": 3,
        "leaf": None,
        "review_status": "unknown",
        "source": "",
        "confidence": 0,
    },
]


class TestMergePure(unittest.TestCase):
    def test_merge_is_deterministic_under_shuffle(self):
        base = merge_facts(ROWS, by_id=_BY_ID)
        for seed in range(5):
            shuffled = list(ROWS)
            random.Random(seed).shuffle(shuffled)
            got = merge_facts(shuffled, by_id=_BY_ID)
            self.assertEqual(
                [(r["product_id"], r["input_hash"]) for r in got],
                [(r["product_id"], r["input_hash"]) for r in base],
                f"shuffle seed {seed} changed the merge",
            )
        # output is sorted by product_id
        self.assertEqual([r["product_id"] for r in base], [1, 2, 3])

    def test_merge_conflict_collapses_to_unknown(self):
        conflict = [
            {
                "product_id": 7,
                "leaf": "voce.banane",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            },
            {
                "product_id": 7,
                "leaf": "meso.piletina",
                "review_status": "published",
                "source": "off",
                "confidence": 0.9,
            },
        ]
        got = merge_facts(conflict, by_id=_BY_ID)
        self.assertEqual(len(got), 1)
        self.assertIsNone(got[0]["leaf_id"])
        self.assertEqual(got[0]["review_status"], "unknown")
        self.assertEqual(got[0]["confidence"], 0)

    def test_source_normalisation_and_commodity(self):
        got = {r["product_id"]: r for r in merge_facts(ROWS, by_id=_BY_ID)}
        self.assertEqual(got[1]["source"], "rule")  # rule passes through
        self.assertEqual(got[2]["source"], "OFF")  # off -> OFF
        self.assertEqual(got[3]["source"], "rule")  # blank abstain -> rule
        self.assertEqual(got[1]["commodity"], "voce_povrce")  # leaf parent
        self.assertEqual(got[2]["commodity"], "meso")

    def test_merge_shuffled_duplicates_with_differing_fields(self):
        """Luna PR #605 round 3: rows agreeing on (leaf, review_status) but
        differing in source/confidence are combined deterministically — OFF
        wins over rule, confidence is the maximum — not collapsed to unknown.
        Only a disagreement on (leaf_id, review_status) is a conflict."""
        dup = [
            {
                "product_id": 5,
                "leaf": "voce.banane",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            },
            {
                "product_id": 5,
                "leaf": "voce.banane",
                "review_status": "published",
                "source": "off",
                "confidence": 0.9,
            },
        ]
        base = merge_facts(dup, by_id=_BY_ID)
        self.assertEqual(len(base), 1)
        # agreeing (leaf, status): the fact survives, OFF wins, max confidence
        self.assertEqual(base[0]["leaf_id"], "voce.banane")
        self.assertEqual(base[0]["review_status"], "published")
        self.assertEqual(base[0]["source"], "OFF")
        self.assertEqual(base[0]["confidence"], 0.9)
        for seed in range(5):
            shuffled = list(dup)
            random.Random(seed).shuffle(shuffled)
            got = merge_facts(shuffled, by_id=_BY_ID)
            self.assertEqual(got[0]["input_hash"], base[0]["input_hash"])
            self.assertEqual(got[0]["source"], "OFF")
            self.assertEqual(got[0]["confidence"], 0.9)

    def test_merge_detail_disagreement_conflicts(self):
        """Luna PR #605 round 4: rows agreeing on (leaf, review_status) but
        differing in the product details (commodity/variant/brand/clean_name)
        describe different products — the group quarantines to unknown, and
        shuffling the input cannot change which detail wins (there is none)."""
        dup = [
            {
                "product_id": 7,
                "leaf": "mlijeko.svjeze",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
                "brand": "Dalmacija",
                "clean_name": "mlijeko 1l",
            },
            {
                "product_id": 7,
                "leaf": "mlijeko.svjeze",
                "review_status": "published",
                "source": "off",
                "confidence": 0.9,
                "brand": "Croatica",
                "clean_name": "mlijeko 2l",
            },
        ]
        base = merge_facts(dup, by_id=_BY_ID)
        self.assertEqual(len(base), 1)
        # details disagree -> conflict -> unknown, no picked winner
        self.assertIsNone(base[0]["leaf_id"])
        self.assertEqual(base[0]["review_status"], "unknown")
        self.assertEqual(base[0]["confidence"], 0)
        self.assertIsNone(base[0]["brand"])
        self.assertIsNone(base[0]["clean_name"])
        for seed in range(5):
            shuffled = list(dup)
            random.Random(seed).shuffle(shuffled)
            got = merge_facts(shuffled, by_id=_BY_ID)
            self.assertEqual(got[0]["input_hash"], base[0]["input_hash"])
            self.assertEqual(got[0]["review_status"], "unknown")

    def test_merge_preserves_source_provenance(self):
        """Luna PR #605 round 6: retailer/qwen/review sources keep their
        provenance under a deterministic precedence (OFF > retailer > qwen >
        review > rule), not collapsed to rule."""
        dup = [
            {
                "product_id": 8,
                "leaf": "kava.kava",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            },
            {
                "product_id": 8,
                "leaf": "kava.kava",
                "review_status": "published",
                "source": "retailer",
                "confidence": 0.85,
            },
        ]
        got = merge_facts(dup, by_id=_BY_ID)
        self.assertEqual(got[0]["source"], "retailer")
        self.assertEqual(got[0]["confidence"], 0.85)
        # OFF still wins over retailer
        dup_off = [dict(dup[0], source="off"), dup[1]]
        self.assertEqual(merge_facts(dup_off, by_id=_BY_ID)[0]["source"], "OFF")

    def test_merge_identical_duplicates_collapse_cleanly(self):
        # Exact duplicates (same leaf/status/source/confidence) keep the fact.
        dup = [
            {
                "product_id": 6,
                "leaf": "meso.piletina",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            },
            {
                "product_id": 6,
                "leaf": "meso.piletina",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            },
        ]
        got = merge_facts(dup, by_id=_BY_ID)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["leaf_id"], "meso.piletina")
        self.assertEqual(got[0]["review_status"], "published")
        # Luna PR #605 round 5: an explicit commodity: null must not bypass the
        # leaf-parent fallback — commodity is derived from the leaf's parent.
        dup_null = [dict(r, commodity=None) for r in dup]
        got_null = merge_facts(dup_null, by_id=_BY_ID)
        self.assertEqual(got_null[0]["commodity"], "meso")

    def test_qwen_overlay_replaces_whole_silent_group(self):
        # Luna PR #605 (BLOCK): a product whose ENTIRE rule group is silent
        # takes the overlay row — one row, no leftover silent siblings that
        # would conflict the group.
        classified = [
            {
                "product_id": 7,
                "leaf": None,
                "review_status": "unknown",
                "source": "",
                "confidence": 0,
                "brand": "A",
            },
            {
                "product_id": 7,
                "leaf": "",
                "review_status": "unknown",
                "source": "",
                "confidence": 0,
                "brand": "B",
            },
        ]
        overlay = {
            7: {
                "product_id": 7,
                "leaf": "voce.banane",
                "review_status": "published",
                "source": "qwen",
                "confidence": 0.9,
                "brand": "Q",
            }
        }
        rebuilt, applied, silent_total = _apply_qwen_overlay(classified, overlay)
        self.assertEqual(applied, 1)
        self.assertEqual(silent_total, 1)
        self.assertEqual(len(rebuilt), 1)
        merged = merge_facts(rebuilt, by_id=_BY_ID)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["leaf_id"], "voce.banane")
        self.assertEqual(merged[0]["source"], "qwen")

    def test_qwen_overlay_keeps_group_when_any_row_has_leaf(self):
        # A sibling rule row still carrying a leaf means the group is NOT
        # silent: the rule fact survives and the overlay is not applied —
        # the old per-row swap would conflict the group to unknown.
        classified = [
            {
                "product_id": 8,
                "leaf": None,
                "review_status": "unknown",
                "source": "",
                "confidence": 0,
            },
            {
                "product_id": 8,
                "leaf": "voce.banane",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            },
        ]
        overlay = {
            8: {
                "product_id": 8,
                "leaf": "meso.piletina",
                "review_status": "published",
                "source": "qwen",
                "confidence": 0.9,
            }
        }
        rebuilt, applied, silent_total = _apply_qwen_overlay(classified, overlay)
        self.assertEqual(applied, 0)
        self.assertEqual(silent_total, 0)
        # The overlay row must NOT enter the group: rebuilt is exactly the
        # two rule rows. (merge_facts then collapses the silent+leaf group to
        # unknown per its conflict rule — the overlay never hijacks it.)
        self.assertEqual(rebuilt, classified)
        merged = merge_facts(rebuilt, by_id=_BY_ID)
        self.assertEqual(len(merged), 1)
        self.assertNotEqual(merged[0]["leaf_id"], "meso.piletina")
        # silent+leaf group conflicts -> unknown with the quarantine source.
        self.assertEqual(merged[0]["source"], "review")

    def test_qwen_overlay_coverage_counts_every_silent_product(self):
        # Coverage is measured over ALL fully-silent products, not just the
        # ones the overlay happens to cover: 1 of 2 silent products filled.
        classified = [
            {
                "product_id": 9,
                "leaf": "",
                "review_status": "unknown",
                "source": "",
                "confidence": 0,
            },
            {
                "product_id": 10,
                "leaf": "",
                "review_status": "unknown",
                "source": "",
                "confidence": 0,
            },
            {
                "product_id": 11,
                "leaf": "voce.banane",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            },
        ]
        overlay = {
            9: {
                "product_id": 9,
                "leaf": "meso.piletina",
                "review_status": "published",
                "source": "qwen",
                "confidence": 0.9,
            }
        }
        _rebuilt, applied, silent_total = _apply_qwen_overlay(classified, overlay)
        self.assertEqual(applied, 1)
        self.assertEqual(silent_total, 2)

    def test_conflict_provenance_reported_separately(self):
        # Luna PR #605 round 19: a conflicting group collapses to unknown with
        # source='rule' (the CHECK set has no conflict value); the provenance
        # is reported separately, not silently stored as a rule decision.
        from scripts.facts.merge import _conflict_products

        conflicting = [
            {
                "product_id": 20,
                "leaf": "voce.banane",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            },
            {
                "product_id": 20,
                "leaf": "meso.piletina",
                "review_status": "published",
                "source": "off",
                "confidence": 0.9,
            },
            {
                "product_id": 21,
                "leaf": "voce.banane",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            },
        ]
        merged = merge_facts(conflicting, by_id=_BY_ID)
        by_pid = {r["product_id"]: r for r in merged}
        self.assertEqual(by_pid[20]["review_status"], "unknown")
        # Luna PR #605 round 19: the quarantined conflict carries the
        # quarantine decision as its source (``review``), never a rule
        # decision; the conflict count is reported separately.
        self.assertEqual(by_pid[20]["source"], "review")
        self.assertEqual(_conflict_products(conflicting), 1)

    def test_overlay_malformed_confidence_never_crashes_load(self):
        # Luna PR #605 round 19: one bad confidence in the Qwen TSV must not
        # crash the staging load — the row is skipped, the good row survives.
        import tempfile
        from scripts.facts.merge import _read_qwen_overlay

        with tempfile.NamedTemporaryFile(
            "w", suffix=".tsv", delete=False, encoding="utf-8"
        ) as fh:
            fh.write(
                "product_id\tleaf\tconfidence\treview_status\n"
                "30\tvoce.banane\tnot_a_number\tpublished\n"
                "31\tmeso.piletina\t0.95\tpublished\n"
            )
            path = Path(fh.name)
        overlay = _read_qwen_overlay(path)
        self.assertEqual(sorted(overlay), [31])

    def test_pack_shuffled_duplicates_deterministic(self):
        """Luna PR #605 round 2: duplicate chain_product_id pack rows must not
        depend on input order. Identical duplicates keep the pack; a group
        that disagrees on any pack field is rejected — no winner is published."""
        from scripts.facts.merge import merge_packs

        dup = {
            "chain_product_id": 9,
            "pack_qty": "1.5",
            "pack_count": "1",
            "base_quantity": "1.5",
            "rule": "quantity",
        }
        base = merge_packs([dup, dict(dup)])
        self.assertEqual(len(base), 1)
        for seed in range(5):
            shuffled = [dup, dict(dup)]
            random.Random(seed).shuffle(shuffled)
            got = merge_packs(shuffled)
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0]["input_hash"], base[0]["input_hash"])
            self.assertEqual(got[0]["inner_qty"], base[0]["inner_qty"])

        # conflicting group: no pack published for that chain_product_id
        conflicting = merge_packs(
            [
                {**dup, "pack_qty": "2.0", "rule": "declared"},
                dup,
            ]
        )
        self.assertEqual(conflicting, [])

        # an unrelated clean chain_product_id still survives next to the conflict
        clean = {
            "chain_product_id": 10,
            "pack_qty": "6.0",
            "pack_count": "1",
            "base_quantity": "6.0",
            "rule": "quantity",
        }
        mixed = merge_packs([dict(dup), {**dup, "pack_qty": "2.0"}, clean])
        self.assertEqual([r["chain_product_id"] for r in mixed], [10])

        # Luna PR #605 round 7: a fractional pack_count is quarantined, never
        # truncated (1.5 must not become 1).
        frac = {
            "chain_product_id": 11,
            "pack_qty": "1.5",
            "pack_count": "1.5",
            "base_quantity": "1.5",
            "rule": "quantity",
        }
        self.assertEqual(merge_packs([frac]), [])
        # an integral count next to it still publishes
        integral = {**frac, "chain_product_id": 12, "pack_count": "2"}
        got = merge_packs([frac, integral])
        self.assertEqual([r["chain_product_id"] for r in got], [12])
        self.assertEqual(got[0]["pack_count"], 2)

        # Luna PR #605 round 8: NaN / inf / -inf pack_count values are
        # quarantined, never crash int() and never become a published count.
        for bad in ("NaN", "inf", "-inf", "nan"):
            got = merge_packs([{**frac, "chain_product_id": 13, "pack_count": bad}])
            self.assertEqual(got, [], f"{bad} must be quarantined")

        # Luna PR #605 round 12: non-finite quantities/sizes are quarantined,
        # never published as unit data.
        for bad in ("NaN", "inf", "-inf"):
            got = merge_packs([{**dup, "chain_product_id": 14, "pack_qty": bad}])
            self.assertEqual(got, [], f"pack_qty {bad} must be quarantined")
            got = merge_packs([{**dup, "chain_product_id": 14, "base_quantity": bad}])
            self.assertEqual(got, [], f"base_quantity {bad} must be quarantined")

        # Luna PR #605 round 15: supplied zero/negative quantities and sizes
        # are quarantined — a 0/negative pack size would poison unit-price
        # comparisons. An absent value still stays None (not quarantined).
        for bad_qty in ("0", "-1.5", "0.0"):
            got = merge_packs([{**dup, "chain_product_id": 15, "pack_qty": bad_qty}])
            self.assertEqual(got, [], f"pack_qty {bad_qty} must be quarantined")
        for bad_size in ("0", "-2", "0.00"):
            got = merge_packs(
                [{**dup, "chain_product_id": 15, "base_quantity": bad_size}]
            )
            self.assertEqual(got, [], f"base_quantity {bad_size} must be quarantined")
        # a clean row next to the rejected ones still publishes
        clean = {
            **dup,
            "chain_product_id": 16,
            "pack_qty": "2.0",
            "base_quantity": "0.5",
        }
        got = merge_packs(
            [
                {**dup, "chain_product_id": 15, "pack_qty": "0"},
                {**dup, "chain_product_id": 15, "base_quantity": "-1"},
                clean,
            ]
        )
        self.assertEqual([r["chain_product_id"] for r in got], [16])
        # absent pack_qty/base_quantity stay None, not quarantined
        absent = {"chain_product_id": 17, "pack_count": "1", "rule": "declared"}
        got = merge_packs([absent])
        self.assertEqual(len(got), 1)
        self.assertIsNone(got[0]["inner_qty"])
        self.assertIsNone(got[0]["size"])


def _has_local_postgres() -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", 55432)) == 0


@unittest.skipUnless(
    os.environ.get("CJENA_REQUIRE_DB") or _has_local_postgres(),
    "no local postgres reachable",
)
class TestMergeStaging(unittest.IsolatedAsyncioTestCase):
    async def test_load_batch_and_head_flip_restores_empty(self):
        from tests._db_provision import _pg, deprovision, provision_scratch

        prov = provision_scratch(with_schema=True)
        try:
            _pg(
                f"CREATE SCHEMA IF NOT EXISTS cjena; "
                f"GRANT CREATE ON DATABASE {prov.database} TO {prov.role}; "
                f"GRANT USAGE, CREATE ON SCHEMA cjena TO {prov.role}; "
                f"GRANT ALL ON ALL TABLES IN SCHEMA cjena TO {prov.role}; "
                f"GRANT ALL ON ALL SEQUENCES IN SCHEMA cjena TO {prov.role}; "
                f"GRANT ALL ON public.products TO {prov.role}; "
                f"GRANT ALL ON public.chain_products TO {prov.role}; "
                f"GRANT ALL ON public.chains TO {prov.role}; "
                f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
                database=prov.database,
            )
            import asyncpg

            # Seed the products the facts reference BEFORE the load (FK).
            seed = await asyncpg.connect(prov.dsn)
            try:
                await seed.execute(
                    "INSERT INTO public.products (id, ean) VALUES "
                    "(1, '1234567890128'), (2, '2234567890125'), (3, '3234567890122') "
                    "ON CONFLICT (id) DO NOTHING"
                )
            finally:
                await seed.close()

            rows = merge_facts(ROWS, by_id=_BY_ID)
            batch_id = await load_staging(
                prov.dsn, rows, "tax-sha", "rules-sha", {"products": len(rows)}
            )
            conn = await asyncpg.connect(prov.dsn)
            try:
                # head is on the new batch -> active set is non-empty
                n = await conn.fetchval(
                    "SELECT count(*) FROM cjena.product_facts_active"
                )
                self.assertGreater(n, 0)
                head = await conn.fetchval(
                    "SELECT batch_id FROM cjena.facts_head WHERE singleton"
                )
                self.assertEqual(head, batch_id)
                # flip the head back to NULL (batch 0) -> active set empty
                await conn.execute(
                    "UPDATE cjena.facts_head SET batch_id = NULL WHERE singleton"
                )
                n0 = await conn.fetchval(
                    "SELECT count(*) FROM cjena.product_facts_active"
                )
                self.assertEqual(n0, 0)
            finally:
                await conn.close()
        finally:
            deprovision(prov)


class TestArtifactPathsStagingMarker(unittest.TestCase):
    """Luna #626 r10 f2: an explicit --qwen-dir for staging must carry a
    matching .database marker; only the implicit default grocery dir keeps the
    legacy-shared-ID shortcut."""

    def _parser(self):
        return ArgumentParser(exit_on_error=False)

    def test_explicit_staging_dir_without_marker_is_rejected(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                artifact_paths(self._parser(), "cjena_stage_grocery", Path(tmp))

    def test_explicit_staging_dir_with_matching_marker_uses_it(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / ".database").write_text("cjena_stage_grocery\n")
            directory, overrides = artifact_paths(
                self._parser(), "cjena_stage_grocery", d
            )
            self.assertEqual(directory, d)
            self.assertEqual(overrides, d / "facts_overrides.tsv")

    def test_explicit_staging_dir_with_mismatched_marker_is_rejected(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / ".database").write_text("cjena\n")
            with self.assertRaises(SystemExit):
                artifact_paths(self._parser(), "cjena_stage_grocery", d)


if __name__ == "__main__":
    unittest.main()
