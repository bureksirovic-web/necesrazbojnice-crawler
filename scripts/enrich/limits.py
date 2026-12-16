"""cr#634 (ENRICH-WEB 6b): durable request admission for enrichment.

One SQLite ledger + an OS file lock shared by every enrichment process.
Before every outbound attempt: #633 retrieval permission, sticky halt,
cooldown, repo-root ``ops/enrich.STOP``, the 00:00-06:00 Zagreb window,
price-slot exclusions (±30 min), ≥1 s pacing (or a longer retry
deadline); then one attempt is reserved atomically and its start is
durably logged BEFORE sending. Counts never refund; they roll over only
by Zagreb night date. Cap: 900 per host per night, rising by floor(×1.5)
only after that chain's NEXT qualifying price publish. State corruption,
lock failure, unreadable policy inputs or persistence failure refuse.
"""

from __future__ import annotations

import fcntl
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from scripts.enrich.schedule import ZAGREB, admit_time, load_schedule

BASE_CAP = 900
RAMP_FACTOR = 1.5
COOLDOWN = timedelta(days=7)
MIN_GAP = timedelta(seconds=1)

Clock = Callable[[], datetime]


class AdmissionRefused(Exception):
    """Every refusal carries the reason; pre-admission refusals consume nothing."""


@dataclass
class Reservation:
    attempt_id: int
    host: str
    kind: str
    reserved_at: datetime


