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
import unittest
from argparse import ArgumentParser
from pathlib import Path

import pytest

from scripts.facts import merge
from scripts.facts.merge import (
    _apply_qwen_overlay,
    _strict_pid,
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
    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows):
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


def test_published_status_beats_quarantined_same_file(tmp_path):
    # Luna #640 review round: same file, equal confidence, explicit status
    # precedence — the published row wins regardless of leaf order (pre-fix
    # the leaf tiebreak let the later-alphabetical quarantined voce.banane
    # displace the published meso.piletina).
    header = "product_id\tleaf\tconfidence\treview_status\tsource\n"
    base = tmp_path / "kind_qwen.tsv"
    base.write_text(
        header
        + "1\tvoce.banane\t0.9\tquarantined\tqwen\n"
        + "1\tmeso.piletina\t0.9\tpublished\tqwen\n"
    )
    overlay = merge._read_qwen_union(
        base,
        tmp_path / "kind_qwen_v3.tsv",
        tmp_path / "kind_qwen_v4.tsv",
        tmp_path / "kind_qwen_verified.tsv",
        tmp_path / "verify-pass2.jsonl",
    )
    assert overlay[1]["review_status"] == "published"
    assert overlay[1]["leaf"] == "meso.piletina"


def test_quarantined_retry_does_not_displace_published(tmp_path):
    # Luna #640 review round: a later quarantined retry — even with higher
    # confidence — must not overwrite a published base row (pre-fix the bare
    # ``confidence >=`` comparison let it through via file order).
    header = "product_id\tleaf\tconfidence\treview_status\tsource\n"
    base = tmp_path / "kind_qwen.tsv"
    base.write_text(header + "1\tvoce.banane\t0.9\tpublished\tqwen\n")
    retry = tmp_path / "kind_qwen_v3.tsv"
    retry.write_text(header + "1\tvoce.banane\t0.95\tquarantined\tqwen\n")
    overlay = merge._read_qwen_union(
        base,
        retry,
        tmp_path / "kind_qwen_v4.tsv",
        tmp_path / "kind_qwen_verified.tsv",
        tmp_path / "verify-pass2.jsonl",
    )
    assert overlay[1]["review_status"] == "published"
    assert overlay[1]["confidence"] == 0.9


def test_overlay_vetoes_off_evidence_rows():
    """Luna #640 review round 2 (finding 1): the silent check must honour
    the rule row's own evidence — ``off_tags`` and a ``classifier_reason``
    other than ``no_match`` — so a published Qwen overlay cannot overwrite
    a product the classifier already touched (the real PID 4944
    ``off_rule_conflict`` case: off_tags present, leaf empty, and the
    overlay won with applied=1)."""
    classified = [
        {
            "product_id": 4944,
            "leaf": "",
            "review_status": "unknown",
            "source": "",
            "confidence": 0,
            "off_tags": "en:snacks,en:chocolates",
            "classifier_reason": "off_rule_conflict",
        },
        {
            "product_id": 4945,
            "leaf": "",
            "review_status": "unknown",
            "source": "",
            "confidence": 0,
            "off_tags": "",
            "classifier_reason": "ambiguous_off",
        },
        {
            "product_id": 4946,
            "leaf": "",
            "review_status": "unknown",
            "source": "",
            "confidence": 0,
            "off_tags": "",
            "classifier_reason": "no_match",
        },
    ]
    overlay = {
        pid: {
            "product_id": pid,
            "leaf": "sl.keksi",
            "review_status": "published",
            "source": "qwen",
            "confidence": 0.9,
        }
        for pid in (4944, 4945, 4946)
    }
    rebuilt, applied, silent_total = _apply_qwen_overlay(classified, overlay)
    # 4944 (off_tags) and 4945 (classifier_reason != no_match) keep their
    # rule-row evidence; only the true no_match row is replaced, and the
    # coverage counts are recomputed over the true silent set.
    assert silent_total == 1
    assert applied == 1
    assert rebuilt[0]["product_id"] == 4944
    assert rebuilt[0]["leaf"] == ""
    assert rebuilt[0]["off_tags"] == "en:snacks,en:chocolates"
    assert rebuilt[1]["leaf"] == ""
    assert rebuilt[1]["classifier_reason"] == "ambiguous_off"
    assert rebuilt[2]["leaf"] == "sl.keksi"
    assert rebuilt[2]["source"] == "qwen"


def test_strict_pid_enforces_int32_bounds():
    """Luna #640 review round 2 (finding 5): product_facts.product_id is a
    PostgreSQL integer (signed int32); _strict_pid must reject out-of-range
    values instead of letting them reach the DB."""
    assert _strict_pid(2**31 - 1) == 2**31 - 1
    assert _strict_pid(-(2**31)) == -(2**31)
    assert _strict_pid(str(2**31 - 1)) == 2**31 - 1
    assert _strict_pid(2**31) is None
    assert _strict_pid(-(2**31) - 1) is None
    assert _strict_pid("2147483648") is None
    assert _strict_pid("-2147483649") is None
    assert _strict_pid("99999999999999999999") is None


