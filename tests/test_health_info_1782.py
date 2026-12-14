"""hr#1782 (SCAN S1): GET /health/info regression tests.

Pins the new endpoint's contract without touching /health (which stays
exactly {"status": "healthy"}):
  - sha comes from CJENA_BUILD_SHA when set, else the cached git short HEAD;
  - data_date is the max(latest_price) probe result, normalized to a plain
    calendar date (datetime.date instances, not datetime);
  - a failing probe degrades to data_date null, never a 5xx.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _run(
    script: str, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    env = {**os.environ, "PUBLIC_MODE": "1", "REG_DB_DSN": ""}
    # Tests that exercise the git fallback must not inherit an override.
    env.pop("CJENA_BUILD_SHA", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


_BASE = """
import asyncio
import datetime as dt
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
from service import main

main.db = None
main.v2_db = AsyncMock()
"""


def test_health_info_returns_sha_and_normalized_data_date():
    process = _run(
        _BASE
        + """
main.v2_db.fetchval.return_value = dt.datetime(2026, 12, 13, 8, 30)
with TestClient(main.app) as client:
    r = client.get('/health/info')
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['data_date'] == '2026-12-13', body
    assert isinstance(body['sha'], str) and body['sha'], body
"""
    )
    assert process.returncode == 0, process.stderr


def test_health_info_sha_env_override():
    process = _run(
        _BASE
        + """
main.v2_db.fetchval.return_value = dt.date(2026, 12, 13)
with TestClient(main.app) as client:
    body = client.get('/health/info').json()
    assert body['sha'] == 'envsha999', body
    assert body['data_date'] == '2026-12-13', body
""",
        env_extra={"CJENA_BUILD_SHA": "envsha999"},
    )
    assert process.returncode == 0, process.stderr


def test_health_info_git_fallback_matches_short_head_and_is_cached():
    # No CJENA_BUILD_SHA in env: sha must equal this checkout's short HEAD
    # (not the "unknown" sentinel), and _build_sha must run exactly once
    # across two requests (result cached).
    expected_head = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()
    assert expected_head, "could not resolve HEAD"
    process = _run(
        _BASE
        + f"""
import os
assert "CJENA_BUILD_SHA" not in os.environ, os.environ.get("CJENA_BUILD_SHA")
import subprocess as sp
expected = {expected_head!r}
main.v2_db.fetchval.return_value = dt.date(2026, 12, 13)
real_run = sp.run
git_calls = []
def run_spy(*a, **k):
    if a and isinstance(a[0], list) and any('rev-parse' in str(x) for x in a[0]):
        git_calls.append(a[0])
    return real_run(*a, **k)
sp.run = run_spy
with TestClient(main.app) as client:
    b1 = client.get('/health/info').json()
    b2 = client.get('/health/info').json()
    assert b1['sha'] == expected, b1
    assert b2 == b1, (b1, b2)
    assert main._build_sha_cache == expected, main._build_sha_cache
    assert len(git_calls) == 1, git_calls
"""
    )
    assert process.returncode == 0, process.stderr


def test_health_info_probe_failure_degrades_to_null_data_date():
    process = _run(
        _BASE
        + """
main.v2_db.fetchval.side_effect = RuntimeError("db down")
with TestClient(main.app) as client:
    r = client.get('/health/info')
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['data_date'] is None, body
    assert isinstance(body['sha'], str) and body['sha'], body
"""
    )
    assert process.returncode == 0, process.stderr


def test_health_unchanged_and_info_does_not_disturb_it():
    process = _run(
        _BASE
        + """
main.v2_db.fetchval.return_value = dt.date(2026, 12, 13)
with TestClient(main.app) as client:
    assert client.get('/health').json() == {"status": "healthy"}
    assert client.get('/health/info').status_code == 200
"""
    )
    assert process.returncode == 0, process.stderr
