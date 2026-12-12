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

import json
from pathlib import Path


def test_live_coverage_evidence() -> None:
    log = Path("evidence/konzum-307/live-run.log").read_text()
    denominator = json.loads(log[log.index("\n{") + 1 :])["coverage_denominator"]
    assert isinstance(denominator, int) and denominator > 0, denominator


def test_live_evidence_carries_provenance() -> None:
    """Luna re-review BLOCK r2 (PR #483, head c6c15f9c): the artifact shows a
    positive denominator but does not demonstrate that the live query
    produced those values or that the DSN was read-only. The evidence log
    must carry a provenance header: the command, the UTC timestamp, the DSN
    source (env var name, never the value), the connected role's attributes
    from pg_roles, and a server-enforced read-only proof (write attempt
    rejected)."""
    log = Path("evidence/konzum-307/live-run.log").read_text()
    assert "# live-run provenance" in log, "missing provenance header"
    assert "# command:" in log, "missing the command that produced the numbers"
    assert "# generated:" in log, "missing generation timestamp"
    assert "CJENA_RO_DSN" in log, "missing DSN source (env var name)"
    assert "rolsuper=false" in log, "missing role attributes (read-only proof)"
    assert "write attempt -> ReadOnlySQLTransactionError" in log, (
        "missing server-enforced read-only proof"
    )
