"""cr#607 (SCAN S4·D, stage 1): one grocery chain list in both repos.

The crawler's ``data/grocery_scope.yaml`` is the source of truth; the web's
``ops/oracle/grocery_chains.json`` is generated from it (hr#1764 / cr#607).
Validation lives in the production loader ``service/grocery_scope.py`` — the
facts classification (``scripts/ai0/kind_rules.py``) and the CI parity check
both load the scope through it, so malformed input is rejected everywhere.

The web JSON is pinned as a fixture (``tests/fixtures/grocery_chains_web.json``
= a snapshot of web main's ``ops/oracle/grocery_chains.json``); the fixture is
refreshed in the web-side reconciliation PR (hr#1764), which regenerates the
JSON from this YAML. ``CJENA_WEB_GROCERY_JSON`` may point at a live copy for a
local cross-repo drift check (CI does not set it: the crawler token cannot read
the private web repo).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from service.grocery_scope import load_grocery_scope

HERE = Path(__file__).resolve().parent
YAML_PATH = HERE.parent / "data" / "grocery_scope.yaml"
FIXTURE = HERE / "fixtures" / "grocery_chains_web.json"


def test_real_scope_loads_and_matches_web_json():
    chains = load_grocery_scope(YAML_PATH)
    override = os.environ.get("CJENA_WEB_GROCERY_JSON")
    web_path = Path(override) if override else FIXTURE
    web = json.loads(web_path.read_text(encoding="utf-8"))
    # sorted equality: the two lists describe the same grocery scope
    assert sorted(chains) == sorted(web), (
        sorted(set(chains) - set(web)),
        sorted(set(web) - set(chains)),
    )
    # 29 unique codes, no duplicates even when the sets match
    assert len(chains) == 29
    assert len(set(chains)) == len(chains), "duplicate chain codes"
    # ruling 5 / stage-1 fix: Boso, NTL and Stridon must be present
    for code in ("boso", "ntl", "stridon"):
        assert code in chains, f"{code} missing from grocery scope"
    # ruling 4: fuel/kiosk chains absent
    for code in ("ina", "inovine"):
        assert code not in chains, f"{code} must not be in the grocery scope"


def test_real_scope_is_deterministic():
    # Loading the source twice yields the identical ordered list.
    assert load_grocery_scope(YAML_PATH) == load_grocery_scope(YAML_PATH)


def _write(tmp_path: Path, doc) -> Path:
    p = tmp_path / "grocery_scope.yaml"
    p.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return p


def test_loader_rejects_malformed_yaml(tmp_path):
    good = load_grocery_scope(YAML_PATH)

    # happy path: the real file validates through the production loader
    assert load_grocery_scope(_write(tmp_path, {"grocery_chains": good})) == good

    # duplicate codes
    p = _write(tmp_path, {"grocery_chains": good + [good[0]]})
    with pytest.raises(ValueError, match="duplicate"):
        load_grocery_scope(p)

    # missing key
    p = _write(tmp_path, {"other": good})
    with pytest.raises(ValueError, match="grocery_chains"):
        load_grocery_scope(p)

    # non-list value
    p = _write(tmp_path, {"grocery_chains": "boso"})
    with pytest.raises(ValueError, match="list"):
        load_grocery_scope(p)

    # non-string entry
    p = _write(tmp_path, {"grocery_chains": good + [123]})
    with pytest.raises(ValueError, match="strings"):
        load_grocery_scope(p)

    # non-dict document
    p = _write(tmp_path, ["boso", "lidl"])
    with pytest.raises(ValueError, match="grocery_chains"):
        load_grocery_scope(p)

    # malformed YAML syntax -> ValueError, not yaml.YAMLError
    p = tmp_path / "grocery_scope.yaml"
    p.write_text("grocery_chains: [boso, lidl\n  - broken", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid YAML"):
        load_grocery_scope(p)

    # missing file -> ValueError, not FileNotFoundError (Luna PR #609 round 4)
    with pytest.raises(ValueError, match="cannot be read"):
        load_grocery_scope(tmp_path / "no-such-scope.yaml")


if __name__ == "__main__":
    test_real_scope_loads_and_matches_web_json()
    test_real_scope_is_deterministic()
    print("grocery_scope tests OK")