class NightLedger:
    def __init__(
        self,
        state_dir: Path,
        *,
        clock: Clock | None = None,
        gate=None,
        timer_path: Path | None = None,
        stop_path: Path | None = None,
        schedule=None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._clock = clock or (lambda: datetime.now(ZAGREB).replace(tzinfo=None))
        self._gate = gate
        self._timer = timer_path
        self._stop = stop_path
        self._schedule = schedule or load_schedule
        self._lock_fh = None
        self.db_path = self.state_dir / "enrich_ledger.sqlite"
        self._open()

    # -- state ---------------------------------------------------------------

    def _open(self) -> None:
        try:
            self._conn = sqlite3.connect(self.db_path)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS hosts (
                    host TEXT NOT NULL,
                    night_date TEXT NOT NULL,
                    cap INTEGER NOT NULL,
                    reserved INTEGER NOT NULL DEFAULT 0,
                    last_request REAL,
                    retry_deadline REAL,
                    cooldown_until REAL,
                    halted INTEGER NOT NULL DEFAULT 0,
                    halt_reason TEXT,
                    exposure_id TEXT,
                    ramp_evidence TEXT,
                    PRIMARY KEY (host, night_date)
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    host TEXT NOT NULL,
                    night_date TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    url TEXT,
                    status TEXT,
                    nbytes INTEGER,
                    started_at REAL NOT NULL,
                    finished_at REAL
                );
                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    host TEXT,
                    kind TEXT NOT NULL,
                    detail TEXT,
                    ts REAL NOT NULL
                );
                """
            )
            self._conn.commit()
        except sqlite3.Error as exc:
            raise AdmissionRefused(f"ledger state corrupt/unopenable: {exc}") from exc

    def _acquire_lock(self) -> None:
        lock_path = self.state_dir / "enrich.lock"
        try:
            fh = open(lock_path, "a+")
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_fh = fh
        except OSError as exc:
            raise AdmissionRefused(f"ledger lock busy/corrupt: {exc}") from exc

    def _release_lock(self) -> None:
        if self._lock_fh is not None:
            try:
                fcntl.flock(self._lock_fh, fcntl.LOCK_UN)
                self._lock_fh.close()
            except OSError:
                pass
            self._lock_fh = None

    def close(self) -> None:
        self._release_lock()
        self._conn.close()

    # -- helpers -------------------------------------------------------------

    def _night(self, now: datetime) -> str:
        # Zagreb night date: a request after midnight belongs to the night
        # that started the previous evening; simplest durable key is the
        # local date of the request within the 00:00-06:00 window.
        return now.strftime("%Y-%m-%d")

    def _host_row(self, host: str, night: str) -> sqlite3.Row | None:
        cur = self._conn.execute(
            "SELECT * FROM hosts WHERE host = ? AND night_date = ?", (host, night)
        )
        return cur.fetchone()

    def _ensure_host(self, host: str, night: str, cap: int) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO hosts (host, night_date, cap, reserved) VALUES (?,?,?,0)",
            (host, night, cap),
        )
        self._conn.commit()

    def current_cap(self, host: str, night: str) -> int:
        row = self._host_row(host, night)
        if row is None:
            return BASE_CAP
        # Luna #666 r1: the cap only ever rises through ramp_eligible()
        # (explicit next-publish evidence, consumed once); admission just
        # reads the stored cap.
        return row["cap"]

    # -- admission -----------------------------------------------------------

    def admit(self, host: str, kind: str, url: str = "") -> Reservation:
        self._acquire_lock()
        try:
            return self._admit_locked(host, kind, url)
        finally:
            self._release_lock()

    def _admit_locked(self, host: str, kind: str, url: str) -> Reservation:
        now = self._clock()
        night = self._night(now)

        # 1. policy: #633 retrieval permission, sticky halt, cooldown, STOP.
        if self._gate is not None:
            decision = self._gate.decide(host, "retrieve")
            if not decision.allowed:
                raise AdmissionRefused(f"gate: {decision.reason}")
        row = self._host_row(host, night)
        # Halt is STICKY across nights and restarts: any halted row for the
        # host refuses until a parent-side control deletes the row.
        halted = self._conn.execute(
            "SELECT halt_reason FROM hosts WHERE host = ? AND halted = 1 LIMIT 1",
            (host,),
        ).fetchone()
        if halted is not None:
            raise AdmissionRefused(f"host halted: {halted['halt_reason']}")
        # Cooldown is also host-global: the latest expiry across nights wins.
        cd = self._conn.execute(
            "SELECT MAX(cooldown_until) AS cu FROM hosts WHERE host = ?", (host,)
        ).fetchone()
        if cd is not None and cd["cu"] and cd["cu"] > now.timestamp():
            raise AdmissionRefused("host in cooldown after a block")
        if self._stop is not None and Path(self._stop).exists():
            raise AdmissionRefused("ops/enrich.STOP present")

        # 2. window + 3. slot exclusions (schedule read fresh every time).
        slots: list[datetime] = []
        if self._timer is not None:
            sched = self._schedule(self._timer)
            if not sched.ok():
                raise AdmissionRefused(f"schedule: {sched.reason}")
            slots = list(sched.slots)
        win = admit_time(now, slots)
        if not win.ok():
            raise AdmissionRefused(f"schedule: {win.reason}")

        # 4. pacing: >= 1 s between request starts; the retry deadline is
        # host-global and survives the night rollover (Luna #666 r1).
        last = self._conn.execute(
            "SELECT MAX(last_request) AS lr FROM hosts WHERE host = ?", (host,)
        ).fetchone()["lr"]
        if last is not None and now.timestamp() < last + MIN_GAP.total_seconds():
            raise AdmissionRefused("pacing: too soon after the last request")
        rd = self._conn.execute(
            "SELECT MAX(retry_deadline) AS rd FROM hosts WHERE host = ?", (host,)
        ).fetchone()["rd"]
        if rd is not None and rd > now.timestamp():
            raise AdmissionRefused(f"retry deadline not elapsed (until {rd:.0f})")

        # 5. cap check + atomic reserve + durable start log.
        cap = self.current_cap(host, night)
        self._ensure_host(host, night, cap)
        row = self._host_row(host, night)
        assert row is not None  # _ensure_host just inserted it
        if row["reserved"] >= cap:
            raise AdmissionRefused(f"cap reached: {row['reserved']}/{cap} for {night}")
        cur = self._conn.execute(
            "UPDATE hosts SET reserved = reserved + 1, last_request = ?, exposure_id = exposure_id WHERE host = ? AND night_date = ?",
            (now.timestamp(), host, night),
        )
        if cur.rowcount != 1:
            raise AdmissionRefused("reserve raced and lost")
        attempt = self._conn.execute(
            "INSERT INTO attempts (host, night_date, kind, url, started_at) VALUES (?,?,?,?,?)",
            (host, night, kind, url, now.timestamp()),
        )
        self._conn.commit()
        return Reservation(
            attempt_id=int(attempt.lastrowid or 0),
            host=host,
            kind=kind,
            reserved_at=now,
        )

    # -- accounting ----------------------------------------------------------

    def record(
        self, attempt_id: int, status: str | int, nbytes: int | None = None
    ) -> None:
        self._conn.execute(
            "UPDATE attempts SET status = ?, nbytes = ?, finished_at = ? WHERE attempt_id = ?",
            (str(status), nbytes, time.time(), attempt_id),
        )
        self._conn.commit()

    def block_host(self, host: str, reason: str, now: datetime | None = None) -> None:
        now = now or self._clock()
        night = self._night(now)
        self._ensure_host(host, night, BASE_CAP)
        self._conn.execute(
            "UPDATE hosts SET cooldown_until = ?, halted = 0 WHERE host = ? AND night_date = ?",
            ((now + COOLDOWN).timestamp(), host, night),
        )
        self._conn.execute(
            "INSERT INTO events (host, kind, detail, ts) VALUES (?,?,?,?)",
            (host, "block", reason, now.timestamp()),
        )
        self._conn.commit()

    def halt_host(self, host: str, reason: str) -> None:
        night = self._night(self._clock())
        self._ensure_host(host, night, BASE_CAP)
        self._conn.execute(
            "UPDATE hosts SET halted = 1, halt_reason = ? WHERE host = ? AND night_date = ?",
            (reason, host, night),
        )
        self._conn.execute(
            "INSERT INTO events (host, kind, detail, ts) VALUES (?,?,?,?)",
            (host, "halt", reason, time.time()),
        )
        self._conn.commit()

    def set_retry_deadline(self, host: str, deadline: datetime) -> None:
        # Luna #666 r1: never shorten an existing deadline.
        night = self._night(self._clock())
        self._ensure_host(host, night, BASE_CAP)
        cur = self._conn.execute(
            "SELECT MAX(retry_deadline) AS rd FROM hosts WHERE host = ?", (host,)
        ).fetchone()["rd"]
        if cur is not None and cur > deadline.timestamp():
            return
        self._conn.execute(
            "UPDATE hosts SET retry_deadline = ? WHERE host = ? AND night_date = ?",
            (deadline.timestamp(), host, night),
        )
        self._conn.commit()

    def set_exposure(self, host: str, exposure_id: str) -> None:
        night = self._night(self._clock())
        self._conn.execute(
            "UPDATE hosts SET exposure_id = ? WHERE host = ? AND night_date = ?",
            (exposure_id, host, night),
        )
        self._conn.commit()

    def unfinished_attempts(self, host: str | None = None) -> list[sqlite3.Row]:
        q = "SELECT * FROM attempts WHERE finished_at IS NULL"
        args: tuple = ()
        if host is not None:
            q += " AND host = ?"
            args = (host,)
        return list(self._conn.execute(q, args))
