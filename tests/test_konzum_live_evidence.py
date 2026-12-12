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
