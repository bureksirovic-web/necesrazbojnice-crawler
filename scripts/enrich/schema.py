"""cr#633 (ENRICH-WEB 6a): source register schema + loader.

One entry per enrichment source in ``data/enrich_sources.yaml``. Verdicts
and clearance bases are entered by the parent only; the lane seeds
placeholder rows. Validation is strict: unknown fields, duplicate ids,
malformed dates/hashes and invalid enums are rejected. Explicit
placeholder rows (null fields) are valid records but the gate denies
their use until filled.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

TERMS_VERDICTS = {"PERMITTED", "SILENT", "RESTRICTED", "FORBIDDEN", "UNREAD"}
ROBOTS_VERDICTS = {"ALLOWED", "DISALLOWED", "UNREAD"}
USE_KINDS = {"retrieve", "store", "show_text", "show_image"}
BASIS_KINDS = {"open-licence", "written-permission", "owner-ruling", "legal-opinion"}
# cr#631 (ENRICH-WEB 4): display right is an audience ceiling, not a
# clearance. Missing/unknown never implies public (fail closed to "none").
DISPLAY_RIGHTS = {"public", "family", "none"}

_TOP_FIELDS = {
    "id",
    "terms_url",
    "saved_copy_path",
    "saved_copy_sha256",
    "quoted_clause",
    "terms_date",
    "robots_verdict",
    "terms_verdict",
    "clearance",
    "display_right",
}
_BASIS_FIELDS = {"kind", "ref", "scope"}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class RegisterError(ValueError):
    """Raised when the register or a source row is invalid."""


def validate_source(row: dict[str, Any]) -> None:
    unknown = set(row) - _TOP_FIELDS
    if unknown:
        raise RegisterError(f"unknown fields: {sorted(unknown)}")
    if not isinstance(row.get("id"), str) or not row["id"].strip():
        raise RegisterError("id must be a non-empty string")
    if row.get("saved_copy_sha256") is not None and not _SHA256_RE.match(
        str(row["saved_copy_sha256"])
    ):
        raise RegisterError(f"{row['id']}: saved_copy_sha256 must be 64 hex chars")
    if row.get("terms_date") is not None and not _DATE_RE.match(str(row["terms_date"])):
        raise RegisterError(f"{row['id']}: terms_date must be YYYY-MM-DD")
    if (
        row.get("robots_verdict") is not None
        and row["robots_verdict"] not in ROBOTS_VERDICTS
    ):
        raise RegisterError(
            f"{row['id']}: bad robots_verdict {row['robots_verdict']!r}"
        )
    if (
        row.get("terms_verdict") is not None
        and row["terms_verdict"] not in TERMS_VERDICTS
    ):
        raise RegisterError(f"{row['id']}: bad terms_verdict {row['terms_verdict']!r}")
    dr = row.get("display_right")
    if dr is not None and dr not in DISPLAY_RIGHTS:
        raise RegisterError(f"{row['id']}: bad display_right {dr!r}")
    clearance = row.get("clearance")
    if clearance is None:
        return
    if not isinstance(clearance, dict):
        raise RegisterError(f"{row['id']}: clearance must be a mapping")
    unknown_uses = set(clearance) - USE_KINDS
    if unknown_uses:
        raise RegisterError(
            f"{row['id']}: unknown clearance uses {sorted(unknown_uses)}"
        )
    for use, basis in clearance.items():
        if basis is None:
            continue
        if not isinstance(basis, dict):
            raise RegisterError(f"{row['id']}.{use}: basis must be a mapping or null")
        unknown_basis = set(basis) - _BASIS_FIELDS
        if unknown_basis:
            raise RegisterError(
                f"{row['id']}.{use}: unknown basis fields {sorted(unknown_basis)}"
            )
        if basis.get("kind") not in BASIS_KINDS:
            raise RegisterError(
                f"{row['id']}.{use}: bad basis kind {basis.get('kind')!r}"
            )
        if not basis.get("ref"):
            raise RegisterError(f"{row['id']}.{use}: basis needs a ref")
        if basis["kind"] == "owner-ruling" and basis.get("scope") != "family":
            raise RegisterError(
                f"{row['id']}.{use}: owner-ruling requires scope 'family'"
            )


def load_register(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict):
        raise RegisterError("register must be a mapping")
    if data.get("schema_version") != 1:
        raise RegisterError("schema_version must be 1")
    sources = data.get("sources")
    if not isinstance(sources, list):
        raise RegisterError("sources must be a list")
    seen: set[str] = set()
    for row in sources:
        validate_source(row)
        if row["id"] in seen:
            raise RegisterError(f"duplicate source id {row['id']!r}")
        seen.add(row["id"])
    return data


DEFAULT_REGISTER = Path(__file__).resolve().parents[2] / "data" / "enrich_sources.yaml"
