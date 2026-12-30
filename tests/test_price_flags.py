"""Unit tests for service.price_flags — cjena-hr issue #104, Phase 2 P1.

All fixtures are SYNTHETIC multi-date histories: the live database held a
single price_date (2026-12-06, measured 2026-12-07) when these tests were
written, so every multi-day scenario here is synthetic by necessity and is
labelled as such in the report. The tests are pure — no database, no
network, no clock — and must pass without any infrastructure.

Falsification (issue #104 AC2): with the classification logic replaced by
a stub that always answers GENUINE, the not-genuine and insufficient
tests below fail; with the real logic they all pass. Both runs are
recorded in evidence/price-flags/.
"""

import dataclasses
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from service.price_flags import (
    MIN_HISTORY_DATES,
    FlagResult,
    HistoryRow,
    PriceRow,
    Verdict,
    classify_akcija,
)

# Synthetic multi-date history for one chain product: a real promo week
# (3.99 on 2026-11-30) inside an otherwise 4.99 price. INVENTED DATA —
# the live DB has one date only; this fixture stands in for the 30-day
# history the crawl timers (#21) will accumulate.
HIST4 = (
    HistoryRow(price_date=date(2026, 11, 20), price=Decimal("4.99")),
    HistoryRow(price_date=date(2026, 11, 25), price=Decimal("4.99")),
    HistoryRow(price_date=date(2026, 11, 30), price=Decimal("3.99")),
    HistoryRow(price_date=date(2026, 12, 5), price=Decimal("4.99")),
)
ROW_DATE = date(2026, 12, 6)


def test_genuine_below_every_reference():
    """A sale strictly below the chain 30-day lowest AND our history is genuine."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
        best_price_30=Decimal("3.99"),
    )
    result = classify_akcija(row, HIST4)
    assert result.verdict is Verdict.GENUINE
    assert result.current_price == Decimal("2.99")
    assert result.best_price_30 == Decimal("3.99")
    assert result.history_min == Decimal("3.99")
    assert result.history_days == 4
    assert result.reference_min == Decimal("3.99")
    assert result.reference == "best_price_30"


def test_not_genuine_when_special_at_or_above_best_price_30():
    """The chain's own published 30-day lowest is below the 'akcija' price."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("4.49"),
        best_price_30=Decimal("3.99"),
    )
    result = classify_akcija(row, HIST4)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "best_price_30"
    assert result.reference_min == Decimal("3.99")
    assert "4.49" in result.reason and "3.99" in result.reason


def test_not_genuine_when_history_proves_a_lower_day():
    """best_price_30 says 4.99, but our history saw 3.99 — the 'akcija' is not below it."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("4.49"),
        best_price_30=Decimal("4.99"),
    )
    result = classify_akcija(row, HIST4)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("3.99")


def test_tie_with_best_price_30_is_not_genuine():
    """A 'sale' that only equals the chain's 30-day lowest adds no discount."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("3.99"),
        best_price_30=Decimal("3.99"),
    )
    result = classify_akcija(row, HIST4)
    assert result.verdict is Verdict.NOT_GENUINE
    assert "not below" in result.reason


def test_tie_with_history_min_is_not_genuine():
    """Equal to our own observed lowest is not a discount either."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("3.99"),
        best_price_30=Decimal("4.99"),
    )
    result = classify_akcija(row, HIST4)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "history_min"


def test_not_genuine_when_special_above_regular_needs_no_history():
    """In-row positive evidence: a sale price strictly ABOVE the regular
    price is fake whatever the history."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("2.49"),
        special_price=Decimal("2.59"),
    )
    result = classify_akcija(row, ())
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "regular_price"
    assert "regular price" in result.reason


def test_equal_special_and_regular_is_neutral_not_fake():
    """Issue #37: regular == special is the normal shape of a sale row (the
    chain publishes the current price in the regular-price field), so with
    no other evidence the verdict is the neutral NO_DISCOUNT — never an
    accusation. Mirrors the measured live shape (konzum 'Akcijska prodaja',
    regular == special == 2.59, 4,624 rows; petrol same pattern, 261 rows —
    measured 2026-12-07)."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("2.59"),
        special_price=Decimal("2.59"),
    )
    result = classify_akcija(row, ())
    assert result.verdict is Verdict.NO_DISCOUNT
    assert result.verdict is not Verdict.NOT_GENUINE
    assert result.reference is None
    assert "equals the row's own regular price" in result.reason


def test_equal_special_and_regular_with_lower_history_is_not_genuine():
    """Positive evidence: own history shows a day strictly below the claimed
    price, so the discount claim is fake even though regular == special."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("4.99"),
    )
    # HIST4 contains 3.99 on 2026-11-30 inside the window.
    result = classify_akcija(row, HIST4)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("3.99")


