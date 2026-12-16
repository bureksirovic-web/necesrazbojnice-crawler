"""cr#633 (ENRICH-WEB 6a): fail-closed clearance gate.

Proving command: uv run pytest --noconftest tests/test_enrich_gate.py
"""

from __future__ import annotations

import copy
from typing import Any

from scripts.enrich.gate import Gate, SourceDecision

BASE: dict[str, Any] = {
    "id": "off",
    "terms_url": "https://example.org/terms",
    "saved_copy_path": "terms/off.md",
    "saved_copy_sha256": "b" * 64,
    "quoted_clause": "Free to retrieve and store.",
    "terms_date": "2026-12-15",
    "robots_verdict": "ALLOWED",
    "terms_verdict": "PERMITTED",
    "clearance": {
        "retrieve": {"kind": "open-licence", "ref": "ODbL-1.0"},
        "store": {"kind": "open-licence", "ref": "ODbL-1.0"},
        "show_text": {"kind": "open-licence", "ref": "ODbL-1.0"},
        "show_image": {"kind": "open-licence", "ref": "ODbL-1.0"},
    },
}

USES = ["retrieve", "store", "show_text", "show_image"]


def gate_for(source=None, tombstones=()):
    return Gate([source if source is not None else copy.deepcopy(BASE)], tombstones)


def test_every_use_allowed_with_bases():
    g = gate_for()
    for use in USES:
        d: SourceDecision = g.decide("off", use)
        assert d.allowed, (use, d.reason)


def test_missing_basis_refuses_that_use_only():
    src = copy.deepcopy(BASE)
    src["clearance"]["show_image"] = None
    g = gate_for(src)
    assert g.decide("off", "show_image").allowed is False
    assert g.decide("off", "retrieve").allowed


def test_terms_silent_is_not_a_basis():
    src = copy.deepcopy(BASE)
    src["terms_verdict"] = "SILENT"
    g = gate_for(src)
    # "terms do not forbid it" is never a basis: SILENT + no explicit basis
    # still refuses; with an explicit basis the basis carries the use.
    assert g.decide("off", "retrieve").allowed
    src2 = copy.deepcopy(BASE)
    src2["terms_verdict"] = "SILENT"
    src2["clearance"]["retrieve"] = None
    assert not gate_for(src2).decide("off", "retrieve").allowed


def test_forbidden_never_fetched():
    src = copy.deepcopy(BASE)
    src["terms_verdict"] = "FORBIDDEN"
    g = gate_for(src)
    assert not g.decide("off", "retrieve").allowed


def test_unread_fails_closed():
    src = copy.deepcopy(BASE)
    src["terms_verdict"] = "UNREAD"
    assert not gate_for(src).decide("off", "retrieve").allowed
    src2 = copy.deepcopy(BASE)
    src2["terms_verdict"] = None
    assert not gate_for(src2).decide("off", "store").allowed


def test_robots_disallowed_blocks_retrieval_only():
    src = copy.deepcopy(BASE)
    src["robots_verdict"] = "DISALLOWED"
    g = gate_for(src)
    assert not g.decide("off", "retrieve").allowed
    assert g.decide("off", "show_text").allowed


def test_owner_ruling_is_family_only():
    src = copy.deepcopy(BASE)
    src["clearance"]["show_image"] = {
        "kind": "owner-ruling",
        "ref": "2026-12-15",
        "scope": "family",
    }
    g = gate_for(src)
    assert g.decide("off", "show_image").allowed
    assert not g.decide("off", "show_image", family_only=False).allowed


def test_tombstone_overrides_everything():
    g = gate_for(tombstones=("off",))
    for use in USES:
        assert not g.decide("off", use).allowed


def test_unknown_source_fails_closed():
    g = gate_for()
    assert not g.decide("nope", "retrieve").allowed


def test_refused_sources_stay_listed_with_reason():
    src = copy.deepcopy(BASE)
    src["terms_verdict"] = "FORBIDDEN"
    g = gate_for(src)
    listing = g.listing()
    assert listing["off"]["terms_verdict"] == "FORBIDDEN"
    assert not listing["off"]["uses"]["retrieve"]["allowed"]
    assert listing["off"]["uses"]["retrieve"]["reason"]
