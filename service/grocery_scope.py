"""Production loader for the grocery chain scope (cr#607, SCAN S4·D).

``data/grocery_scope.yaml`` is the source of truth for the grocery scope
(epic cr#577 ruling 4: registry grocery chains minus pet/fuel/kiosk; ruling 5:
Boso and NTL must be present). Every consumer — the facts classification
(``scripts/ai0/kind_rules.py``) and the CI parity check — loads the scope
through ``load_grocery_scope`` so malformed input is rejected the same way
everywhere.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
DEFAULT_PATH = REPO / "data" / "grocery_scope.yaml"


def load_grocery_scope(path: Path = DEFAULT_PATH) -> list[str]:
    """Load and validate the grocery scope; raise ValueError on malformed input."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"grocery_scope.yaml cannot be read: {exc}") from exc
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"grocery_scope.yaml is not valid YAML: {exc}") from exc
    if not isinstance(doc, dict) or "grocery_chains" not in doc:
        raise ValueError("grocery_scope.yaml is missing the grocery_chains key")
    chains = doc["grocery_chains"]
    if not isinstance(chains, list):
        raise ValueError("grocery_chains must be a list")
    if not all(isinstance(c, str) for c in chains):
        raise ValueError("grocery_chains must contain only strings")
    if len(set(chains)) != len(chains):
        raise ValueError("grocery_chains contains duplicate codes")
    return chains