def test_equal_special_and_regular_with_best_price_30_below_is_not_genuine():
    """Positive evidence: the chain's own 30-day lowest is below the claimed
    price, so the 'sale' never was one."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("4.99"),
        best_price_30=Decimal("3.99"),
    )
    result = classify_akcija(row, ())
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "best_price_30"
    assert result.reference_min == Decimal("3.99")


def test_genuine_when_history_shows_a_real_drop():
    """A sale below the regular price AND below every observed earlier day
    is a genuine discount — history alone can carry the verdict."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
    )
    result = classify_akcija(row, HIST4)
    assert result.verdict is Verdict.GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("3.99")


def test_insufficient_when_no_best_and_thin_history():
    """No best_price_30 and a single earlier day: nothing proves the claim."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
    )
    result = classify_akcija(row, (HIST4[-1],))
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.history_days == 1
    assert "best_price_30 missing" in result.reason


def test_insufficient_when_no_best_and_no_history_even_with_regular():
    """regular_price alone never establishes sufficiency (AC: honest depth).

    With one date and no chain-published lowest, a today-only comparison
    must be labelled insufficient-history, not genuine.
    """
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
    )
    result = classify_akcija(row, ())
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.history_days == 0


def test_insufficient_when_special_price_missing():
    row = PriceRow(price_date=ROW_DATE, regular_price=Decimal("4.99"))
    result = classify_akcija(row, HIST4)
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert "no usable special" in result.reason


def test_best_price_30_alone_is_sufficient():
    """The chain-published 30-day lowest is a reference on its own."""
    genuine = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
        best_price_30=Decimal("3.99"),
    )
    assert classify_akcija(genuine, ()).verdict is Verdict.GENUINE
    fake = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("4.49"),
        best_price_30=Decimal("3.99"),
    )
    assert classify_akcija(fake, ()).verdict is Verdict.NOT_GENUINE


def test_same_day_history_rows_are_excluded():
    """A history row dated the checked day is the same observation, not a reference.

    Including it would compare the price with itself (tie -> not genuine).
    """
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
        best_price_30=Decimal("3.99"),
    )
    history = (
        HistoryRow(price_date=ROW_DATE, price=Decimal("2.99")),  # same day, same price
        HistoryRow(price_date=date(2026, 12, 4), price=Decimal("4.99")),
        HistoryRow(price_date=date(2026, 12, 5), price=Decimal("4.99")),
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.GENUINE
    assert result.history_min == Decimal("4.99")
    assert result.history_days == 2


def test_non_positive_prices_are_treated_as_missing():
    """0 / negative published prices are garbage, not discounts."""
    zero_best = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
        best_price_30=Decimal("0"),
    )
    result = classify_akcija(zero_best, (HIST4[-1],))
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.best_price_30 is None

    zero_special = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("0"),
        best_price_30=Decimal("3.99"),
    )
    assert classify_akcija(zero_special, HIST4).verdict is Verdict.INSUFFICIENT_HISTORY

    negative_regular = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("-1"),
        special_price=Decimal("2.99"),
        best_price_30=Decimal("3.99"),
    )
    assert classify_akcija(negative_regular, HIST4).verdict is Verdict.GENUINE
    assert classify_akcija(negative_regular, HIST4).regular_price is None


def test_explicit_best_price_30_overrides_the_row():
    """A chain-level figure passed explicitly wins over the row's snapshot."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
        best_price_30=Decimal("2.59"),  # row snapshot would say not genuine
    )
    result = classify_akcija(row, HIST4, best_price_30=Decimal("3.99"))
    assert result.verdict is Verdict.GENUINE
    assert result.best_price_30 == Decimal("3.99")
    # ...and with no override the row's own value is used.
    assert classify_akcija(row, HIST4).verdict is Verdict.NOT_GENUINE


