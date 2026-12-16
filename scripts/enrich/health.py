"""cr#634 (ENRICH-WEB 6b): morning halt + cap-ramp eligibility.

Consumes existing authoritative price-publish results READ-ONLY; never
infers success from HTTP 200, file existence or process exit. The halt is
sticky: later successful publishes, cooldown expiry and restarts cannot
clear it, and no worker-accessible clear flag exists — parent clearance
is a separate audited control outside worker authority.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.enrich.limits import NightLedger


@dataclass(frozen=True)
class PublishEvidence:
    """One authoritative publish result for a chain."""

    chain: str
    publish_id: str
    complete: bool
    fresh: bool
    coverage_ok: bool

    def qualifies(self) -> bool:
        return self.complete and self.fresh and self.coverage_ok


def load_publish_evidence(path: Path) -> list[PublishEvidence]:
    """Read the pipeline's own publish records (JSON list)."""
    data = json.loads(Path(path).read_text())
    out = []
    for row in data:
        out.append(
            PublishEvidence(
                chain=row["chain"],
                publish_id=row["publish_id"],
                complete=bool(row.get("complete")),
                fresh=bool(row.get("fresh")),
                coverage_ok=bool(row.get("coverage_ok")),
            )
        )
    return out


def morning_check(
    ledger: NightLedger, host: str, chain: str, evidence_path: Path
) -> dict[str, Any]:
    """Mark ``host`` halted when the chain crawled that night has an
    incomplete/stale/ambiguous publish. Sticky: once halted, nothing here
    un-halts. Returns the decision record."""
    evidence = load_publish_evidence(evidence_path)
    mine = [e for e in evidence if e.chain == chain]
    # Ambiguous (no records) halts too — fail closed.
    good = [e for e in mine if e.qualifies()]
    if not good:
        reason = f"no qualifying price publish for {chain} the night of {host}"
        ledger.halt_host(host, reason)
        return {"host": host, "halted": True, "reason": reason}
    # Luna #666 r2: latest = last in file order (the publish sequence),
    # not max-by-id — string ordering puts "pub-9" after "pub-10".
    latest = good[-1]
    ledger.set_exposure(host, latest.publish_id)
    return {"host": host, "halted": False, "exposure": latest.publish_id}


def ramp_eligible(
    ledger: NightLedger, host: str, chain: str, evidence_path: Path
) -> bool:
    """Cap rises only after that chain's NEXT publish following the
    exposure: the exposure id must be present and a NEWER qualifying
    publish for the same chain must exist. Each qualifying publish id is
    consumed once (ramp_evidence column)."""
    evidence = load_publish_evidence(evidence_path)
    # File order is the publish sequence; string-sorting ids would put
    # "pub-10" before "pub-9" (Luna #666 r1).
    mine = [e for e in evidence if e.chain == chain and e.qualifies()]
    if not mine:
        return False
    # The ledger stores the consumed exposure per host-night; a ramp is
    # eligible when a qualifying publish newer than the exposure exists.

    row = ledger._host_row(host, ledger._night(ledger._clock()))
    if row is None:
        return False
    exposure = row["exposure_id"]
    if row["ramp_evidence"]:
        return False  # consumed once
    # "Newer" is positional in the publish sequence, not a string compare
    # (Luna #666 r1: "pub-10" < "pub-9" lexicographically).
    idx = next((i for i, e in enumerate(mine) if e.publish_id == exposure), None)
    if idx is None:
        return False  # exposure not in the chain's qualifying sequence
    newer = mine[idx + 1 :]
    if not newer:
        return False
    ledger._conn.execute(
        "UPDATE hosts SET cap = ?, ramp_evidence = ? WHERE host = ? AND night_date = ?",
        (int(row["cap"] * 1.5), mine[-1].publish_id, host, row["night_date"]),
    )
    ledger._conn.commit()
    return True
