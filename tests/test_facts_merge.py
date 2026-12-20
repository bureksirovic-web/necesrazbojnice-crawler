"""cr#584 (GROCERY F5·D): deterministic merge of the #582 classification into
a product_facts batch + staging load / head flip.

Red-first: ``test_merge_is_deterministic_under_shuffle`` fails at import
(``ModuleNotFoundError: scripts.facts.merge``) before the module exists.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import secrets
import sys
import tempfile
import types
import unittest
from pathlib import Path

import pytest

from scripts.facts import merge
from scripts.facts.merge import _apply_qwen_overlay, load_staging, merge_facts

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


def _seed_inputs(directory: Path) -> list[str]:
    """The verifier exports positives only. Its JSONL can veto a stale TSV."""
    header = "product_id\tleaf\tconfidence\treview_status\tsource\n"
    (directory / "leaf.tsv").write_text(
        header
        + "".join(f"{pid}\t\t0\tunknown\t\n" for pid in range(1, 7))
        + "7\tvoce.banane\t0.9\tpublished\toff\n"
        "8\tvoce.banane\t0.8\tpublished\trule\n"
        "9\t\t0\tunknown\trule\n"
        "10\t\t0\tunknown\tOFF\n"
    )
    (directory / "kind_qwen.tsv").write_text(
        header + "1\tmeso.piletina\t0.79\tquarantined\tqwen\n"
        "2\tmeso.piletina\t0.79\tquarantined\tqwen\n"
        "3\tmeso.piletina\t0.99\tpublished\tqwen\n"
        "4\tvoce.banane\t0.88\tpublished\tqwen\n"
    )
    (directory / "kind_qwen_v4.tsv").write_text(
        header + "2\tmeso.piletina\t0.99\tpublished\tqwen\n"
        "5\tmeso.piletina\t0.87\tpublished\tqwen\n"
    )
    (directory / "kind_qwen_verified.tsv").write_text(
        header.rstrip() + "\tmatch\n"
        "1\tmeso.piletina\t0.7\tpublished\tqwen\ttrue\n"
        "2\tmeso.piletina\t0.8\tpublished\tqwen\ttrue\n"
        "3\t\t\trejected\t\tfalse\n"
        + "".join(
            f"{pid}\tmeso.piletina\t1\tpublished\tqwen\t\n" for pid in range(6, 11)
        )
    )
    (directory / "verify-pass2.jsonl").write_text('{"product_id":2,"match":false}\n')
    (directory / "human.tsv").write_text(
        "product_id\tleaf\tsource\tnote\n6\tvoce.banane\thuman\tok\n"
    )
    return [
        "--no-pack",
        "--leaf",
        str(directory / "leaf.tsv"),
        "--qwen",
        str(directory / "kind_qwen.tsv"),
        "--overrides",
        str(directory / "human.tsv"),
    ]


def _check_seed(rows):
    facts = {
        r["product_id"]: (r["leaf_id"], r["source"], r["review_status"]) for r in rows
    }
    assert facts == {
        1: ("meso.piletina", "qwen", "published"),  # lower-confidence confirmation
        2: (None, "rule", "unknown"),  # JSONL veto beats retry and verified TSV
        3: (None, "rule", "unknown"),  # negative TSV row has no leaf/confidence
        4: ("voce.banane", "qwen", "published"),
        5: ("meso.piletina", "qwen", "published"),  # v4 only
        6: ("voce.banane", "review", "published"),
        7: ("voce.banane", "OFF", "published"),
        8: ("voce.banane", "rule", "published"),
        9: (None, "rule", "unknown"),
        10: (None, "OFF", "unknown"),
    }


def test_manual_overlay_union(tmp_path, monkeypatch):
    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows, *, prod):
        assert not prod
        assert "/cjena_stage_grocery?" in dsn
        _check_seed(rows)
        assert rows[0]["confidence"] == 0.7
        assert rows[6]["confidence"] == 0.9
        assert report["qwen_applied"] == 3
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    assert merge.main(_seed_inputs(tmp_path)) == 0


def test_positive_only_verifier_export_and_retry_precedence(tmp_path):
    _seed_inputs(tmp_path)
    # The real verifier writes the original pass-1 confidence and no match
    # column. The base export may have stripped the quarantined leaf.
    header = "product_id\tleaf\tconfidence\treview_status\tsource\n"
    verified = tmp_path / "kind_qwen_verified.tsv"
    verified.write_text(
        header + "6\tvoce.banane\t0.4\tpublished\tqwen\n"
        "1\tmeso.piletina\t1\tquarantined\tqwen\n"
        "2\tmeso.piletina\t0.95\tpublished\tqwen\n"
    )
    retry = tmp_path / "kind_qwen_v3.tsv"
    retry.write_text(
        header + "4\tmeso.piletina\t0.6\tpublished\tqwen\n"
        "5\tvoce.banane\t0.7\tpublished\tqwen\n"
    )
    overlay = merge._read_qwen_union(
        tmp_path / "kind_qwen.tsv",
        retry,
        tmp_path / "kind_qwen_v4.tsv",
        verified,
        tmp_path / "verify-pass2.jsonl",
    )
    assert overlay[6]["review_status"] == "published"
    assert overlay[1]["review_status"] == "quarantined"
    assert 2 not in overlay
    assert overlay[4]["leaf"] == "voce.banane"
    assert overlay[5]["leaf"] == "meso.piletina"


def test_retry_confirmation_replaces_equal_confidence_quarantine(tmp_path):
    # Luna #640: an equal-confidence retry confirmation replaces a quarantined
    # base row — ties resolve in favour of the later confirmation.
    header = "product_id\tleaf\tconfidence\treview_status\tsource\n"
    base = tmp_path / "kind_qwen.tsv"
    base.write_text(header + "1\tvoce.banane\t0.9\tquarantined\tqwen\n")
    retry = tmp_path / "kind_qwen_v3.tsv"
    retry.write_text(header + "1\tvoce.banane\t0.9\tpublished\tqwen\n")
    overlay = merge._read_qwen_union(
        base,
        retry,
        tmp_path / "kind_qwen_v4.tsv",
        tmp_path / "kind_qwen_verified.tsv",
        tmp_path / "verify-pass2.jsonl",
    )
    assert overlay[1]["review_status"] == "published"
    assert overlay[1]["leaf"] == "voce.banane"


def test_pass2_malformed_rows_are_skipped_not_fatal(tmp_path):
    # Luna #640 r2: one malformed pass-2 row must not crash the merge before
    # facts load — bad JSON, a missing product_id and a non-integer id are
    # skipped (reported), while a valid rejection in the same file still vetoes.
    header = "product_id\tleaf\tconfidence\treview_status\tsource\n"
    base = tmp_path / "kind_qwen.tsv"
    base.write_text(
        header + "1\tvoce.banane\t0.9\tpublished\tqwen\n"
        "2\tmeso.piletina\t0.9\tpublished\tqwen\n"
    )
    pass2 = tmp_path / "verify-pass2.jsonl"
    pass2.write_text(
        "{not json\n"
        '{"match": false}\n'
        '{"product_id": "abc", "match": false}\n'
        '{"product_id": 2, "match": false}\n'
    )
    overlay = merge._read_qwen_union(
        base,
        tmp_path / "kind_qwen_v3.tsv",
        tmp_path / "kind_qwen_v4.tsv",
        tmp_path / "kind_qwen_verified.tsv",
        pass2,
    )
    assert overlay[1]["leaf"] == "voce.banane"  # untouched by the bad rows
    assert 2 not in overlay  # the valid rejection still applies


def test_custom_overlay_paths_and_missing_files(tmp_path, monkeypatch, capsys):
    args = _seed_inputs(tmp_path)
    retry = tmp_path / "custom-retry.tsv"
    (tmp_path / "kind_qwen_v4.tsv").rename(retry)
    verified = tmp_path / "custom-verdict.tsv"
    (tmp_path / "kind_qwen_verified.tsv").rename(verified)
    decisions = tmp_path / "custom-log.jsonl"
    (tmp_path / "verify-pass2.jsonl").rename(decisions)
    args += [
        "--qwen-v4",
        str(retry),
        "--qwen-verified",
        str(verified),
        "--qwen-pass2",
        str(decisions),
    ]
    batches = []

    async def capture(dsn, rows, *args, prod):
        assert not prod
        batches.append(rows)
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    assert merge.main(args) == 0
    _check_seed(batches[0])
    verified.unlink()
    assert merge.main(args) == 0
    assert batches[1][0]["review_status"] == "quarantined"
    assert batches[1][1]["leaf_id"] is None  # JSONL still applies
    assert "custom-verdict.tsv" in capsys.readouterr().err
    retry.unlink()
    (tmp_path / "kind_qwen.tsv").unlink()
    assert merge.main(args) == 0
    stderr = capsys.readouterr().err
    assert "custom-retry.tsv" in stderr and "kind_qwen.tsv" in stderr
    assert not any(row["source"] == "qwen" for row in batches[2])


@pytest.mark.parametrize(
    "target", ["invalid", "cjena_stage_", "cjena_stage_test?dbname=other"]
)
def test_seed_refuses_unsafe_target_before_reading_files(target, monkeypatch):
    monkeypatch.setattr(
        merge, "_read_tsv", lambda _: pytest.fail("read before validation")
    )
    with pytest.raises(SystemExit) as exc:
        merge.main(["--dsn", f"postgresql:///{target}"])
    assert exc.value.code == 2


def test_prod_gate_requires_every_overlay_input(capsys):
    """Luna #640 r2: --prod demands an explicit path for EVERY overlay input —
    retry, v4, verified and pass-2 included — so production input selection is
    fully explicit with no silent discovery beside --qwen. Pre-fix this input
    set (leaf+qwen+overrides+no-pack) cleared the gate and implicitly discovered
    the retry/verified/pass-2 files; now the gate rejects it."""
    with pytest.raises(SystemExit) as exc:
        merge.main(
            [
                "--dsn",
                "postgresql:///cjena",
                "--prod",
                "--leaf",
                "leaf.tsv",
                "--qwen",
                "kind_qwen.tsv",
                "--overrides",
                "overrides.tsv",
                "--no-pack",
            ]
        )
    assert exc.value.code == 2
    err = capsys.readouterr().err
    for flag in ("--qwen-retry", "--qwen-v4", "--qwen-verified", "--qwen-pass2"):
        assert flag in err, f"gate message must name {flag}: {err}"


def _has_local_postgres() -> bool:
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            return s.connect_ex(("127.0.0.1", 55432)) == 0
    except PermissionError:
        return False


@unittest.skipUnless(
    os.environ.get("CJENA_REQUIRE_DB") or _has_local_postgres(),
    "no local postgres reachable",
)
class TestMergeStaging(unittest.IsolatedAsyncioTestCase):
    async def test_load_batch_and_head_flip_restores_empty(self):
        from tests._db_provision import _pg, deprovision, provision_scratch

        prov = provision_scratch(
            database=f"cjena_stage_merge_{secrets.token_hex(6)}", with_schema=True
        )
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

                await conn.execute(
                    "INSERT INTO public.products (id, ean) "
                    "SELECT i, 'test-' || i FROM generate_series(4, 10) i"
                )
                with tempfile.TemporaryDirectory() as td:
                    args = _seed_inputs(Path(td)) + ["--dsn", prov.dsn]
                    self.assertEqual(await asyncio.to_thread(merge.main, args), 0)
                    _check_seed(
                        await conn.fetch("SELECT * FROM cjena.product_facts_active")
                    )
                    (Path(td) / "kind_qwen_verified.tsv").unlink()
                    self.assertEqual(await asyncio.to_thread(merge.main, args), 0)
                    self.assertEqual(
                        await conn.fetchval(
                            "SELECT review_status FROM cjena.product_facts_active "
                            "WHERE product_id = 1"
                        ),
                        "quarantined",
                    )
            finally:
                await conn.close()
        finally:
            deprovision(prov)

    async def test_seed_preserves_packs_and_refresh_state(self):
        """#705/#706 against real staging postgres: an empty pack
        replacement carries the previous active packs into the new batch
        (they stay visible), and the new batch report carries the prior
        head's refresh checkpoint/fold keys forward (no cold start)."""
        from tests._db_provision import _pg, deprovision, provision_scratch

        prov = provision_scratch(
            database=f"cjena_stage_merge639_{secrets.token_hex(6)}",
            with_schema=True,
        )
        try:
            _pg(
                f"CREATE SCHEMA IF NOT EXISTS cjena; "
                f"GRANT CREATE ON DATABASE {prov.database} TO {prov.role}; "
                f"GRANT USAGE, CREATE ON SCHEMA cjena TO {prov.role}; "
                f"GRANT ALL ON ALL TABLES IN SCHEMA cjena TO {prov.role}; "
                f"GRANT ALL ON ALL SEQUENCES IN SCHEMA cjena TO {prov.role}; "
                f"GRANT USAGE ON SCHEMA public TO {prov.role}; "
                f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {prov.role}; "
                f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {prov.role};",
                database=prov.database,
            )
            import asyncpg

            # The prod path demands a database named exactly /cjena, so build
            # one on the same scratch server owned by the private role.
            import subprocess

            from tests._db_provision import _dsn_for_db, ci_admin_dsn

            admin_dsn = ci_admin_dsn()
            # _pg hardcodes a 30 s timeout; dropping a stale /cjena database
            # (left by an earlier run with a since-dropped owner role) can
            # take longer, so run it directly with a wider budget.
            drop = subprocess.run(
                [
                    "psql",
                    admin_dsn,
                    "-tAc",
                    "DROP DATABASE IF EXISTS cjena WITH (FORCE)",
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if drop.returncode != 0:
                pytest.fail(f"DROP DATABASE cjena failed: {drop.stderr.strip()}")
            _pg("CREATE DATABASE cjena", database="postgres")
            _pg(
                f"GRANT CONNECT, CREATE, TEMP ON DATABASE cjena TO {prov.role}; "
                f"GRANT USAGE, CREATE ON SCHEMA public TO {prov.role};",
                database="cjena",
            )
            prod_dsn = prov.dsn.replace(f"/{prov.database}", "/cjena")
            psql_sql = (
                Path(__file__).resolve().parents[1] / "service" / "db" / "psql.sql"
            ).read_text(encoding="utf-8")
            # psql.sql needs superuser (CREATE EXTENSION earthdistance), so
            # apply it as the admin, like provision_scratch does.
            s = subprocess.run(
                ["psql", _dsn_for_db(ci_admin_dsn(), "cjena")],
                input=psql_sql,
                capture_output=True,
                text=True,
                timeout=120,
            )
            tolerated = "function unaccent(unknown, text) does not exist"
            unexpected = [
                ln
                for ln in s.stderr.splitlines()
                if ln.startswith("ERROR:") and tolerated not in ln
            ]
            if unexpected:
                pytest.fail(f"psql.sql failed on /cjena: {unexpected}")
            _pg(
                f"GRANT USAGE ON SCHEMA public TO {prov.role}; "
                f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {prov.role}; "
                f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {prov.role};",
                database="cjena",
            )
            migration = merge.MIGRATION.read_text(encoding="utf-8")
            conn = await asyncpg.connect(prod_dsn)
            try:
                await conn.execute(migration)
                await conn.execute(
                    "INSERT INTO public.products (id, ean) "
                    "VALUES (1, 'e1'), (2, 'e2'), (3, 'e3')"
                )
                await conn.execute(
                    "INSERT INTO public.chains (id, code) VALUES (1, 'z1')"
                )
                await conn.execute(
                    "INSERT INTO public.chain_products (id, chain_id, product_id, code, name) "
                    "VALUES (11, 1, 1, 'cp11', 'Stvar 11')"
                )
                rows = merge_facts(ROWS, by_id=_BY_ID)
                packs = [
                    {
                        "chain_product_id": 11,
                        "family": "kom",
                        "inner_qty": 6.0,
                        "pack_count": 1,
                        "size": 6.0,
                        "wholesale_case": False,
                        "evidence": "quantity",
                        "price_dependent": True,
                        "price_basis_date": None,
                        "input_hash": "pack-1",
                    }
                ]
                report1 = {
                    "products": len(rows),
                    "refresh_checkpoint": "2026-12-13T05:00:00+00:00",
                    "fold_keys": ["z1|20261213"],
                    "excluded_fold_keys": [],
                    "scope_chains": ["z1"],
                    "listing_fingerprints": ["fp-1"],
                }
                await load_staging(
                    prod_dsn, rows, "tax", "rules", report1, packs, prod=True
                )
                # #705: empty pack replacement must not hide the active packs.
                batch2 = await load_staging(
                    prod_dsn,
                    rows,
                    "tax",
                    "rules",
                    {"products": len(rows)},
                    [],
                    prod=True,
                )
                active_packs = await conn.fetch(
                    "SELECT chain_product_id FROM cjena.offer_pack_active"
                )
                assert [r["chain_product_id"] for r in active_packs] == [11], (
                    "empty pack replacement hid the active packs"
                )
                # #706: the new batch report carries the refresh state forward.
                report2 = json.loads(
                    await conn.fetchval(
                        "SELECT report FROM cjena.facts_batch WHERE id = $1", batch2
                    )
                )
                assert report2["fold_keys"] == ["z1|20261213"]
                assert report2["refresh_checkpoint"] == "2026-12-13T05:00:00+00:00"
            finally:
                await conn.close()
        finally:
            deprovision(prov)


# ---- review round #704/#705/#706 (PR #640, head 8c9f6bbd) ----


def _prod_input_set(directory: Path) -> list[str]:
    """A complete, valid, fully explicit --prod input set."""
    header = "product_id\tleaf\tconfidence\treview_status\tsource\n"
    (directory / "leaf.tsv").write_text(
        header + "1\t\t0\tunknown\t\n2\t\t0\tunknown\t\n"
    )
    (directory / "kind_qwen.tsv").write_text(
        header + "1\tmeso.piletina\t0.79\tquarantined\tqwen\n"
    )
    (directory / "kind_qwen_v3.tsv").write_text(
        header + "1\tmeso.piletina\t0.71\tquarantined\tqwen\n"
    )
    (directory / "kind_qwen_v4.tsv").write_text(
        header + "2\tmeso.piletina\t0.99\tpublished\tqwen\n"
    )
    (directory / "kind_qwen_verified.tsv").write_text(
        "product_id\tleaf\tconfidence\treview_status\tsource\tmatch\tverified_confidence\n"
        "1\tmeso.piletina\t0.7\tpublished\tqwen\ttrue\t0.9\n"
    )
    (directory / "verify-pass2.jsonl").write_text('{"product_id":1,"match":true}\n')
    (directory / "overrides.tsv").write_text(
        "product_id\tleaf\tsource\tnote\n2\tvoce.banane\thuman\tok\n"
    )
    (directory / "pack.tsv").write_text(
        "chain_product_id\tpack_qty\tpack_count\tbase_quantity\trule\n"
        "11\t6.0\t1\t6.0\tquantity\n"
    )
    return [
        "--dsn",
        "postgresql:///cjena",
        "--prod",
        "--leaf",
        str(directory / "leaf.tsv"),
        "--qwen",
        str(directory / "kind_qwen.tsv"),
        "--qwen-retry",
        str(directory / "kind_qwen_v3.tsv"),
        "--qwen-v4",
        str(directory / "kind_qwen_v4.tsv"),
        "--qwen-verified",
        str(directory / "kind_qwen_verified.tsv"),
        "--qwen-pass2",
        str(directory / "verify-pass2.jsonl"),
        "--overrides",
        str(directory / "overrides.tsv"),
        "--pack",
        str(directory / "pack.tsv"),
    ]


class _FakeConn:
    """Records every statement load_staging issues — no real DB needed."""

    def __init__(self, *, prior_report=None, prior_packs=()):
        self.prior_report = prior_report
        self.prior_packs = [dict(p) for p in prior_packs]
        self.executed = []
        self.many = []
        self.facts_rows = []
        self.pack_rows = []
        self.head = None

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        if "UPDATE cjena.facts_head" in sql:
            self.head = args[0]

    async def fetchrow(self, sql, *args):
        if "cjena.facts_head" in sql and "cjena.facts_batch" in sql:
            if self.prior_report is None:
                return None
            return {"report": json.dumps(self.prior_report)}
        return None

    async def fetchval(self, sql, *args):
        if "RETURNING id" in sql:
            self.executed.append((sql, args))
            return 7
        if "count(*) FROM cjena.product_facts" in sql:
            return len(self.facts_rows)
        if "count(*) FROM cjena.offer_pack" in sql:
            return len(self.pack_rows)
        return None

    async def fetch(self, sql, *args):
        if "offer_pack_active" in sql:
            return [dict(p) for p in self.prior_packs]
        return []

    async def executemany(self, sql, seq):
        seq = list(seq)
        self.many.append((sql, seq))
        if "INSERT INTO cjena.product_facts" in sql:
            self.facts_rows = seq
        elif "INSERT INTO cjena.offer_pack" in sql:
            self.pack_rows = seq

    async def close(self):
        pass


def _fake_asyncpg(monkeypatch, conn):
    mod = types.ModuleType("asyncpg")

    async def connect(dsn, database=None):
        return conn

    mod.connect = connect
    monkeypatch.setitem(sys.modules, "asyncpg", mod)


def test_prod_fails_closed_on_missing_required_input(tmp_path, monkeypatch):
    """#704: --prod stops BEFORE connecting when a required input is absent."""
    inputs = _prod_input_set(tmp_path)
    inputs[inputs.index("--overrides") + 1] = str(tmp_path / "typo.tsv")
    connected = []

    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows, *, prod):
        connected.append(dsn)
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    with pytest.raises(SystemExit) as exc:
        merge.main(inputs)
    assert exc.value.code == 2
    assert connected == []


@pytest.mark.parametrize(
    "breakage", ["leaf_header_only", "overrides_no_human", "pass2_empty"]
)
def test_prod_fails_closed_on_empty_required_input(tmp_path, monkeypatch, breakage):
    """#704: a required input with no valid rows stops the prod run."""
    inputs = _prod_input_set(tmp_path)
    if breakage == "leaf_header_only":
        (tmp_path / "leaf.tsv").write_text(
            "product_id\tleaf\tconfidence\treview_status\tsource\n"
        )
    elif breakage == "overrides_no_human":
        (tmp_path / "overrides.tsv").write_text(
            "product_id\tleaf\tsource\tnote\n2\tvoce.banane\trule\tok\n"
        )
    else:
        (tmp_path / "verify-pass2.jsonl").write_text("")
    connected = []

    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows, *, prod):
        connected.append(dsn)
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    with pytest.raises(SystemExit) as exc:
        merge.main(inputs)
    assert exc.value.code == 2
    assert connected == []