def test_min_history_dates_gate_is_configurable():
    """The depth knob works: 2 days pass at min=2, fail at min=3, pass at min=0."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
    )
    two_days = (
        HistoryRow(price_date=date(2026, 12, 4), price=Decimal("4.99")),
        HistoryRow(price_date=date(2026, 12, 5), price=Decimal("4.99")),
    )
    assert classify_akcija(row, two_days).verdict is Verdict.GENUINE
    assert (
        classify_akcija(row, two_days, min_history_dates=3).verdict
        is Verdict.INSUFFICIENT_HISTORY
    )
    assert (
        classify_akcija(row, two_days, min_history_dates=0).verdict is Verdict.GENUINE
    )


def test_default_min_history_dates_is_two():
    assert MIN_HISTORY_DATES == 2


def test_purity_same_inputs_give_same_output_and_inputs_stay_intact():
    """Pure: repeatable, and the history sequence is not mutated or consumed."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
        best_price_30=Decimal("3.99"),
    )
    history = list(HIST4)
    before = list(history)
    first = classify_akcija(row, history)
    second = classify_akcija(row, history)
    assert first == second
    assert history == before
    assert len(history) == 4
    # Any sequence type works the same.
    assert classify_akcija(row, tuple(history)) == first


def test_numbers_and_explain_show_the_numbers():
    """AC1: the verdict ships with the numbers, machine- and human-readable."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
        best_price_30=Decimal("3.99"),
    )
    result = classify_akcija(row, HIST4)
    numbers = result.numbers()
    assert set(numbers) == {
        "verdict",
        "current_price",
        "best_price_30",
        "regular_price",
        "history_min",
        "history_days",
        "reference_min",
        "reference",
        "reason",
    }
    assert numbers["verdict"] == "genuine"
    assert numbers["current_price"] == Decimal("2.99")
    assert numbers["history_days"] == 4
    explained = result.explain()
    assert explained.startswith("genuine")
    assert "2.99" in explained and "3.99" in explained


def test_verdict_wording_matches_the_issue():
    """The verdicts carry the issue's exact labels."""
    assert Verdict.GENUINE.value == "genuine"
    assert Verdict.NOT_GENUINE.value == "not-genuine"
    assert Verdict.NO_DISCOUNT.value == "no-discount"
    assert Verdict.INSUFFICIENT_HISTORY.value == "insufficient-history"


def test_all_verdicts_reachable_from_one_fixture_story():
    """The same synthetic story yields every verdict — AC2 in one place."""
    base = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        best_price_30=Decimal("3.99"),
    )
    genuine = classify_akcija(
        dataclasses.replace(base, special_price=Decimal("2.99")), HIST4
    )
    fake = classify_akcija(
        dataclasses.replace(base, special_price=Decimal("4.49")), HIST4
    )
    thin = classify_akcija(
        PriceRow(
            price_date=ROW_DATE,
            regular_price=Decimal("4.99"),
            special_price=Decimal("2.99"),
        ),
        (HIST4[-1],),
    )
    neutral = classify_akcija(
        PriceRow(
            price_date=ROW_DATE,
            regular_price=Decimal("4.99"),
            special_price=Decimal("4.99"),
        ),
        (),
    )
    assert genuine.verdict is Verdict.GENUINE
    assert fake.verdict is Verdict.NOT_GENUINE
    assert neutral.verdict is Verdict.NO_DISCOUNT
    assert thin.verdict is Verdict.INSUFFICIENT_HISTORY


@pytest.mark.parametrize(
    ("special", "expected"),
    [
        (Decimal("2.99"), Verdict.GENUINE),
        (Decimal("3.98"), Verdict.GENUINE),
        (Decimal("3.99"), Verdict.NOT_GENUINE),  # tie
        (Decimal("4.49"), Verdict.NOT_GENUINE),
        (Decimal("4.99"), Verdict.NOT_GENUINE),  # == regular
        (Decimal("5.50"), Verdict.NOT_GENUINE),  # above regular
    ],
)
def test_boundary_sweep_special_price(special, expected):
    """Boundary sweep around the references: strict-below is the only genuine case."""
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=special,
        best_price_30=Decimal("3.99"),
    )
    assert classify_akcija(row, HIST4).verdict is expected


