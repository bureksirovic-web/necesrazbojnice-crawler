"""cr#634 (ENRICH-WEB 6b): admission, counts, pacing, ramp, halt, STOP.

Proving command: uv run --no-sync pytest --noconftest -q tests/test_enrich_limits.py
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from scripts.enrich.limits import BASE_CAP, AdmissionRefused, NightLedger
from scripts.enrich.schedule import Schedule


class FakeClock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def ledger(tmp_path):
    clock = FakeClock(datetime(2026, 12, 16, 2, 0, 0))
    led = NightLedger(
        tmp_path / "state",
        clock=clock,
        schedule=lambda _: Schedule(True, "ok"),
    )
    yield led, clock
    led.close()


def test_cap_900_allowed_901_refused(ledger):
    led, clock = ledger
    for i in range(BASE_CAP):
        clock.advance(seconds=1)
        led.admit("konzum.hr", "page", f"https://konzum.hr/p/{i}")
    clock.advance(seconds=1)
    with pytest.raises(AdmissionRefused, match="cap reached"):
        led.admit("konzum.hr", "page", "https://konzum.hr/p/901")
    clock.advance(seconds=2)
    with pytest.raises(AdmissionRefused, match="cap reached"):
        led.admit("konzum.hr", "image", "https://konzum.hr/i/901")


def test_count_survives_restart(ledger, tmp_path):
    led, clock = ledger
    for i in range(10):
        clock.advance(seconds=1)
        led.admit("konzum.hr", "page", f"https://konzum.hr/p/{i}")
    led.close()
    clock.advance(seconds=2)
    led2 = NightLedger(
        tmp_path / "state", clock=clock, schedule=lambda _: Schedule(True, "ok")
    )
    row = led2._host_row("konzum.hr", "2026-12-16")
    assert row is not None
    assert row["reserved"] == 10
    led2.close()


def test_mixed_kinds_all_count(ledger):
    led, clock = ledger
    for kind in ("robots", "page", "image", "page", "robots"):
        clock.advance(seconds=1)
        led.admit("tommy.hr", kind, f"https://tommy.hr/{kind}")
    row = led._host_row("tommy.hr", "2026-12-16")
    assert row["reserved"] == 5


def test_pacing_one_second(ledger):
    led, clock = ledger
    led.admit("konzum.hr", "page", "https://konzum.hr/a")
    with pytest.raises(AdmissionRefused, match="pacing"):
        led.admit("konzum.hr", "page", "https://konzum.hr/b")
    clock.advance(seconds=1)
    led.admit("konzum.hr", "page", "https://konzum.hr/b")


def test_window_bounds(ledger):
    led, clock = ledger
    clock.now = datetime(2026, 12, 16, 0, 0, 0)
    led.admit("konzum.hr", "page", "https://konzum.hr/midnight")
    clock.now = datetime(2026, 12, 16, 5, 59, 59)
    led.admit("konzum.hr", "page", "https://konzum.hr/late")
    clock.now = datetime(2026, 12, 16, 6, 0, 0)
    with pytest.raises(AdmissionRefused, match="window"):
        led.admit("konzum.hr", "page", "https://konzum.hr/six")


def test_stop_file_refuses(ledger, tmp_path):
    led, clock = ledger
    stop = tmp_path / "enrich.STOP"
    led._stop = stop
    stop.touch()
    with pytest.raises(AdmissionRefused, match="STOP"):
        led.admit("konzum.hr", "page", "https://konzum.hr/x")
    stop.unlink()
    led.admit("konzum.hr", "page", "https://konzum.hr/x")


def test_cooldown_seven_days(ledger):
    led, clock = ledger
    led.admit("konzum.hr", "page", "https://konzum.hr/a")
    led.block_host("konzum.hr", "HTTP 403", clock.now)
    clock.advance(seconds=2)
    with pytest.raises(AdmissionRefused, match="cooldown"):
        led.admit("konzum.hr", "page", "https://konzum.hr/b")
    clock.advance(days=7, seconds=1)
    led.admit("konzum.hr", "page", "https://konzum.hr/b")


def test_halt_is_sticky(ledger):
    led, clock = ledger
    led.halt_host("konzum.hr", "stale publish")
    with pytest.raises(AdmissionRefused, match="halted"):
        led.admit("konzum.hr", "page", "https://konzum.hr/a")
    # A later successful publish and a restart cannot clear it.
    led.set_exposure("konzum.hr", "pub-2")
    led.close()
    clock.advance(seconds=2)
    led2 = NightLedger(
        led.state_dir, clock=clock, schedule=lambda _: Schedule(True, "ok")
    )
    with pytest.raises(AdmissionRefused, match="halted"):
        led2.admit("konzum.hr", "page", "https://konzum.hr/a")
    led2.close()


def test_ramp_900_to_1350_after_qualifying_publish(tmp_path):
    from scripts.enrich.health import ramp_eligible

    clock = FakeClock(datetime(2026, 12, 16, 2, 0, 0))
    led = NightLedger(
        tmp_path / "s", clock=clock, schedule=lambda _: Schedule(True, "ok")
    )
    led.admit("konzum.hr", "page", "https://konzum.hr/a")
    led.set_exposure("konzum.hr", "pub-1")
    ev = tmp_path / "ev.json"
    ev.write_text(
        '[{"chain": "konzum", "publish_id": "pub-1", "complete": true, "fresh": true, "coverage_ok": true},'
        ' {"chain": "konzum", "publish_id": "pub-2", "complete": true, "fresh": true, "coverage_ok": true}]'
    )
    assert ramp_eligible(led, "konzum.hr", "konzum", ev)
    row = led._host_row("konzum.hr", "2026-12-16")
    assert row is not None
    assert row["cap"] == 1350
    # Consumed once: replayed evidence does not ramp again.
    assert not ramp_eligible(led, "konzum.hr", "konzum", ev)
    led.close()


def test_ramp_rejects_old_stale_wrong_chain(tmp_path):
    from scripts.enrich.health import ramp_eligible

    clock = FakeClock(datetime(2026, 12, 16, 2, 0, 0))
    led = NightLedger(
        tmp_path / "s", clock=clock, schedule=lambda _: Schedule(True, "ok")
    )
    led.admit("konzum.hr", "page", "https://konzum.hr/a")
    led.set_exposure("konzum.hr", "pub-5")
    ev = tmp_path / "ev.json"
    # Old publish id, stale, wrong chain, incomplete: all rejected.
    ev.write_text(
        '[{"chain": "konzum", "publish_id": "pub-4", "complete": true, "fresh": true, "coverage_ok": true},'
        ' {"chain": "konzum", "publish_id": "pub-6", "complete": true, "fresh": false, "coverage_ok": true},'
        ' {"chain": "tommy", "publish_id": "pub-6", "complete": true, "fresh": true, "coverage_ok": true},'
        ' {"chain": "konzum", "publish_id": "pub-7", "complete": false, "fresh": true, "coverage_ok": true}]'
    )
    assert not ramp_eligible(led, "konzum.hr", "konzum", ev)
    led.close()


def test_unfinished_attempts_identifiable(ledger):
    led, clock = ledger
    r = led.admit("konzum.hr", "page", "https://konzum.hr/a")
    unfinished = led.unfinished_attempts("konzum.hr")
    assert len(unfinished) == 1
    assert unfinished[0]["attempt_id"] == r.attempt_id
    led.record(r.attempt_id, 200, 123)
    assert led.unfinished_attempts("konzum.hr") == []


def test_slot_exclusion_applies_in_admission(tmp_path):
    # Luna #666 r1: the loaded timer slots must feed the exclusion check.
    clock = FakeClock(datetime(2026, 12, 16, 3, 10, 0))
    slots = (datetime(2026, 12, 16, 3, 0),)
    led = NightLedger(
        tmp_path / "s",
        clock=clock,
        timer_path=tmp_path / "cjena-crawl.timer",
        schedule=lambda _: Schedule(True, "ok", slots=slots),
    )
    with pytest.raises(AdmissionRefused, match="slot"):
        led.admit("konzum.hr", "page", "https://konzum.hr/a")
    led.close()


def test_retry_deadline_survives_rollover_and_never_shortens(tmp_path):
    # Luna #666 r1: a deadline extending past midnight is still enforced
    # after the night rolls over, and a shorter later value cannot shorten
    # the persisted deadline.
    clock = FakeClock(datetime(2026, 12, 16, 23, 59, 0))
    led = NightLedger(
        tmp_path / "s", clock=clock, schedule=lambda _: Schedule(True, "ok")
    )
    led.set_retry_deadline("konzum.hr", datetime(2026, 12, 17, 1, 30, 0))
    led.set_retry_deadline("konzum.hr", datetime(2026, 12, 17, 0, 30, 0))
    clock.now = datetime(2026, 12, 17, 0, 31, 0)
    with pytest.raises(AdmissionRefused, match="retry deadline"):
        led.admit("konzum.hr", "page", "https://konzum.hr/a")
    clock.now = datetime(2026, 12, 17, 1, 31, 0)
    led.admit("konzum.hr", "page", "https://konzum.hr/a")
    led.close()


def test_ramp_requires_publish_newer_than_exposure(tmp_path):
    # Luna #666 r1: the exposure id alone must not ramp the cap; only a
    # NEWER qualifying publish for the same chain does.
    from scripts.enrich.health import morning_check, ramp_eligible

    clock = FakeClock(datetime(2026, 12, 16, 2, 0, 0))
    led = NightLedger(
        tmp_path / "s", clock=clock, schedule=lambda _: Schedule(True, "ok")
    )
    led.admit("konzum.hr", "page", "https://konzum.hr/a")
    clock.now = datetime(2026, 12, 16, 7, 30, 0)
    ev = tmp_path / "ev.json"
    row = '{"chain": "konzum", "publish_id": "pub-9", "complete": true, "fresh": true, "coverage_ok": true}'
    ev.write_text(f"[{row}]")
    res = morning_check(led, "konzum.hr", "konzum", ev)
    assert res["exposure"] == "pub-9"
    # Only the exposure itself: no newer publish -> no ramp.
    assert not ramp_eligible(led, "konzum.hr", "konzum", ev)
    ev.write_text(f"[{row}, " + row.replace("pub-9", "pub-10") + "]")
    assert ramp_eligible(led, "konzum.hr", "konzum", ev)
    led.close()
