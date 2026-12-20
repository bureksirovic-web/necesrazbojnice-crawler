"""cr#633 (ENRICH-WEB 6a): source register schema validation.

Proving command: uv run pytest --noconftest tests/test_enrich_schema.py
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.enrich.schema import RegisterError, load_register, validate_source

FIXTURE = Path(__file__).parent / "fixtures" / "enrich" / "enrich_sources.yaml"

VALID: dict[str, Any] = {
    "id": "off",
    "terms_url": "https://world.openfoodfacts.org/terms-of-use",
    "saved_copy_path": "terms/off-2026-12-15.md",
    "saved_copy_sha256": "a" * 64,
    "quoted_clause": "You are free to retrieve, store and show the data.",
    "terms_date": "2026-12-15",
    "robots_verdict": "ALLOWED",
    "terms_verdict": "PERMITTED",
    "clearance": {
        "retrieve": {"kind": "open-licence", "ref": "ODbL-1.0"},
        "store": {"kind": "open-licence", "ref": "ODbL-1.0"},
        "show_text": {"kind": "open-licence", "ref": "ODbL-1.0"},
        "show_image": {"kind": "owner-ruling", "ref": "2026-12-15", "scope": "family"},
    },
}


def test_valid_record_passes():
    validate_source(dict(VALID))


def test_placeholder_record_passes_validation_but_is_incomplete():
    row = {k: None for k in VALID}
    row["id"] = "placeholder-source"
    validate_source(row)


def test_unknown_field_rejected():
    row = dict(VALID)
    row["surprise"] = 1
    with pytest.raises(RegisterError):
        validate_source(row)


def test_duplicate_ids_rejected():
    data = {"schema_version": 1, "sources": [dict(VALID), dict(VALID)]}
    path = FIXTURE.parent / "dup.yaml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(RegisterError, match="duplicate"):
        load_register(path)
    path.unlink()


def test_bad_enum_rejected():
    row = dict(VALID)
    row["terms_verdict"] = "MAYBE"
    with pytest.raises(RegisterError):
        validate_source(row)


def test_bad_sha256_rejected():
    row = dict(VALID)
    row["saved_copy_sha256"] = "nothex"
    with pytest.raises(RegisterError):
        validate_source(row)


def test_bad_date_rejected():
    row = dict(VALID)
    row["terms_date"] = "yesterday"
    with pytest.raises(RegisterError):
        validate_source(row)


def test_bad_basis_kind_rejected():
    row = dict(VALID)
    row["clearance"] = {"retrieve": {"kind": "vibes", "ref": "x"}}
    with pytest.raises(RegisterError):
        validate_source(row)


def test_fixture_register_loads():
    reg = load_register(FIXTURE)
    assert reg["schema_version"] == 1
    assert isinstance(reg["sources"], list)
