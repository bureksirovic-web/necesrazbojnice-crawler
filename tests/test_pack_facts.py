"""
GROCERY-2 (crawler#577) pack slice: service/pack_facts.py is the single
pack-calculation entry point the product_facts importer calls once per
product. It delegates 100% to service/pack_size.py (canonicalise_pack);
no pack maths lives here.
"""

import csv
import os
from decimal import Decimal
from pathlib import Path

import pytest

from scripts.pack_facts import classify_offer
from service.pack_facts import PackFacts, compute_offer_pack, compute_pack_facts
from service.routers.v2 import _pack_parity_fields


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
    facts = classify_offer("Tablete za posuđa XX", None, None)
    # "XX" is not a unit alias: fail-closed, unknown stays unknown
    assert facts["confidence"] == "unknown"


def test_case_format_piece_goods_resolves_in_exporter():
    # crawler #301: the case format 80x12g on a piece-goods name now
    # resolves (80 × 12 g = 0.96 kg, matching the declared quantity)
    facts = classify_offer("Tablete za str. pr. posuđa 80x12g", "0,96", "g (1kg)")
    assert facts["confidence"] == "high"
    assert facts["pack_qty"] == Decimal("0.012")
    assert facts["pack_count"] == 80


# --- GROCERY F2 (crawler#581): differential vs the live search path + coffee ---

SNAPSHOT_DSN = "postgresql:///cjena_scratchdb_pilot_20261212?host=/var/run/postgresql"

DIFF_QUERY = """
SELECT DISTINCT ON (cp.id)
       cp.id, c.code AS chain, cp.name, cp.quantity, cp.unit,
       p.name AS product_name,
       pr.regular_price, pr.special_price, pr.unit_price
FROM chain_products cp
JOIN chains c ON c.id = cp.chain_id
LEFT JOIN products p ON p.id = cp.product_id
JOIN prices pr ON pr.chain_product_id = cp.id
ORDER BY cp.id, pr.price_date DESC, pr.regular_price ASC, pr.id
LIMIT 5000
"""


def _eff(regular, special):
    if special is not None and regular is not None and special < regular:
        return special
    return regular


def test_differential_matches_search_path_5000():
    """compute_offer_pack's base_quantity equals the search path's on 5,000 offers."""
    import asyncio

    dsn = os.environ.get("CJENA_V2_TEST_DSN") or SNAPSHOT_DSN

    async def rows():
        import asyncpg

        conn = await asyncpg.connect(dsn)
        try:
            # No chain filter: the crawler#645 stage-2 seed replaces the base
            # seed's chains (ids >= 100000, base codes deleted), so the sample
            # spans every priced listing instead of a fixed grocery scope.
            return await conn.fetch(DIFF_QUERY)
        finally:
            await conn.close()

    try:
        data = asyncio.run(rows())
    except Exception as exc:  # DB absent in this environment -> skip, never false fail
        pytest.skip(f"snapshot unavailable: {exc}")
    # Floor: the stage-2 seed DB carries ~300 priced listings (the base
    # seed's chains are replaced); the pilot DB still serves the full 5000.
    assert len(data) >= 250, len(data)
    mismatches = 0
    for r in data:
        cp = {"name": r["name"], "quantity": r["quantity"], "unit": r["unit"]}
        price_row = {
            "eff_price": _eff(r["regular_price"], r["special_price"]),
            "regular_price": r["regular_price"],
            "unit_price": r["unit_price"],
        }
        facts = compute_offer_pack(cp, price_row, r["chain"], r["product_name"])
        parity = _pack_parity_fields(
            cp,
            chain_code=r["chain"],
            price_row=price_row,
            product_name=r["product_name"],
        )
        got = None if facts.base_quantity is None else float(facts.base_quantity)
        if got != parity["base_quantity"]:
            mismatches += 1
    assert mismatches == 0, f"{mismatches}/{len(data)} base_quantity mismatches"


def test_coffee_7613287379306_is_030_kg():
    """The canonical Konzum listing of the coffee is 0.30 kg (crawler#581)."""
    # The snapshot's Konzum listing of EAN 7613287379306 (cp 116911,
    # pub 2026-12-11): regular 12.87, unit_price 42.90. The unit-price
    # evidence resolves the "16/1" name against the 0.30 kg quantity.
    facts = compute_offer_pack(
        {
            "name": "KAVA DOLCE GUS CORTADO 16/1 3PACK",
            "quantity": "0.30 kg",
            "unit": "ko",
        },
        {
            "eff_price": Decimal("12.87"),
            "regular_price": Decimal("12.87"),
            "unit_price": Decimal("42.90"),
        },
        "konzum",
        None,
    )
    assert facts.base_quantity == Decimal("0.30")
    assert facts.pack_unit == "kg"
