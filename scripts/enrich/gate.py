"""cr#633 (ENRICH-WEB 6a): fail-closed clearance gate.

Every fetcher, content loader and photo/text route calls ``Gate.decide``
before acting. Rules:

- A use without an explicit clearance basis is refused. Bases never
  transfer between uses.
- ``FORBIDDEN`` and ``UNREAD`` (and missing verdicts) are never fetched:
  fail closed. ``SILENT``/``RESTRICTED``/``PERMITTED`` still need the
  per-use basis — "terms do not forbid it" is not a basis.
- Robots ``DISALLOWED`` blocks retrieval; ``UNREAD`` robots fails closed
  for retrieval too.
- ``owner-ruling`` bases are family-only: valid only when the call is
  family-scoped.
- Tombstones override every clearance and block re-import until removed
  by hand.
- Refused sources stay listed with their reason (``Gate.listing``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

USES = ("retrieve", "store", "show_text", "show_image")


@dataclass(frozen=True)
class SourceDecision:
    allowed: bool
    reason: str


class Gate:
    def __init__(
        self, sources: list[dict[str, Any]], tombstones: Iterable[str] = ()
    ) -> None:
        self._sources = {s["id"]: s for s in sources}
        self._tombstones = set(tombstones)

    def decide(
        self, source_id: str, use: str, family_only: bool = True
    ) -> SourceDecision:
        if use not in USES:
            return SourceDecision(False, f"unknown use {use!r}")
        if source_id not in self._sources:
            return SourceDecision(False, "source not in register (fail closed)")
        if source_id in self._tombstones:
            return SourceDecision(
                False,
                "source tombstoned; re-import blocked until the tombstone is removed by hand",
            )
        src = self._sources[source_id]
        verdict = src.get("terms_verdict")
        if verdict in (None, "UNREAD"):
            return SourceDecision(False, f"terms verdict {verdict!r}: fail closed")
        if verdict == "FORBIDDEN":
            return SourceDecision(False, "terms FORBIDDEN: never fetched")
        if use == "retrieve":
            robots = src.get("robots_verdict")
            if robots in (None, "UNREAD"):
                return SourceDecision(
                    False, f"robots verdict {robots!r}: retrieval fails closed"
                )
            if robots == "DISALLOWED":
                return SourceDecision(False, "robots DISALLOWED: retrieval blocked")
        basis = (src.get("clearance") or {}).get(use)
        if basis is None:
            return SourceDecision(False, f"no clearance basis for use {use!r}")
        kind = basis.get("kind")
        if kind == "owner-ruling" and not family_only:
            return SourceDecision(False, "owner-ruling basis is family-only")
        return SourceDecision(True, f"basis {kind} ({basis.get('ref')})")

    def display_right(self, source_id: str) -> str:
        """cr#631: the audience ceiling for a source. Unknown sources,
        missing rights and invalid configuration fail closed to "none"."""
        src = self._sources.get(source_id)
        if src is None:
            return "none"
        dr = src.get("display_right")
        return dr if dr in ("public", "family", "none") else "none"

    def can_display(
        self, source_id: str, use: str, family_authenticated: bool
    ) -> SourceDecision:
        """Display decision: the source's display right AND the per-use
        clearance both required. ``family`` right needs a valid family
        session; ``none`` is never served; a missing clearance denies
        every audience (cr#631 display-policy contract)."""
        right = self.display_right(source_id)
        if right == "none":
            return SourceDecision(False, "display right none: never served")
        if right == "family" and not family_authenticated:
            return SourceDecision(
                False, "family display right: family session required"
            )
        clearance = self.decide(source_id, use, family_only=(right == "family"))
        if not clearance.allowed:
            return SourceDecision(False, f"clearance: {clearance.reason}")
        return SourceDecision(True, f"display right {right}; {clearance.reason}")

    def listing(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for sid, src in self._sources.items():
            uses = {}
            for use in USES:
                d = self.decide(sid, use)
                uses[use] = {"allowed": d.allowed, "reason": d.reason}
            out[sid] = {
                "terms_verdict": src.get("terms_verdict"),
                "robots_verdict": src.get("robots_verdict"),
                "tombstoned": sid in self._tombstones,
                "uses": uses,
            }
        return out
