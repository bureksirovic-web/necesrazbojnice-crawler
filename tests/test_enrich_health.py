"""cr#634 (ENRICH-WEB 6b): morning halt + cap ramp eligibility.

Proving command: uv run --no-sync pytest --noconftest -q tests/test_enrich_health.py
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from scripts.enrich.health import load_publish_evidence, morning_check, ramp_eligible
from scripts.enrich.limits import AdmissionRefused, NightLedger
from scripts.enrich.schedule import Schedule


class FakeClock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def make_ledger(tmp_path, at=None):
    clock = FakeClock(at or datetime(2026, 12, 16, 2, 0, 0))
    led = NightLedger(
        tmp_path / "state", clock=clock, schedule=lambda _: Schedule(True, "ok")
    )
    return led, clock


def write_ev(tmp_path, rows):
    p = tmp_path / "ev.json"
    p.write_text(json.dumps(rows))
    return p


def test_missing_evidence_halts(tmp_path):
    led, clock = make_ledger(tmp_path)
    led.admit("konzum.hr", "page", "https://konzum.hr/a") if False else None
    res = morning_check(led, "konzum.hr", "konzum", write_ev(tmp_path, []))
    assert res["halted"]
    with pytest.raises(AdmissionRefused, match="halted"):
        led.admit("konzum.hr", "page", "https://konzum.hr/b")
    led.close()


def test_qualifying_publish_does_not_halt_and_sets_exposure(tmp_path):
    led, clock = make_ledger(tmp_path)
    led.admit("konzum.hr", "page", "https://konzum.hr/a")
    clock.now = datetime(2026, 12, 16, 7, 30, 0)
    ev = write_ev(
        tmp_path,
        [
            {
                "chain": "konzum",
                "publish_id": "pub-9",
                "complete": True,
                "fresh": True,
                "coverage_ok": True,
            }
        ],
    )
    res = morning_check(led, "konzum.hr", "konzum", ev)
    assert not res["halted"]
    assert res["exposure"] == "pub-9"
    led.close()


def test_halt_sticky_across_restart_and_success(tmp_path):
    led, clock = make_ledger(tmp_path)
    clock.now = datetime(2026, 12, 16, 7, 30, 0)
    morning_check(led, "konzum.hr", "konzum", write_ev(tmp_path, []))
    led.close()
    # Restart + a successful publish: still halted.
    led2, clock2 = make_ledger(tmp_path)
    clock2.now = datetime(2026, 12, 17, 7, 30, 0)
    morning_check(
        led2,
        "konzum.hr",
        "konzum",
        write_ev(
            tmp_path,
            [
                {
                    "chain": "konzum",
                    "publish_id": "pub-10",
                    "complete": True,
                    "fresh": True,
                    "coverage_ok": True,
                }
            ],
        ),
    )
    with pytest.raises(AdmissionRefused, match="halted"):
        led2.admit("konzum.hr", "page", "https://konzum.hr/c")
    led2.close()


def test_worker_clear_rejected_no_flag(tmp_path):
    # No worker-accessible clear flag exists: the only un-halt path is
    # deleting the ledger row by hand (parent control), which the CLI
    # never exposes. Prove the CLI has no clear subcommand.
    from scripts.enrich.cli import main

    led, clock = make_ledger(tmp_path)
    morning_check(led, "konzum.hr", "konzum", write_ev(tmp_path, []))
    # A "clear" command must not exist: argparse rejects it.
    with pytest.raises(SystemExit):
        main(["clear-halt", "--host", "konzum.hr"])
    led.close()


def test_ramp_only_next_publish_after_exposure(tmp_path):
    led, clock = make_ledger(tmp_path)
    led.admit("konzum.hr", "page", "https://konzum.hr/a")
    clock.now = datetime(2026, 12, 16, 7, 30, 0)
    led.set_exposure("konzum.hr", "pub-3")
    ev = write_ev(
        tmp_path,
        [
            {
                "chain": "konzum",
                "publish_id": "pub-3",
                "complete": True,
                "fresh": True,
                "coverage_ok": True,
            },
            {
                "chain": "konzum",
                "publish_id": "pub-4",
                "complete": True,
                "fresh": True,
                "coverage_ok": True,
            },
        ],
    )
    assert ramp_eligible(led, "konzum.hr", "konzum", ev)
    row = led._host_row("konzum.hr", "2026-12-16")
    assert row["cap"] == 1350
    # Consumed once.
    assert not ramp_eligible(led, "konzum.hr", "konzum", ev)
    led.close()


def test_load_publish_evidence_parses(tmp_path):
    ev = write_ev(
        tmp_path,
        [
            {
                "chain": "x",
                "publish_id": "p",
                "complete": True,
                "fresh": False,
                "coverage_ok": True,
            }
        ],
    )
    rows = load_publish_evidence(ev)
    assert rows[0].chain == "x"
    assert not rows[0].qualifies()


def test_morning_check_picks_latest_by_file_order(tmp_path):
    # Luna #666 r2: max-by-id would store "pub-9" over "pub-10"; the
    # exposure must be the LAST qualifying publish in file order.
    led, clock = make_ledger(tmp_path)
    ev = write_ev(
        tmp_path,
        [
            {
                "chain": "konzum",
                "publish_id": "pub-9",
                "complete": True,
                "fresh": True,
                "coverage_ok": True,
            },
            {
                "chain": "konzum",
                "publish_id": "pub-10",
                "complete": True,
                "fresh": True,
                "coverage_ok": True,
            },
        ],
    )
    res = morning_check(led, "konzum.hr", "konzum", ev)
    assert res["exposure"] == "pub-10"
    led.close()