def test_future_dated_history_rows_are_excluded():
    """Rows dated AFTER the checked day are the future, not a reference.

    A full product timeline handed to ``history`` can contain observations
    later than ``row.price_date``; they must not count toward the depth gate
    (history_days) nor lower history_min. Here the only history rows are
    future-dated, so with no best_price_30 the verdict must be
    insufficient-history — not a reference-based verdict driven by future
    prices.
    """
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
    )
    history = (
        HistoryRow(price_date=date(2026, 12, 7), price=Decimal("0.99")),
        HistoryRow(price_date=date(2026, 12, 8), price=Decimal("0.99")),
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.history_days == 0
    assert result.history_min is None


def test_future_row_cannot_lower_history_min_or_pass_depth_gate():
    """One earlier day + a cheap future day: the future day is ignored.

    Without the strictly-before filter, history_days would be 2 (passing the
    depth gate) and history_min 0.99 (a future price), flipping the verdict to
    not-genuine. With the filter: only 1 earlier day -> insufficient-history.
    """
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
    )
    history = (
        HistoryRow(price_date=date(2026, 12, 5), price=Decimal("5.00")),
        HistoryRow(price_date=date(2026, 12, 9), price=Decimal("0.99")),  # future
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.history_days == 1
    assert result.history_min == Decimal("5.00")


def test_history_outside_30_day_window_is_not_a_reference():
    """A stale cheap price 60 days ago must not become history_min.

    The 30-day floor semantics (best_price_30) require the fallback
    history window to be limited to the preceding 30 days. Here the only
    cheap row is 60 days old; within the window the floor is 3.99. The
    verdict must be genuine (2.99 below the 30-day floor 3.99), not
    not-genuine driven by the stale 0.99.
    """
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
    )
    history = (
        HistoryRow(price_date=date(2026, 10, 7), price=Decimal("0.99")),  # 60 days old
        HistoryRow(price_date=date(2026, 12, 5), price=Decimal("3.99")),  # in window
        HistoryRow(price_date=date(2026, 12, 4), price=Decimal("4.99")),  # in window
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.GENUINE
    assert result.reference == "history_min"
    assert result.history_min == Decimal("3.99")
    assert result.history_days == 2


def test_stale_history_alone_does_not_pass_depth_gate():
    """Only stale rows: no usable history in the 30-day window at all.

    Without the window limit these two rows would pass the depth gate
    (2 distinct earlier days) and drive history_min to 0.99; with it,
    history is empty inside the window -> insufficient-history.
    """
    row = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("2.99"),
    )
    history = (
        HistoryRow(price_date=date(2026, 9, 1), price=Decimal("0.99")),
        HistoryRow(price_date=date(2026, 10, 1), price=Decimal("1.99")),
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.history_days == 0
    assert result.history_min is None


def test_result_is_a_frozen_flagresult():
    row = PriceRow(price_date=ROW_DATE, special_price=Decimal("2.99"))
    result = classify_akcija(row, HIST4)
    assert isinstance(result, FlagResult)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.verdict = Verdict.GENUINE  # ty: ignore[invalid-assignment]


def _history_run(start, count, price):
    return tuple(
        HistoryRow(price_date=start + timedelta(days=offset), price=price)
        for offset in range(count)
    )


def test_running_sale_first_day_is_genuine():
    row = PriceRow(
        price_date=date(2026, 12, 21),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )
    history = _history_run(date(2026, 12, 1), 20, Decimal("2.39"))
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("2.39")
    assert result.history_min == Decimal("2.39")
    assert result.history_days == 20


def test_running_sale_tenth_day_ignores_its_own_days():
    row = PriceRow(
        price_date=date(2026, 12, 11),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )
    history = _history_run(date(2026, 11, 12), 20, Decimal("2.39")) + _history_run(
        date(2026, 12, 2), 9, Decimal("1.95")
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("2.39")
    assert result.history_min == Decimal("2.39")
    assert result.history_days == 20


def test_running_sale_tenth_day_regular_equals_sale_is_genuine():
    row = PriceRow(
        price_date=date(2026, 12, 11),
        regular_price=Decimal("1.95"),
        special_price=Decimal("1.95"),
    )
    history = _history_run(date(2026, 11, 12), 20, Decimal("2.39")) + _history_run(
        date(2026, 12, 2), 9, Decimal("1.95")
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("2.39")
    assert result.history_min == Decimal("2.39")
    assert result.history_days == 20


def test_running_sale_gap_inside_sale_does_not_end_it():
    row = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )
    history = _history_run(date(2026, 11, 12), 20, Decimal("2.39")) + (
        HistoryRow(price_date=date(2026, 12, 2), price=Decimal("1.95")),
        HistoryRow(price_date=date(2026, 12, 3), price=Decimal("1.95")),
        HistoryRow(price_date=date(2026, 12, 5), price=Decimal("1.95")),
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("2.39")
    assert result.history_min == Decimal("2.39")
    assert result.history_days == 20


def test_running_sale_after_price_raise_is_not_genuine():
    row = PriceRow(
        price_date=date(2026, 12, 3),
        regular_price=Decimal("5.00"),
        special_price=Decimal("3.50"),
    )
    history = (
        _history_run(date(2026, 11, 6), 20, Decimal("3.00"))
        + _history_run(date(2026, 11, 26), 5, Decimal("5.00"))
        + _history_run(date(2026, 12, 1), 2, Decimal("3.50"))
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("3.00")
    assert result.history_min == Decimal("3.00")
    assert result.history_days == 25


def test_running_sale_second_sale_with_earlier_sale_is_not_genuine():
    row = PriceRow(
        price_date=date(2026, 12, 4),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )
    history = (
        _history_run(date(2026, 11, 21), 5, Decimal("1.95"))
        + _history_run(date(2026, 11, 26), 5, Decimal("2.39"))
        + _history_run(date(2026, 12, 1), 3, Decimal("1.95"))
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("1.95")
    assert result.history_min == Decimal("1.95")
    assert result.history_days == 10


def test_running_sale_filling_all_history_has_no_counting_history():
    history = _history_run(date(2026, 11, 24), 12, Decimal("1.95"))
    higher = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )
    result = classify_akcija(higher, history)
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.history_min is None
    assert result.history_days == 0
    equal = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("1.95"),
        special_price=Decimal("1.95"),
    )
    result = classify_akcija(equal, history)
    assert result.verdict is Verdict.NO_DISCOUNT
    assert result.history_min is None
    assert result.history_days == 0


def test_running_sale_unchanged_30_days_is_no_discount_29_is_insufficient():
    row = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )
    result = classify_akcija(row, _history_run(date(2026, 11, 6), 30, Decimal("1.95")))
    assert result.verdict is Verdict.NO_DISCOUNT
    assert result.reference is None
    assert result.reference_min is None
    assert "1.95" in result.reason
    assert "30" in result.reason
    assert result.history_min is None
    assert result.history_days == 0
    result = classify_akcija(row, _history_run(date(2026, 11, 7), 29, Decimal("1.95")))
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.history_min is None
    assert result.history_days == 0


def test_running_sale_published_low_equal_to_sale_price_is_no_reference():
    alone = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
        best_price_30=Decimal("1.95"),
    )
    result = classify_akcija(alone, ())
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.best_price_30 == Decimal("1.95")
    assert result.reference is None
    assert result.reference_min is None
    row = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
        best_price_30=Decimal("1.95"),
    )
    result = classify_akcija(row, _history_run(date(2026, 11, 16), 20, Decimal("2.39")))
    assert result.verdict is Verdict.GENUINE
    assert result.best_price_30 == Decimal("1.95")
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("2.39")
    assert result.history_min == Decimal("2.39")
    assert result.history_days == 20
    history = _history_run(date(2026, 11, 12), 19, Decimal("2.39")) + (
        HistoryRow(price_date=date(2026, 12, 1), price=Decimal("1.50")),
    )
    row = PriceRow(
        price_date=date(2026, 12, 2),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
        best_price_30=Decimal("1.95"),
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.best_price_30 == Decimal("1.95")
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("1.50")
    assert result.history_min == Decimal("1.50")
    assert result.history_days == 20


def test_running_sale_published_low_below_sale_and_above_with_equal_regular():
    below = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
        best_price_30=Decimal("1.50"),
    )
    result = classify_akcija(below, ())
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "best_price_30"
    assert result.reference_min == Decimal("1.50")
    history = (
        HistoryRow(price_date=date(2026, 12, 4), price=Decimal("2.39")),
        HistoryRow(price_date=date(2026, 12, 5), price=Decimal("2.39")),
    )
    result = classify_akcija(below, history)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "best_price_30"
    assert result.reference_min == Decimal("1.50")
    above = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("1.95"),
        special_price=Decimal("1.95"),
        best_price_30=Decimal("2.39"),
    )
    result = classify_akcija(above, ())
    assert result.verdict is Verdict.NO_DISCOUNT
    assert result.reference == "best_price_30"
    assert result.reference_min == Decimal("2.39")