def test_merge_facts_rejects_out_of_int32_product_id():
    with pytest.raises(ValueError):
        merge_facts(
            [
                {
                    "product_id": 2**31,
                    "leaf": "voce.banane",
                    "review_status": "published",
                    "source": "rule",
                    "confidence": 0.8,
                }
            ],
            by_id=_BY_ID,
        )
    with pytest.raises(ValueError):
        merge_facts(
            [
                {
                    "product_id": -(2**31) - 1,
                    "leaf": "voce.banane",
                    "review_status": "published",
                    "source": "rule",
                    "confidence": 0.8,
                }
            ],
            by_id=_BY_ID,
        )
    got = merge_facts(
        [
            {
                "product_id": 2**31 - 1,
                "leaf": "voce.banane",
                "review_status": "published",
                "source": "rule",
                "confidence": 0.8,
            }
        ],
        by_id=_BY_ID,
    )
    assert got[0]["product_id"] == 2**31 - 1


def test_pass2_malformed_rows_are_skipped_not_fatal(tmp_path):
    # Luna #640 r2 + review round: one malformed pass-2 row must not crash
    # the merge before facts load — bad JSON, a missing product_id, a
    # non-integer id, a fractional id (1.5 must not veto product 1), a
    # boolean (true must not veto product 1 or 3) and an overflowing 1e999
    # (inf) are skipped (reported), while a valid rejection still vetoes.
    # Review round 2: valid JSON that is not an object (``[]`` / ``null``)
    # has no ``.get`` at all and must be skipped, not raise AttributeError.
    header = "product_id\tleaf\tconfidence\treview_status\tsource\n"
    base = tmp_path / "kind_qwen.tsv"
    base.write_text(
        header + "1\tvoce.banane\t0.9\tpublished\tqwen\n"
        "2\tmeso.piletina\t0.9\tpublished\tqwen\n"
        "3\tvoce.banane\t0.9\tpublished\tqwen\n"
    )
    pass2 = tmp_path / "verify-pass2.jsonl"
    pass2.write_text(
        "{not json\n"
        '{"match": false}\n'
        '{"product_id": "abc", "match": false}\n'
        '{"product_id": 1.5, "match": false}\n'
        '{"product_id": true, "match": false}\n'
        '{"product_id": 1e999, "match": false}\n'
        '{"product_id": 2, "match": false}\n'
        "[]\n"
        "null\n"
    )
    overlay = merge._read_qwen_union(
        base,
        tmp_path / "kind_qwen_v3.tsv",
        tmp_path / "kind_qwen_v4.tsv",
        tmp_path / "kind_qwen_verified.tsv",
        pass2,
    )
    assert overlay[1]["leaf"] == "voce.banane"  # untouched by the bad rows
    assert overlay[3]["leaf"] == "voce.banane"  # true did not coerce to 1/3
    assert 2 not in overlay  # the valid rejection still applies


def test_pass2_json_non_object_rows_are_skipped(tmp_path, capsys):
    """Luna #640 review round 2 (finding 2): valid JSON ``[]``/``null``
    decision lines are skipped with a log line, never AttributeError."""
    base = tmp_path / "kind_qwen.tsv"
    base.write_text(
        "product_id\tleaf\tconfidence\treview_status\tsource\n"
        "1\tvoce.banane\t0.9\tpublished\tqwen\n"
    )
    pass2 = tmp_path / "verify-pass2.jsonl"
    pass2.write_text('[]\nnull\n{"product_id": 1, "match": false}\n')
    overlay = merge._read_qwen_union(
        base,
        tmp_path / "kind_qwen_v3.tsv",
        tmp_path / "kind_qwen_v4.tsv",
        tmp_path / "kind_qwen_verified.tsv",
        pass2,
    )
    assert overlay == {}  # the only dict row vetoed product 1
    err = capsys.readouterr().err
    assert err.count("Skipping") >= 2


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

    async def capture(dsn, rows, *args):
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
    "target", ["invalid", "cjena", "cjena_stage_", "cjena_stage_test?dbname=other"]
)
def test_seed_refuses_unsafe_target_before_reading_files(target, monkeypatch):
    monkeypatch.setattr(
        merge, "_read_tsv", lambda _: pytest.fail("read before validation")
    )
    with pytest.raises(SystemExit) as exc:
        merge.main(["--dsn", f"postgresql:///{target}"])
    assert exc.value.code == 2


