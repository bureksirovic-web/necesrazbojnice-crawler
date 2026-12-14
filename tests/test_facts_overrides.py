"""cr#588 (GROCERY Q3·D): human product overrides + defect-loop triage."""

import tempfile
import unittest
from pathlib import Path

from scripts.facts.merge import _apply_overrides, _read_overrides, merge_facts
from scripts.facts.triage import triage


class TestOverrideApply(unittest.TestCase):
    def test_override_turns_owner_case_green(self):
        # The Djakovo owner case: Boso row 2 "banane" had no choice because
        # product 9584 (BANANA CAVENDISH II KL) was unknown. One override row
        # turns it green with no classifier change.
        classified = [
            {
                "product_id": 9584,
                "leaf": None,
                "review_status": "unknown",
                "source": "",
                "confidence": 0,
            }
        ]
        rebuilt, applied = _apply_overrides(classified, {9584: "voce.banane"})
        self.assertEqual(applied, 1)
        merged = merge_facts(rebuilt)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["leaf_id"], "voce.banane")
        self.assertEqual(merged[0]["review_status"], "published")
        self.assertEqual(merged[0]["source"], "review")

    def test_override_beats_qwen_row(self):
        # Human overrides win over rule/OFF/Qwen (scope-review fable52).
        classified = [
            {
                "product_id": 7,
                "leaf": "meso.piletina",
                "review_status": "published",
                "source": "qwen",
                "confidence": 0.9,
            }
        ]
        rebuilt, applied = _apply_overrides(classified, {7: "voce.banane"})
        self.assertEqual(applied, 1)
        merged = merge_facts(rebuilt)
        self.assertEqual(merged[0]["leaf_id"], "voce.banane")

    def test_missing_override_file_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(_read_overrides(Path(td) / "nope.tsv"), {})
        classified = [
            {
                "product_id": 1,
                "leaf": None,
                "review_status": "unknown",
                "source": "",
                "confidence": 0,
            }
        ]
        rebuilt, applied = _apply_overrides(classified, {})
        self.assertEqual(applied, 0)
        self.assertEqual(rebuilt, classified)

    def test_read_overrides_skips_malformed_rows(self):
        td = tempfile.mkdtemp()
        p = Path(td) / "facts_overrides.tsv"
        p.write_text(
            "product_id\tleaf\tsource\tnote\n"
            "9584\tvoce.banane\thuman\tok\n"
            "notanint\tvoce.kruska\thuman\tbad pid\n"
            "123\t\t Human \tempty leaf\n",
            encoding="utf-8",
        )
        self.assertEqual(_read_overrides(p), {9584: "voce.banane"})


class TestTriage(unittest.TestCase):
    def test_sorts_into_four_buckets(self):
        tasks = [
            {"task": "t1", "product_id": "9584", "leaf": "", "query": "banane"},
            {"task": "t2", "product_id": "", "leaf": "", "query": "čokolino"},
            {
                "task": "t3",
                "product_id": "5",
                "leaf": "meso.piletina",
                "query": "piletina",
            },
            {"task": "t4", "product_id": "", "leaf": "", "query": "", "defect": "web"},
        ]
        groups = triage(tasks)
        self.assertEqual([t["task"] for t in groups["facts"]], ["t1"])
        self.assertEqual([t["task"] for t in groups["intent"]], ["t2"])
        # Luna PR #617: pid+leaf with no explicit defect/reason is
        # presentation-only (web), never silently ranking.
        self.assertEqual([t["task"] for t in groups["ranking"]], [])
        self.assertEqual([t["task"] for t in groups["web"]], ["t3", "t4"])


class TestTriageCli(unittest.TestCase):
    def test_cli_single_arg_opens_the_file(self):
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "tasks.tsv"
            p.write_text(
                "task\tproduct_id\tleaf\tquery\ndefect\n"
                "t1\t9584\t\tbanane\t\n"
                "t2\t\t\tcokolino\tintent\n",
                encoding="utf-8",
            )
            r = subprocess.run(
                [sys.executable, "scripts/facts/triage.py", str(p)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("== facts (1) ==", r.stdout)
            self.assertIn("t1", r.stdout)
            self.assertIn("== intent (1) ==", r.stdout)

    def test_override_invalid_leaf_is_skipped(self):
        # Luna PR #617: a typo or invalid category must not publish a product
        # under a nonexistent leaf.
        import tempfile
        from pathlib import Path

        td = tempfile.mkdtemp()
        p = Path(td) / "facts_overrides.tsv"
        p.write_text(
            "product_id\tleaf\tsource\tnote\n"
            "9584\tvoce.banane\thuman\tvalid\n"
            "1234\tvoce.bananaa\thuman\ttypo\n",
            encoding="utf-8",
        )
        self.assertEqual(_read_overrides(p), {9584: "voce.banane"})

    def test_wrong_leaf_routes_to_facts(self):
        # Luna PR #617 round 3: a known product with an explicitly wrong leaf
        # is a facts defect, not presentation.
        tasks = [
            {
                "task": "t1",
                "product_id": "5",
                "leaf": "meso.piletina",
                "expected_leaf": "voce.banane",
                "query": "banane",
            },
            {
                "task": "t2",
                "product_id": "6",
                "leaf": "voce.banane",
                "expected_leaf": "voce.banane",
                "query": "banane",
            },
        ]
        groups = triage(tasks)
        self.assertEqual([t["task"] for t in groups["facts"]], ["t1"])
        self.assertEqual([t["task"] for t in groups["web"]], ["t2"])
