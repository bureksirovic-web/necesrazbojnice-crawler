"""
GROCERY-2 (crawler#577) pack slice: service/pack_facts.py is the single
pack-calculation entry point the product_facts importer calls once per
product. It delegates 100% to service/pack_size.py (canonicalise_pack);
no pack maths lives here.
"""

from decimal import Decimal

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
    facts = compute_pack_facts("Čokolino 1 KG")
    assert isinstance(facts, PackFacts)
    # frozen: the importer writes it once, nothing mutates it later
    try:
        facts.pack_qty = Decimal(2)
    except Exception:
        pass
    else:
        raise AssertionError("PackFacts must be frozen")
