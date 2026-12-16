"""cr#633 (ENRICH-WEB 6a): purge with tombstone.

``purge_source`` first writes a durable tombstone (blocking re-import
until removed by hand), then removes the source's photos, thumbnails,
text, links and search-document entries under the configured storage
roots. Deletion is restricted to those roots; other sources are
preserved. Retries are idempotent; incomplete deletion is reported.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from scripts.enrich.schema import RegisterError

SUBDIRS = ("photos", "thumbnails", "text", "links")
_SOURCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _check_source(source_id: str) -> None:
    # Luna #665 r1: --source is joined into deletion paths; a value with
    # "../" would escape the configured roots. Restrict to a safe token.
    if not _SOURCE_RE.match(source_id):
        raise RegisterError(f"unsafe source id {source_id!r}")


def load_tombstones(path: Path) -> list[str]:
    if not Path(path).exists():
        return []
    data = yaml.safe_load(Path(path).read_text()) or {}
    tomb = data.get("tombstones", [])
    if not isinstance(tomb, list):
        raise RegisterError("tombstones must be a list")
    return [str(t) for t in tomb]


def write_tombstone(source_id: str, path: Path) -> None:
    ids = load_tombstones(path)
    if source_id not in ids:
        ids.append(source_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump({"tombstones": ids}, sort_keys=False))


def _remove_tree(p: Path) -> tuple[int, list[str]]:
    # Luna #665 r2: directory-removal failures are recorded, not swallowed —
    # a directory left behind (permissions, unexpected entry) makes the purge
    # report incomplete deletion.
    if not p.exists():
        return 0, []
    n = 0
    errors: list[str] = []
    for child in sorted(p.rglob("*"), reverse=True):
        if child.is_file():
            try:
                child.unlink()
                n += 1
            except OSError as exc:
                errors.append(f"{child}: {exc}")
        elif child.is_dir():
            try:
                child.rmdir()  # Luna #665 r1: nested dirs are removed too
            except OSError as exc:
                errors.append(f"{child}: {exc}")
    try:
        p.rmdir()
    except OSError as exc:
        errors.append(f"{p}: {exc}")
    return n, errors


def purge_source(source_id: str, roots: list[Path], tombstones: Path) -> dict[str, Any]:
    _check_source(source_id)
    # Tombstone FIRST: even a half-failed purge blocks re-import.
    write_tombstone(source_id, tombstones)
    removed = 0
    errors: list[str] = []
    for root in roots:
        root = Path(root)
        for sub in SUBDIRS:
            d = root / sub / source_id
            try:
                n, errs = _remove_tree(d)
                removed += n
                errors.extend(errs)
            except OSError as exc:
                errors.append(f"{d}: {exc}")
        # search-document entries: <root>/search/<source>.jsonl (and .json)
        for ext in (".jsonl", ".json"):
            f = root / "search" / f"{source_id}{ext}"
            try:
                if f.exists():
                    f.unlink()
                    removed += 1
            except OSError as exc:
                errors.append(f"{f}: {exc}")
    return {"source": source_id, "removed_files": removed, "errors": errors}