def test_running_sale_same_day_rows_count_as_the_lowest_day_price():
    row = PriceRow(
        price_date=date(2026, 12, 4),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )
    history = _history_run(date(2026, 11, 12), 20, Decimal("2.39")) + (
        HistoryRow(price_date=date(2026, 12, 2), price=Decimal("2.39")),
        HistoryRow(price_date=date(2026, 12, 2), price=Decimal("1.95")),
        HistoryRow(price_date=date(2026, 12, 3), price=Decimal("1.95")),
    )
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("2.39")
    assert result.history_min == Decimal("2.39")
    assert result.history_days == 20


def test_running_sale_one_lower_day_before_sale_is_insufficient():
    row = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )
    history = (HistoryRow(price_date=date(2026, 12, 5), price=Decimal("1.50")),)
    result = classify_akcija(row, history)
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.history_min == Decimal("1.50")
    assert result.history_days == 1


def test_running_sale_prefilter_before_row_date_discards_decisive_day():
    """Prefiltering to 30 days before the row's date is unsafe: the counting
    window is anchored at the sale's start, so it can drop decisive days.

    Sale at 1.95 on 2026-12-11, begun 2026-12-02: 1.50 on 2026-11-05 and
    2.39 from 2026-11-06 through 2026-12-01. Full history is not-genuine
    (the 1.50 day counts); prefiltering to 2026-11-11 (30 days before
    the row) removes that day and flips the verdict to genuine. The
    docstrings must say so instead of promising prefiltering is safe."""
    row = PriceRow(
        price_date=date(2026, 12, 11),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )
    full = (
        (HistoryRow(price_date=date(2026, 11, 5), price=Decimal("1.50")),)
        + _history_run(date(2026, 11, 6), 26, Decimal("2.39"))
        + _history_run(date(2026, 12, 2), 9, Decimal("1.95"))
    )
    result = classify_akcija(row, full)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("1.50")
    assert result.history_min == Decimal("1.50")
    assert result.history_days == 27
    prefiltered = tuple(h for h in full if h.price_date >= date(2026, 11, 11))
    assert all(h.price_date >= date(2026, 11, 11) for h in prefiltered)
    result = classify_akcija(row, prefiltered)
    assert result.verdict is Verdict.GENUINE
    assert result.history_min == Decimal("2.39")
    assert result.history_days == 21
    doc = classify_akcija.__doc__ or ""
    assert "prefiltering" in doc and "is unsafe" in doc
    assert "prefiltered window are safe" not in doc
    assert "idempotent" not in doc
    source = (Path(__file__).parents[1] / "service" / "price_flags.py").read_text()
    assert "prefiltered window are safe" not in source
    assert "idempotent" not in source
    # One warning in the HISTORY_WINDOW_DAYS docstring and one in the
    # classify_akcija docstring.
    assert source.count("is unsafe") >= 2


