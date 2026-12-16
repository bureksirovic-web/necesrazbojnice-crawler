"""cr#633 (ENRICH-WEB 6a): register loader facade."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from scripts.enrich.schema import DEFAULT_REGISTER, load_register


def registry(path: Path | None = None) -> dict[str, Any]:
    return load_register(path or DEFAULT_REGISTER)


__all__ = ["registry", "DEFAULT_REGISTER"]
