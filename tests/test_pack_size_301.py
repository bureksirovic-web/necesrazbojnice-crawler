"""Case-format pack sizes on piece goods — crawler #301.

Live scanner shape: "PAMPERS 600*4 G" (unit kom, Metro case format, no
quantity) yielded an empty name pack — the piece-goods branch of
``_name_pack`` only tried ``_named_piece_multipack`` (x/× separators
only, and its measured-suffix guard rejects "…4 G" anyway), while the
``_NAME_CASE_RE`` case-format loop sat in the ``else:`` (non-piece
only). The row fell to the sales-unit fallback → base_quantity 1, and
the projection divided the FULL case price by 1: €24.00 published as
24.00/kom instead of 10.00/kg over 2.4 kg (the live studenac €6.00
case already shows as 6.00/kg).

Fix per the issue's lane plan: hoist the ``_NAME_CASE_RE`` branch out
of the ``else:`` so piece goods run it too (same plausibility bounds;
the regex requires a known unit alias, so unknown letters stay
fail-closed).

Controls: a plain single pack and an NxM multipack that works today
must stay unchanged. No database, no network, no clock.
"""

from __future__ import annotations

from decimal import Decimal

from service.pack_size import QuantityFamily, canonicalise_pack


def test_pampers_case_600x4g_metro_reads_wholesale_case() -> None:
    pack = canonicalise_pack(
        "PAMPERS 600*4 G",
        None,
        "kom",
        chain_code="metro",
        unit_price_missing_or_fallback=True,
    )
    assert pack.family == QuantityFamily.MASS
    assert pack.pack_count == 600
    assert pack.inner_quantity == Decimal("0.004")
    assert pack.size == Decimal("2.4")
    assert pack.size is not None  # narrow Decimal | None for the division below
    assert pack.wholesale_case is True
    # projection: the full case price €24.00 over 2.4 kg
    assert Decimal("24.00") / pack.size == Decimal("10.00")


def test_control_piece_multipack_unchanged() -> None:
    # "3x20kom" already works via _named_piece_multipack: must not move.
    pack = canonicalise_pack("PAMPERS 3x20kom", None, "kom", chain_code="metro")
    assert pack.family == QuantityFamily.PIECE
    assert pack.pack_count == 3
    assert pack.inner_quantity == Decimal(20)
    assert pack.size == Decimal(60)


def test_control_plain_single_pack_unchanged() -> None:
    # A count-only single pack keeps the sales-unit fallback (base 1).
    pack = canonicalise_pack("MARAMICE 1", None, "kom", chain_code="metro")
    assert pack.family == QuantityFamily.PIECE
    assert pack.inner_quantity == Decimal(1)
    assert pack.size == Decimal(1)