def test_running_sale_insufficient_reason_missing_best_price_30():
    row = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
        best_price_30=None,
    )
    result = classify_akcija(row, ())
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.best_price_30 is None
    assert result.history_days == 0
    assert "best_price_30 missing" in result.reason


def test_running_sale_insufficient_reason_best_price_30_equal_to_sale():
    row = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
        best_price_30=Decimal("1.95"),
    )
    result = classify_akcija(row, ())
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert result.best_price_30 == Decimal("1.95")
    assert result.history_days == 0
    assert "best_price_30 missing" not in result.reason
    assert "equals the akcija price 1.95" in result.reason
    assert "proves nothing about the time before the sale" in result.reason


def _long_sale_history(lower_days=None):
    # Synthetic: sale at 1.95 from 2026-11-21 (29 days before the row on
    # 2026-12-20); the 30 days before the sale start (2026-10-22..2026-11-20)
    # at 2.39, except any day named in lower_days.
    lower_days = lower_days or {}
    window = tuple(
        HistoryRow(
            price_date=date(2026, 10, 22) + timedelta(days=offset),
            price=lower_days.get(
                date(2026, 10, 22) + timedelta(days=offset), Decimal("2.39")
            ),
        )
        for offset in range(30)
    )
    return window + _history_run(date(2026, 11, 21), 29, Decimal("1.95"))


