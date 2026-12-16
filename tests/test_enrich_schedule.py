"""cr#634 (ENRICH-WEB 6b): timer slots, window, exclusions.

Proving command: uv run --no-sync pytest --noconftest -q tests/test_enrich_schedule.py
"""

from __future__ import annotations

from datetime import datetime

from scripts.enrich.schedule import (
    admit_time,
    in_slot_exclusion,
    load_schedule,
    read_timer_calendars,
)


def test_timer_with_dropin(tmp_path):
    unit = tmp_path / "cjena-crawl.timer"
    unit.write_text("[Timer]\nOnCalendar=*-*-* 03:00:00\n")
    dropin = tmp_path / "cjena-crawl.timer.d"
    dropin.mkdir()
    (dropin / "extra.conf").write_text("[Timer]\nOnCalendar=Mon *-*-* 05:30:00\n")
    cal = read_timer_calendars(unit)
    assert cal == ["*-*-* 03:00:00", "Mon *-*-* 05:30:00"]


def test_missing_timer_denies(tmp_path):
    sched = load_schedule(
        tmp_path / "nope.timer", calendar_eval=lambda e: [datetime(2026, 12, 16, 3, 0)]
    )
    assert not sched.ok()
    assert "missing" in sched.reason


def test_no_ongalendar_denies(tmp_path):
    unit = tmp_path / "cjena-crawl.timer"
    unit.write_text("[Timer]\nOnUnitActiveSec=1h\n")
    sched = load_schedule(unit, calendar_eval=lambda e: [])
    assert not sched.ok()
    assert "OnCalendar" in sched.reason


def test_unresolvable_calendar_denies(tmp_path):
    unit = tmp_path / "cjena-crawl.timer"
    unit.write_text("[Timer]\nOnCalendar=bogus\n")

    def boom(expr):
        raise RuntimeError("nope")

    sched = load_schedule(unit, calendar_eval=boom)
    assert not sched.ok()
    assert "unresolvable" in sched.reason


def test_window_bounds():
    slots = [datetime(2026, 12, 16, 3, 0)]
    assert admit_time(datetime(2026, 12, 16, 0, 0), slots).ok()
    assert admit_time(datetime(2026, 12, 16, 5, 59, 59), slots).ok()
    assert not admit_time(datetime(2026, 12, 16, 6, 0), slots).ok()
    assert not admit_time(datetime(2026, 12, 16, 23, 30), slots).ok()


def test_slot_exclusion_endpoints():
    slot = datetime(2026, 12, 16, 3, 0)
    slots = [slot]
    # Both ±30-minute endpoints are excluded.
    assert in_slot_exclusion(datetime(2026, 12, 16, 2, 30), slots)
    assert in_slot_exclusion(datetime(2026, 12, 16, 3, 30), slots)
    assert in_slot_exclusion(datetime(2026, 12, 16, 3, 0), slots)
    assert not in_slot_exclusion(datetime(2026, 12, 16, 2, 29), slots)
    assert not in_slot_exclusion(datetime(2026, 12, 16, 3, 31), slots)


def test_exclusion_spanning_midnight_neighbours():
    # A slot at 23:50 the previous evening excludes 00:10 today.
    slots = [datetime(2026, 12, 15, 23, 50)]
    assert in_slot_exclusion(datetime(2026, 12, 16, 0, 10), slots)
    assert not in_slot_exclusion(datetime(2026, 12, 16, 0, 21), slots)


def test_admit_time_reports_slot_reason():
    slots = [datetime(2026, 12, 16, 3, 0)]
    sched = admit_time(datetime(2026, 12, 16, 3, 5), slots)
    assert not sched.ok()
    assert "slot" in sched.reason
