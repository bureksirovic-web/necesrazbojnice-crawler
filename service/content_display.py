"""cr#631 (ENRICH-WEB 4): shared display-policy adapter.

One place decides WHO may see a source's content (photos, label text):
the source's ``display_right`` from ``data/enrich_sources.yaml`` (an
audience ceiling, not a clearance) PLUS the existing per-use clearance
from :class:`scripts.enrich.gate.Gate`. Unknown sources, missing rights
and denied clearances fail closed.

Family session contract (documented in PR cr#667): the web proxy
(``web/app/api/v2/[...path]/route.ts``) must forward the header
``x-cjena-family: 1`` ONLY when the validated ``cjena_gate`` cookie is
present and `web/lib/family-gate.ts` `gateCookieValid` passes. The
API treats the header as family authentication only when its value is
exactly ``"1"``; malformed/missing/any other value is unauthenticated.
Header presence alone is never enough upstream of the proxy: the proxy
strips client-spoofable internal assertions by building headers from
scratch. A globally disabled web gate (FAMILY_GATE != "1") does NOT
grant family access here — the proxy simply never sends the header.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from scripts.enrich.gate import Gate
from scripts.enrich.registry import DEFAULT_REGISTER, registry

FAMILY_HEADER = "x-cjena-family"
FAMILY_HEADER_VALUE = "1"

PUBLIC_CACHE = "public, max-age=86400"
GATED_CACHE = "private, no-store"


class DisplayPolicy:
    """Display-right + clearance decisions for one register snapshot."""

    def __init__(self, register_path: Path = DEFAULT_REGISTER) -> None:
        self._reg = registry(register_path)
        self.gate = Gate(self._reg["sources"])

    def right(self, source: str) -> str:
        return self.gate.display_right(source)

    def decide(self, source: str, use: str, family_authenticated: bool):
        return self.gate.can_display(source, use, family_authenticated)

    def cache_control(self, source: str) -> str:
        """Gated responses (family/none) and their denials are private,
        no-store; public OFF content keeps the existing public caching."""
        return PUBLIC_CACHE if self.right(source) == "public" else GATED_CACHE


def is_family_authenticated(headers: Any) -> bool:
    """True only for the exact proxy-forwarded assertion (cr#631)."""
    try:
        value = headers.get(FAMILY_HEADER)
    except AttributeError:
        return False
    return value == FAMILY_HEADER_VALUE


def photo_license_for(source: str) -> str | None:
    from crawler.store.photo_store import license_for

    return license_for(source)
