"""cr#633 (ENRICH-WEB 6a): purge with tombstone.

Proving command: uv run pytest --noconftest tests/test_enrich_purge.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.enrich.purge import load_tombstones, purge_source, write_tombstone


def _mk(root: Path) -> None:
    for rel in (
        "photos/off/1.jpg",
        "thumbnails/off/1.webp",
        "text/off/1.txt",
        "links/off/1.json",
        "search/off.jsonl",
        "photos/konzum/2.jpg",
        "text/konzum/2.txt",
    ):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")


def test_purge_removes_source_files_and_preserves_others(tmp_path):
    root = tmp_path / "store"
    _mk(root)
    tomb = tmp_path / "tombstones.yaml"
    res = purge_source("off", roots=[root], tombstones=tomb)
    assert res["removed_files"] >= 5
    assert not (root / "photos" / "off").exists()
    assert not (root / "text" / "off").exists() or not list(
        (root / "text").glob("off*")
    )
    assert not (root / "search" / "off.jsonl").exists()
    assert (root / "photos" / "konzum" / "2.jpg").exists()
    assert "off" in load_tombstones(tomb)


def test_purge_is_idempotent(tmp_path):
    root = tmp_path / "store2"
    (root / "photos" / "off" / "1.jpg").parent.mkdir(parents=True)
    (root / "photos" / "off" / "1.jpg").write_text("x")
    tomb = tmp_path / "t2.yaml"
    purge_source("off", roots=[root], tombstones=tomb)
    res2 = purge_source("off", roots=[root], tombstones=tomb)
    assert res2["removed_files"] == 0
    assert "off" in load_tombstones(tomb)


def test_tombstone_blocks_reimport_until_removed_by_hand(tmp_path):
    root = tmp_path / "store3"
    root.mkdir()
    tomb = tmp_path / "t3.yaml"
    write_tombstone("off", tomb)
    from scripts.enrich.gate import Gate

    src = {
        "id": "off",
        "terms_url": "u",
        "saved_copy_path": "p",
        "saved_copy_sha256": "c" * 64,
        "quoted_clause": "q",
        "terms_date": "2026-12-15",
        "robots_verdict": "ALLOWED",
        "terms_verdict": "PERMITTED",
        "clearance": {
            u: {"kind": "open-licence", "ref": "r"}
            for u in ["retrieve", "store", "show_text", "show_image"]
        },
    }
    g = Gate([src], tombstones=load_tombstones(tomb))
    assert not g.decide("off", "retrieve").allowed
    # hand-removal unblocks
    tomb.unlink()
    g2 = Gate([src], tombstones=())
    assert g2.decide("off", "retrieve").allowed


def test_purge_unknown_source_with_no_files_still_tombstones(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    tomb = tmp_path / "t4.yaml"
    res = purge_source("ghost", roots=[root], tombstones=tomb)
    assert res["removed_files"] == 0
    assert "ghost" in load_tombstones(tomb)


def test_traversal_source_id_rejected(tmp_path):
    from scripts.enrich.schema import RegisterError

    root = tmp_path / "store5"
    (root / "photos" / "victim").mkdir(parents=True)
    (root / "photos" / "victim" / "keep.jpg").write_text("x")
    tomb = tmp_path / "t5.yaml"
    with pytest.raises(RegisterError, match="unsafe"):
        purge_source("../photos/victim", roots=[root], tombstones=tomb)
    assert (root / "photos" / "victim" / "keep.jpg").exists()


def test_nested_directories_removed_fully(tmp_path):
    root = tmp_path / "store6"
    deep = root / "text" / "off" / "sub" / "deeper"
    deep.mkdir(parents=True)
    (deep / "note.txt").write_text("x")
    tomb = tmp_path / "t6.yaml"
    res = purge_source("off", roots=[root], tombstones=tomb)
    assert res["removed_files"] == 1
    assert res["errors"] == []
    assert not (root / "text" / "off").exists()


def test_unremovable_directory_is_reported_not_swallowed(tmp_path):
    # Luna #665 r2: a directory that cannot be removed (here: no write
    # permission, so unlink and rmdir fail) makes the purge report errors.
    import os

    root = tmp_path / "store7"
    locked = root / "text" / "off" / "locked"
    locked.mkdir(parents=True)
    (locked / "file.txt").write_text("x")
    os.chmod(locked, 0o555)
    tomb = tmp_path / "t7.yaml"
    res = purge_source("off", roots=[root], tombstones=tomb)
    assert res["errors"], res
    os.chmod(locked, 0o755)
