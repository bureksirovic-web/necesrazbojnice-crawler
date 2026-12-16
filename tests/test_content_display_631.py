"""cr#631 (ENRICH-WEB 4): display policy — rights × clearance × audience.

Proving command: uv run --no-sync pytest --noconftest -q tests/test_content_display_631.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.enrich.gate import Gate
from scripts.enrich.schema import RegisterError, validate_source
from service.content_display import DisplayPolicy, is_family_authenticated

REGISTER = Path(__file__).resolve().parents[1] / "data" / "enrich_sources.yaml"


def test_register_rights():
    policy = DisplayPolicy(REGISTER)
    assert policy.right("off") == "public"
    assert policy.right("konzum") == "family"
    assert policy.right("tommy") == "family"
    assert policy.right("zoocity") == "family"


def test_unknown_source_fails_closed():
    policy = DisplayPolicy(REGISTER)
    assert policy.right("mystery") == "none"
    d = policy.decide("mystery", "show_image", True)
    assert not d.allowed


def test_public_right_anonymous_allowed():
    policy = DisplayPolicy(REGISTER)
    d = policy.decide("off", "show_image", False)
    assert d.allowed


def test_family_right_needs_session():
    policy = DisplayPolicy(REGISTER)
    anon = policy.decide("konzum", "show_image", False)
    assert not anon.allowed
    assert "family session" in anon.reason
    fam = policy.decide("konzum", "show_image", True)
    assert fam.allowed


def test_none_right_never_served():
    g = Gate(
        [
            {
                "id": "x",
                "terms_verdict": "PERMITTED",
                "display_right": "none",
                "clearance": {"show_image": {"kind": "open-licence", "ref": "r"}},
            }
        ]
    )
    assert not g.can_display("x", "show_image", True).allowed
    assert not g.can_display("x", "show_image", False).allowed


def test_missing_clearance_denies_every_audience():
    g = Gate(
        [
            {
                "id": "y",
                "terms_verdict": "PERMITTED",
                "display_right": "family",
                "clearance": {},
            }
        ]
    )
    assert not g.can_display("y", "show_image", True).allowed
    assert not g.can_display("y", "show_image", False).allowed


def test_missing_display_right_never_implies_public():
    g = Gate([{"id": "z", "terms_verdict": "PERMITTED", "clearance": {}}])
    assert g.display_right("z") == "none"


def test_schema_validates_display_right_enum():
    base = {"id": "q", "terms_verdict": "PERMITTED"}
    validate_source({**base, "display_right": "public"})
    validate_source({**base, "display_right": "family"})
    validate_source({**base, "display_right": "none"})
    with pytest.raises(RegisterError, match="display_right"):
        validate_source({**base, "display_right": "everyone"})


def test_family_header_contract():
    assert is_family_authenticated({"x-cjena-family": "1"})
    assert not is_family_authenticated({"x-cjena-family": "0"})
    assert not is_family_authenticated({"x-cjena-family": "true"})
    assert not is_family_authenticated({})
    assert not is_family_authenticated({"x-cjena-family": " 1 "})


def test_cache_control_boundaries():
    policy = DisplayPolicy(REGISTER)
    assert policy.cache_control("off") == "public, max-age=86400"
    assert policy.cache_control("konzum") == "private, no-store"
    assert policy.cache_control("unknown") == "private, no-store"