def _long_sale_row():
    return PriceRow(
        price_date=date(2026, 12, 20),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
    )


def test_history_from_cutting_two_window_days_hides_lower_price():
    # (a) 60 days read before an offer 3 days old: history_from is
    # 2026-10-24, two days into the window before the sale. The only lower
    # prices (1.50) sit in the two unread days.
    full = _long_sale_history(
        {date(2026, 10, 22): Decimal("1.50"), date(2026, 10, 23): Decimal("1.50")}
    )
    truncated = tuple(h for h in full if h.price_date >= date(2026, 10, 24))
    result = classify_akcija(
        _long_sale_row(), truncated, history_from=date(2026, 10, 24)
    )
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert "too long ago" in result.reason
    result = classify_akcija(_long_sale_row(), full, history_from=None)
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference_min == Decimal("1.50")


def test_history_from_everything_read_without_lower_price_is_genuine():
    # (b) Same sale, everything read, no lower price in the window.
    result = classify_akcija(_long_sale_row(), _long_sale_history(), history_from=None)
    assert result.verdict is Verdict.GENUINE
    assert result.history_min == Decimal("2.39")
    assert result.history_days == 30


def test_history_from_incomplete_window_lower_price_visible_is_not_genuine():
    # (c) Incomplete window, but a lower price in the visible part refutes.
    history = _long_sale_history({date(2026, 11, 10): Decimal("1.50")})
    truncated = tuple(h for h in history if h.price_date >= date(2026, 10, 24))
    result = classify_akcija(
        _long_sale_row(), truncated, history_from=date(2026, 10, 24)
    )
    assert result.verdict is Verdict.NOT_GENUINE
    assert result.reference == "history_min"
    assert result.reference_min == Decimal("1.50")


def test_history_from_sale_at_current_price_on_every_day_read():
    # (d) Every day read is at the sale price: the sale may be older than
    # the first day read, so even a published low above it cannot prove
    # the drop.
    row = PriceRow(
        price_date=date(2026, 12, 6),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
        best_price_30=Decimal("2.39"),
    )
    history = _history_run(date(2026, 11, 26), 10, Decimal("1.95"))
    result = classify_akcija(row, history, history_from=date(2026, 11, 26))
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    assert "too long ago" in result.reason


def test_oldest_price_read_is_the_sale_price_although_the_window_was_read():
    # Our own record may begin in the middle of a sale: read far back enough,
    # but the oldest price found is already the sale price. Its start is
    # unknown, so a published low above it does not prove the drop.
    row = PriceRow(
        price_date=date(2026, 12, 20),
        regular_price=Decimal("2.39"),
        special_price=Decimal("1.95"),
        best_price_30=Decimal("2.39"),
    )
    history = _history_run(date(2026, 12, 6), 14, Decimal("1.95"))
    result = classify_akcija(row, history, history_from=date(2026, 9, 7))
    assert result.verdict is Verdict.INSUFFICIENT_HISTORY
    # One earlier day at another price dates the start: the window counts.
    dated = (HistoryRow(price_date=date(2026, 12, 5), price=Decimal("2.39")), *history)
    result = classify_akcija(row, dated, history_from=date(2026, 9, 7))
    assert result.verdict is Verdict.GENUINE


def test_history_from_none_matches_omitted():
    # (e) Explicit None is the old behaviour.
    row = _long_sale_row()
    assert classify_akcija(
        row, _long_sale_history(), history_from=None
    ) == classify_akcija(row, _long_sale_history())
    fake = PriceRow(
        price_date=ROW_DATE,
        regular_price=Decimal("4.99"),
        special_price=Decimal("4.49"),
        best_price_30=Decimal("3.99"),
    )
    assert (
        classify_akcija(fake, HIST4, history_from=None).verdict is Verdict.NOT_GENUINE
    )
