"""
GROCERY-2 (crawler#577) pack slice: service/pack_facts.py is the single
pack-calculation entry point the product_facts importer calls once per
product. It delegates 100% to service/pack_size.py (canonicalise_pack);
no pack maths lives here.
"""

import csv
from decimal import Decimal
from pathlib import Path

import pytest

from scripts.pack_facts import classify_offer
from service.pack_facts import PackFacts, compute_pack_facts


def test_cokolino_one_kg_is_one_kg():
    facts = compute_pack_facts("Čokolino 1 KG")
    assert facts.pack_qty == Decimal(1)
    assert facts.pack_unit == "kg"
    assert facts.pack_count == 1
    assert facts.source == "rule"


def test_gram_size_converts_to_base_kg():
    facts = compute_pack_facts("Banana 200 g")
    assert facts.pack_qty == Decimal("0.2")
    assert facts.pack_unit == "kg"


def test_named_outer_pack_counts():
    facts = compute_pack_facts("Jaffa 3/1 200 g")
    assert facts.pack_count == 3
    assert facts.pack_qty == Decimal("0.6")
    assert facts.pack_unit == "kg"


def test_explicit_quantity_and_unit_win():
    facts = compute_pack_facts("Mlijeko", quantity="1", unit="l")
    assert facts.pack_qty == Decimal(1)
    assert facts.pack_unit == "l"


def test_unknown_stays_unknown():
    facts = compute_pack_facts("")
    assert facts.pack_qty is None
    assert facts.pack_unit is None
    assert facts.confidence == "low"


def test_pack_facts_is_a_plain_record():
    import dataclasses

    facts = compute_pack_facts("Čokolino 1 KG")
    assert isinstance(facts, PackFacts)
    # frozen: the importer writes it once, nothing mutates it later
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(facts, "pack_qty", Decimal(2))


# --- GROCERY-2b (crawler#581): gold regression over the frozen snapshot ---

GOLD = Path(__file__).parent / "fixtures" / "pack-facts" / "pack-gold.tsv"


def _gold_rows():
    with GOLD.open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh, delimiter="\t"))


def test_pack_gold_200():
    rows = _gold_rows()
    assert len(rows) == 200
    keys = set()
    for r in rows:
        key = (r["chain"], r["code"])
        assert key not in keys, f"duplicate listing {key}"
        keys.add(key)
        facts = classify_offer(r["name"], r["quantity"] or None, r["unit"] or None)
        exp_qty = r["pack_qty"]
        got_qty = facts["pack_qty"]
        if exp_qty == "":
            assert got_qty is None, r
        else:
            assert got_qty is not None and got_qty == Decimal(exp_qty), (r, got_qty)
        assert (facts["pack_unit"] or "") == r["pack_unit"], r
        assert facts["pack_count"] == int(r["pack_count"]), r
        assert facts["confidence"] == r["confidence"], r
        assert facts["rule"] == r["rule"], r


def test_owner_cokolino_one_kg():
    facts = classify_offer("ČOKOLINO 1 kg", None, "kom")
    assert facts["pack_qty"] == Decimal(1)
    assert facts["pack_unit"] == "kg"
    assert facts["pack_count"] == 1
    assert facts["confidence"] == "high"


def test_owner_bundle_4x175g():
    facts = classify_offer("4×175g", None, None)
    assert facts["pack_qty"] == Decimal("0.175")
    assert facts["pack_unit"] == "kg"
    assert facts["pack_count"] == 4


def test_owner_water_6x15l():
    facts = classify_offer("6×1,5 l", None, None)
    assert facts["pack_qty"] == Decimal("1.5")
    assert facts["pack_unit"] == "l"
    assert facts["pack_count"] == 6


def test_unknown_stays_unknown_in_exporter():
    facts = classify_offer("Tablete za str. pr. posuđa 80x12g", "0,96", "g (1kg)")
    # the canonical pass cannot resolve 80x12g against the gram quantity
    assert facts["confidence"] == "unknown"