def test_prod_valid_input_set_connects(tmp_path, monkeypatch):
    """Positive control: the full explicit set passes the gate and loads."""
    inputs = _prod_input_set(tmp_path)
    captured = {}

    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows, *, prod):
        captured.update(prod=prod, rows=rows, report=report, pack_rows=pack_rows)
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    assert merge.main(inputs) == 0
    assert captured["prod"] is True
    assert captured["rows"]
    assert captured["pack_rows"]


def test_empty_pack_replacement_carries_forward_active_packs(tmp_path, monkeypatch):
    """#705: an empty pack replacement (--no-pack / header-only pack.tsv)
    carries the previous head's pack rows into the new batch before the
    head switch, so the active packs never disappear."""
    prior = {
        "chain_product_id": 11,
        "family": "kom",
        "inner_qty": 6.0,
        "pack_count": 1,
        "size": 6.0,
        "wholesale_case": False,
        "evidence": "quantity",
        "price_dependent": True,
        "price_basis_date": None,
        "input_hash": "h1",
    }
    conn = _FakeConn(prior_packs=[prior])
    _fake_asyncpg(monkeypatch, conn)
    rows = merge_facts(ROWS, by_id=_BY_ID)
    batch = asyncio.run(
        load_staging(
            "postgresql:///cjena",
            rows,
            "tax",
            "rules",
            {"products": len(rows)},
            [],
            prod=True,
        )
    )
    assert batch == 7
    pack_inserts = [
        seq for sql, seq in conn.many if "INSERT INTO cjena.offer_pack" in sql
    ]
    assert len(pack_inserts) == 1, "empty pack replacement inserted no packs"
    assert len(pack_inserts[0]) == 1
    assert pack_inserts[0][0][0] == batch
    assert conn.head == batch


