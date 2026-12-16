"""cr#634 (ENRICH-WEB 6b): price-crawl slot schedule + Zagreb window.

Reads the effective ``cjena-crawl.timer`` slots (including drop-ins) via
an injected calendar evaluator — systemd's calendar interpretation, never
a hand-rolled general parser. Missing or unresolvable schedules DENY
admission; remembered slots are never substituted. Exclusions cover both
±30-minute endpoints and neighbouring dates (exclusions spanning midnight).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

ZAGREB = ZoneInfo("Europe/Zagreb")
WINDOW_START = (0, 0)  # 00:00
WINDOW_END = (6, 0)  # 06:00 excluded from
SLOT_EXCLUSION = timedelta(minutes=30)

CalendarEval = Callable[[str], list[datetime]]


def systemd_calendar_eval(expr: str) -> list[datetime]:
    """Evaluate an OnCalendar expression with systemd-analyze (real slots).

    Returns the next 8 occurrence datetimes in Zagreb local time. Raises
    RuntimeError when systemd cannot interpret the expression (fail closed).
    """
    proc = subprocess.run(
        ["systemd-analyze", "calendar", expr, "--format=iso-utc"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"systemd-analyze cannot interpret {expr!r}: {proc.stderr.strip()}"
        )
    out: list[datetime] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        dt = datetime.fromisoformat(line.replace("Z", "+00:00"))
        out.append(dt.astimezone(ZAGREB).replace(tzinfo=None))
    if not out:
        raise RuntimeError(f"systemd-analyze returned no occurrences for {expr!r}")
    return out


def read_timer_calendars(timer_path: Path) -> list[str]:
    """Every OnCalendar= line of the timer unit plus its drop-ins."""
    texts: list[str] = []
    if timer_path.exists():
        texts.append(timer_path.read_text())
    dropin_dir = timer_path.parent / f"{timer_path.stem}.timer.d"
    if dropin_dir.is_dir():
        for f in sorted(dropin_dir.glob("*.conf")):
            texts.append(f.read_text())
    cal: list[str] = []
    for text in texts:
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("OnCalendar="):
                cal.append(line.split("=", 1)[1].strip())
    return cal


@dataclass(frozen=True)
class Schedule:
    """Admission-relevant schedule facts for one night."""

    allowed: bool
    reason: str
    slots: tuple = ()

    def ok(self) -> bool:
        return self.allowed


def in_window(now: datetime) -> bool:
    """Local time inside [00:00, 06:00) Zagreb."""
    start = now.replace(
        hour=WINDOW_START[0], minute=WINDOW_START[1], second=0, microsecond=0
    )
    end = now.replace(hour=WINDOW_END[0], minute=WINDOW_END[1], second=0, microsecond=0)
    return start <= now < end


def slot_exclusions(
    now: datetime, slots: list[datetime]
) -> list[tuple[datetime, datetime]]:
    """±30-minute exclusion windows around every slot, neighbours included."""
    out = []
    for s in slots:
        out.append((s - SLOT_EXCLUSION, s + SLOT_EXCLUSION))
    return out


def in_slot_exclusion(now: datetime, slots: list[datetime]) -> bool:
    for lo, hi in slot_exclusions(now, slots):
        if lo <= now <= hi:
            return True
    return False


def admit_time(now: datetime, slots: list[datetime]) -> Schedule:
    """Window + slot-exclusion admission for a local datetime."""
    if not in_window(now):
        return Schedule(False, f"outside the 00:00-06:00 Zagreb window ({now:%H:%M})")
    if in_slot_exclusion(now, slots):
        return Schedule(False, "inside a price-crawl slot exclusion (±30 min)")
    return Schedule(True, "window open, no slot exclusion")


def load_schedule(
    timer_path: Path, calendar_eval: CalendarEval = systemd_calendar_eval
) -> Schedule:
    """Read the effective timer; missing/unresolvable schedules deny."""
    if not timer_path.exists():
        return Schedule(False, f"timer {timer_path} missing: admission denied")
    try:
        cal = read_timer_calendars(timer_path)
    except OSError as exc:
        return Schedule(False, f"timer unreadable: {exc}")
    if not cal:
        return Schedule(False, "timer has no OnCalendar=: admission denied")
    slots: list[datetime] = []
    for expr in cal:
        try:
            slots.extend(calendar_eval(expr))
        except Exception as exc:  # fail closed per the guide
            return Schedule(False, f"calendar {expr!r} unresolvable: {exc}")
    return Schedule(True, "slots loaded", slots=tuple(slots))