def test_seed_fails_closed_on_missing_leaf(tmp_path, monkeypatch):
    """Luna #640 review round (staging-only): the leaf classification must
    exist — a missing --leaf stops the seed BEFORE connecting. The Qwen
    overlay files keep the #639 acceptance behaviour (missing = skip + log),
    so only the leaf is a hard pre-connect requirement."""
    connected = []

    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows):
        connected.append(dsn)
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    with pytest.raises(SystemExit) as exc:
        merge.main(
            [
                "--dsn",
                "postgresql:///cjena_stage_640",
                "--leaf",
                str(tmp_path / "nope.tsv"),
                "--no-pack",
            ]
        )
    assert exc.value.code == 2
    assert connected == []


def _has_local_postgres() -> bool:
    # Luna #640 review round 2: the rig gate is the same non-sudo probe the
    # provisioner uses (unix-socket peer auth), not a fixed TCP port that
    # silently skips when the shared test DB is down.
    from tests._db_provision import local_postgres_available

    return local_postgres_available()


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
        """#705/#706 against a unique cjena_stage_* scratch database: an
        empty pack replacement carries the previous active packs into the
        new batch (they stay visible), and the new batch report carries the
        prior head's refresh checkpoint/fold keys forward (no cold start).
        Luna #640 review round: no fixed ``cjena`` database, no admin DSN —
        provision_scratch(with_schema=True) applies psql.sql and the private
        role owns the whole lifecycle (deprovision drops it)."""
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

            conn = await asyncpg.connect(prov.dsn)
            try:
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
                await load_staging(prov.dsn, rows, "tax", "rules", report1, packs)
                # #705: empty pack replacement must not hide the active packs.
                batch2 = await load_staging(
                    prov.dsn,
                    rows,
                    "tax",
                    "rules",
                    {"products": len(rows)},
                    [],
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


def _staging_input_set(directory: Path) -> list[str]:
    """A complete, valid, fully explicit staging input set."""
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
        "postgresql:///cjena_stage_640",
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


class _FakeAsyncpgModule:
    """Stands in for the asyncpg module (load_staging imports it lazily)."""

    def __init__(self, conn):
        self._conn = conn

    async def connect(self, dsn, database=None):
        return self._conn


def _fake_asyncpg(monkeypatch, conn):
    monkeypatch.setitem(sys.modules, "asyncpg", _FakeAsyncpgModule(conn))


def test_seed_fails_closed_on_missing_required_input(tmp_path, monkeypatch):
    """#704 (unconditional, staging-only): the seed stops BEFORE connecting
    when the leaf classification input is absent."""
    inputs = _staging_input_set(tmp_path)
    inputs[inputs.index("--leaf") + 1] = str(tmp_path / "typo.tsv")
    connected = []

    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows):
        connected.append(dsn)
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    with pytest.raises(SystemExit) as exc:
        merge.main(inputs)
    assert exc.value.code == 2
    assert connected == []


@pytest.mark.parametrize("breakage", ["leaf_header_only", "leaf_missing"])
def test_seed_fails_closed_on_empty_required_input(tmp_path, monkeypatch, breakage):
    """#704 (unconditional): a zero-row merge stops before connecting."""
    inputs = _staging_input_set(tmp_path)
    if breakage == "leaf_header_only":
        (tmp_path / "leaf.tsv").write_text(
            "product_id\tleaf\tconfidence\treview_status\tsource\n"
        )
    else:
        (tmp_path / "leaf.tsv").unlink()
    connected = []

    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows):
        connected.append(dsn)
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    with pytest.raises(SystemExit) as exc:
        merge.main(inputs)
    assert exc.value.code == 2
    assert connected == []


def test_staging_input_set_connects(tmp_path, monkeypatch):
    """Positive control: the full explicit staging set loads."""
    inputs = _staging_input_set(tmp_path)
    captured = {}

    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows):
        captured.update(dsn=dsn, rows=rows, report=report, pack_rows=pack_rows)
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    assert merge.main(inputs) == 0
    assert captured["dsn"] == "postgresql:///cjena_stage_640"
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
            "postgresql:///cjena_stage_640",
            rows,
            "tax",
            "rules",
            {"products": len(rows)},
            [],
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
    # Luna #640 review round 2 (finding 4): the batch report must reflect
    # the carried pack count, not the empty replacement's zero.
    batch_inserts = [
        args for sql, args in conn.executed if "INSERT INTO cjena.facts_batch" in sql
    ]
    assert batch_inserts, "facts_batch row was never inserted"
    report = json.loads(batch_inserts[0][2])
    assert report.get("packs") == 1, f"carried pack count missing from report: {report}"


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
            "postgresql:///cjena_stage_640",
            rows,
            "tax",
            "rules",
            {"products": len(rows)},
            [],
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
    inputs = _staging_input_set(tmp_path)
    captured = {}

    async def capture(dsn, rows, taxonomy_sha, rules_sha, report, pack_rows):
        captured["report"] = report
        return 1

    monkeypatch.setattr(merge, "load_staging", capture)
    assert merge.main(inputs) == 0
    report = captured["report"]
    assert 1 in report["overlay_products"]
    assert 2 in report["override_products"]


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
