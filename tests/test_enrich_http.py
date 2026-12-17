"""cr#634 (ENRICH-WEB 6b): guarded HTTP — counts, blocks, signatures,
Retry-After, STOP, logging. Mock transport only; no live sockets.

Proving command: uv run --no-sync pytest --noconftest -q tests/test_enrich_http.py
"""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest

from scripts.enrich.http import (
    EnrichmentHttp,
    EnrichmentBlock,
    load_signatures,
    parse_retry_after,
)
from scripts.enrich.limits import AdmissionRefused, NightLedger
from scripts.enrich.schedule import Schedule

SIGS = load_signatures()


class FakeClock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float = 1.1):
        self.now += timedelta(seconds=seconds)


def make_client(tmp_path, handler, clock=None):
    clock = clock or FakeClock(datetime(2026, 12, 16, 2, 0, 0))
    led = NightLedger(
        tmp_path / "state", clock=clock, schedule=lambda _: Schedule(True, "ok")
    )

    def timed(request: httpx.Request) -> httpx.Response:
        # Advance the fake clock before EVERY outbound request so the
        # >=1 s pacing gap holds across robots/content/retries in one get().
        clock.advance()
        return handler(request)

    client = EnrichmentHttp(
        led,
        tmp_path / "state",
        chain="konzum",
        transport=httpx.MockTransport(timed),
        url_validator=lambda u: True,
        min_interval=0.0,
    )
    return client, led, clock


def test_robots_page_image_redirect_retry_all_counted(tmp_path):
    hops = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if path == "/a":
            hops["n"] += 1
            if hops["n"] == 1:
                return httpx.Response(500, text="boom")  # retry
            return httpx.Response(302, headers={"location": "/b"}, text="")
        if path == "/b":
            return httpx.Response(200, text="<html>page</html>")
        if path == "/img.jpg":
            return httpx.Response(200, content=b"x" * 100)
        return httpx.Response(404, text="")

    client, led, clock = make_client(tmp_path, handler)
    client.get("https://konzum.hr/a")
    clock.advance()
    client.get("https://konzum.hr/img.jpg")
    row = led._host_row("konzum.hr", "2026-12-16")
    # robots + page(500) + retry(302) + hop page + image = 5 attempts
    assert row["reserved"] == 5, row["reserved"]
    client.close()
    led.close()


def test_403_blocks_without_retry_and_writes_report(tmp_path):
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(403, text="denied")

    client, led, clock = make_client(tmp_path, handler)
    with pytest.raises(EnrichmentBlock) as ei:
        client.get("https://konzum.hr/x")
    assert ei.value.status == 403
    assert attempts["n"] == 2  # robots + one content attempt, no retry
    # block_host keys the cooldown by the wall-clock night (http.py passes
    # datetime.now), which can differ from the fixture clock's date after
    # midnight — read the max cooldown across the host's nights.
    cooldown = led._conn.execute(
        "SELECT MAX(cooldown_until) FROM hosts WHERE host = 'konzum.hr'"
    ).fetchone()[0]
    assert cooldown > clock.now.timestamp()
    reports = list((tmp_path / "state" / "reports").glob("*.md"))
    assert len(reports) == 1
    client.close()
    led.close()


def test_429_stops_on_first_attempt_no_retry(tmp_path):
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(429, text="slow down", headers={"retry-after": "120"})

    client, led, clock = make_client(tmp_path, handler)
    with pytest.raises(EnrichmentBlock) as ei:
        client.get("https://konzum.hr/y")
    assert ei.value.status == 429
    assert attempts["n"] == 2
    # set_retry_deadline keys by the fixture-clock night and uses MAX across
    # the host's rows; read the same MAX so the assertion is night-independent.
    retry = led._conn.execute(
        "SELECT MAX(retry_deadline) FROM hosts WHERE host = 'konzum.hr'"
    ).fetchone()[0]
    # Retry-After persisted as a deadline past the block time.
    assert retry > clock.now.timestamp()
    client.close()
    led.close()


@pytest.mark.parametrize("sig", [s["id"] for s in SIGS])
def test_every_signature_id_blocks_on_http_200(tmp_path, sig):
    marker = next(s["match"] for s in SIGS if s["id"] == sig)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text=f"<html>{marker} page</html>")

    client, led, clock = make_client(tmp_path, handler)
    with pytest.raises(EnrichmentBlock) as ei:
        client.get("https://konzum.hr/z")
    assert ei.value.signature == sig
    client.close()
    led.close()


def test_retry_after_formats_and_invalid(tmp_path):
    now = datetime(2026, 12, 16, 2, 0, 0)
    assert parse_retry_after("120", now) == now + timedelta(seconds=120)
    # 03:00 GMT = 04:00 Zagreb (CET, UTC+1) in December.
    assert parse_retry_after("Wed, 16 Dec 2026 03:00:00 GMT", now) == datetime(
        2026, 12, 16, 4, 0
    )
    assert parse_retry_after("garbage", now) is None
    assert parse_retry_after("-5", now) is None
    assert parse_retry_after(None, now) is None


def test_stop_between_requests_refuses_next(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text="ok")

    client, led, clock = make_client(tmp_path, handler)
    stop = tmp_path / "enrich.STOP"
    led._stop = stop
    client.get("https://konzum.hr/first")
    clock.advance()
    stop.touch()
    with pytest.raises(AdmissionRefused, match="STOP"):
        client.get("https://konzum.hr/second")
    stop.unlink()
    client.close()
    led.close()


def test_every_attempt_logged_with_required_fields(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text="ok", headers={"x-bytes": "1"})

    client, led, clock = make_client(tmp_path, handler)
    client.get("https://konzum.hr/logged")
    rows = led._conn.execute("SELECT * FROM attempts ORDER BY attempt_id").fetchall()
    assert len(rows) >= 2
    for r in rows:
        assert r["host"] == "konzum.hr"
        assert r["url"]
        assert r["status"] is not None
        assert r["nbytes"] is not None
        assert r["started_at"] is not None
    client.close()
    led.close()


def test_transport_error_logged_as_err(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        raise httpx.ConnectError("refused")

    client, led, clock = make_client(tmp_path, handler)
    from crawler.store.locator import LocatorError

    with pytest.raises(LocatorError):
        client.get("https://konzum.hr/dead")
    rows = led._conn.execute(
        "SELECT status FROM attempts WHERE host = 'konzum.hr' AND url LIKE '%dead%'"
    ).fetchall()
    assert rows and rows[0]["status"] == "ERR"
    client.close()
    led.close()