def test_manual_seed_preserves_refresh_checkpoint_and_fold_keys(tmp_path, monkeypatch):
    """#706: the manual seed's batch report carries the prior head's
    refresh state (checkpoint, fold keys, scope, fingerprints) forward, so
    the next refresh does not treat the seeded batch as a cold start."""
    prior_report = {
        "refresh_checkpoint": "2026-12-13T05:00:00+00:00",
        "last_price_date": "2026-12-12",
        "fold_keys": ["konzum|20261213"],
        "excluded_fold_keys": [],
        "scope_chains": ["konzum"],
        "scope_pairs": [[1, "konzum"]],
        "scope_product_ids": [1],
        "scope_product_chains": ["konzum"],
        "scope_by_chain": {"konzum": [1]},
        "listing_fingerprints": ["fp-1"],
        "products": 2,
    }
    conn = _FakeConn(prior_report=prior_report)
    _fake_asyncpg(monkeypatch, conn)
    rows = merge_facts(ROWS, by_id=_BY_ID)
    asyncio.run(
        load_staging(
            "postgresql:///cjena",
            rows,
            "tax",
            "rules",
            {"products": len(rows)},
            [],
            prod=True,
        )
    )
    batch_inserts = [
        args for sql, args in conn.executed if "INSERT INTO cjena.facts_batch" in sql
    ]
    assert batch_inserts, "facts_batch was never inserted"
    report = json.loads(batch_inserts[0][2])
    assert report["refresh_checkpoint"] == "2026-12-13T05:00:00+00:00"
    assert report["fold_keys"] == ["konzum|20261213"]
    assert report["scope_by_chain"] == {"konzum": [1]}
    assert report["products"] == len(rows)  # fresh counts still win


def test_manual_seed_report_records_overlay_precedence_state(tmp_path, monkeypatch):
    """#706: the batch report preserves which products carry overlay and
    human-override decisions (the precedence state the deferred #625(b)
    refresh must reapply), not just counts."""
    inputs = _prod_input_set(tmp_path)
    captured = {}

    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows, *, prod):
        captured["report"] = report
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    assert merge.main(inputs) == 0
    report = captured["report"]
    assert 1 in report["overlay_products"]
    assert 2 in report["override_products"]


if __name__ == "__main__":
    unittest.main()
