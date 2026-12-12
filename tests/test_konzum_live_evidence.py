"""Pin the live-DB coverage evidence for #483 / #307 (Luna BLOCK).

The BLOCK verdict on PR #483 was that ``evidence/konzum-307/live-run.log``
recorded ``coverage_denominator: null`` and ``coverage: "N/A"`` because the
read-only live DB was unreachable. The smallest failing check (from the SOL
DIAGNOSIS) is below: the evidence file must carry a measured, nonempty
eligible set. It is red while the evidence file holds the N/A placeholder and
goes green once the privileged rerun (live read-only DB, staging-only writes)
is attached.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_SCRIPT = REPO_ROOT / "scripts" / "konzum_photos.py"
_spec = importlib.util.spec_from_file_location("konzum_photos", _SCRIPT)
assert _spec is not None and _spec.loader is not None
kp = importlib.util.module_from_spec(_spec)
sys.modules["konzum_photos"] = kp
_spec.loader.exec_module(kp)

LIVE_RUN_LOG = REPO_ROOT / "evidence" / "konzum-307" / "live-run.log"


def _stats_json(log: str) -> dict:
    """Parse the stats JSON block from the evidence log, tolerating any
    provenance lines (header/footer) around it."""
    return json.JSONDecoder().raw_decode(log, log.index("\n{") + 1)[0]


def test_live_coverage_evidence() -> None:
    log = LIVE_RUN_LOG.read_text()
    denominator = _stats_json(log)["coverage_denominator"]
    assert isinstance(denominator, int) and denominator > 0, denominator


def test_live_evidence_carries_provenance() -> None:
    """Luna re-review BLOCK r2 (PR #483, head c6c15f9c): the artifact shows a
    positive denominator but does not demonstrate that the live query
    produced those values or that the DSN was read-only. The evidence log
    must carry a provenance header: the command, the UTC timestamp, the DSN
    source (env var name, never the value), the connected role's attributes
    from pg_roles, and a server-enforced read-only proof (write attempt
    rejected)."""
    log = LIVE_RUN_LOG.read_text()
    assert "# live-run provenance" in log, "missing provenance header"
    assert "# command:" in log, "missing the command that produced the numbers"
    assert "# generated:" in log, "missing generation timestamp"
    assert "CJENA_RO_DSN" in log, "missing DSN source (env var name)"
    assert "rolsuper=false" in log, "missing role attributes (read-only proof)"
    assert "write attempt -> ReadOnlySQLTransactionError" in log, (
        "missing server-enforced read-only proof"
    )


def test_live_evidence_provenance_links_numbers_to_query() -> None:
    """Luna FIX (PR #534, finding a): the header proves the connection is
    read-only, but nothing ties the emitted coverage_denominator VALUE to
    that query, and the command line omits the script name. The evidence log
    must (1) name the script in the command line and (2) carry a linkage
    line whose number equals the stats JSON's coverage_denominator."""
    log = LIVE_RUN_LOG.read_text()
    command_line = next(
        line for line in log.splitlines() if line.startswith("# command:")
    )
    assert "konzum_photos.py" in command_line, (
        f"command line omits the script name: {command_line!r}"
    )
    linkage = re.search(r"# denominator linkage:.*?coverage_denominator=(\d+)", log)
    assert linkage is not None, "missing denominator linkage line"
    assert int(linkage.group(1)) == _stats_json(log)["coverage_denominator"]


def test_probe_failure_aborts_run_without_coverage_numbers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Luna FIX (PR #534, finding e): if prove_live_readonly raises, main()
    must fail closed — no run(), no coverage numbers, non-zero exit."""
    called: list = []

    async def exploding_probe(live_dsn: str):  # noqa: ARG001
        raise RuntimeError("probe boom")

    async def stub_run(**kwargs):  # noqa: ARG001
        called.append(kwargs)
        return {"coverage_denominator": None}

    monkeypatch.setattr(kp, "prove_live_readonly", exploding_probe)
    monkeypatch.setattr(kp, "run", stub_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["scripts/konzum_photos.py", "--live-dsn", "postgresql://u@h/db"],
    )
    with pytest.raises(SystemExit) as excinfo:
        kp.main()
    assert excinfo.value.code == 2
    out = capsys.readouterr().out
    assert "# role probe FAILED" in out, out
    assert called == [], "run() must not be reached when the probe fails"
    assert "coverage_denominator" not in out


def test_command_line_includes_script_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Luna FIX (PR #534, finding a): the provenance header's command line
    must include the script name, not just 'python' plus flags."""

    async def quiet_probe(live_dsn: str):  # noqa: ARG001
        return ["# role: rolname=x rolsuper=false"]

    async def stub_run(**kwargs):  # noqa: ARG001
        return {"coverage_denominator": None}

    monkeypatch.setattr(kp, "prove_live_readonly", quiet_probe)
    monkeypatch.setattr(kp, "run", stub_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "scripts/konzum_photos.py",
            "--live-dsn",
            "postgresql://u@h/db",
            "--shortfall-limit",
            "0",
        ],
    )
    kp.main()
    out = capsys.readouterr().out
    command_line = next(
        line for line in out.splitlines() if line.startswith("# command:")
    )
    assert "konzum_photos.py" in command_line, command_line


def test_denominator_linkage_footer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Luna FIX (PR #534, finding a): a run reporting coverage_denominator=42
    must emit a linkage line tying that value to the read-only eligible-EAN
    query."""

    async def quiet_probe(live_dsn: str):  # noqa: ARG001
        return ["# role: rolname=x rolsuper=false"]

    async def stub_run(**kwargs):  # noqa: ARG001
        return {"coverage_denominator": 42}

    monkeypatch.setattr(kp, "prove_live_readonly", quiet_probe)
    monkeypatch.setattr(kp, "run", stub_run)
    monkeypatch.setattr(
        sys, "argv", ["scripts/konzum_photos.py", "--live-dsn", "postgresql://u@h/db"]
    )
    kp.main()
    out = capsys.readouterr().out
    assert "# denominator linkage" in out, out
    assert "coverage_denominator=42" in out, out


def test_accepted_write_attempt_rolls_back_probe_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Luna FIX (PR #534, round-3 finding f): if PostgreSQL ACCEPTS the probe's
    CREATE TABLE (the session is not read-only), the statement must not
    persist in the live DB. prove_live_readonly must raise RuntimeError AND
    roll the surrounding transaction back so the accepted table is undone
    before main() exits 2."""

    class _StubConn:
        def __init__(self) -> None:
            self.executed: list[str] = []
            self.rollbacks = 0
            self.closed = False

        async def fetchrow(self, sql, *args, **kwargs):  # noqa: ANN001, ARG002
            return {
                "rolname": "cjena_rw",
                "rolsuper": False,
                "rolcreatedb": False,
                "rolcreaterole": False,
            }

        async def execute(self, sql, *args, **kwargs):  # noqa: ANN001, ARG002
            self.executed.append(sql)
            return "CREATE TABLE"  # the write is ACCEPTED

        def transaction(self):
            outer = self

            class _Tx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    if exc_type is not None:
                        outer.rollbacks += 1
                    return False

            return _Tx()

        async def close(self) -> None:
            self.closed = True

    stub = _StubConn()

    async def fake_connect(dsn, **kwargs):  # noqa: ANN001, ARG002
        return stub

    monkeypatch.setattr(kp.asyncpg, "connect", fake_connect)

    with pytest.raises(RuntimeError):
        asyncio.run(kp.prove_live_readonly("postgresql://u@h/db"))

    assert any("CREATE TABLE" in sql for sql in stub.executed), stub.executed
    assert stub.rollbacks == 1, (
        "the accepted probe write must be rolled back so _readonly_probe "
        f"does not persist (rollbacks={stub.rollbacks})"
    )
    assert stub.closed
