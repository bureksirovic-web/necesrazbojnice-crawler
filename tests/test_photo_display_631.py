"""cr#631 (ENRICH-WEB 4): photo route — row-first authorisation, hash
verification, 12-combination matrix (right × session × size).

Proving command: uv run --no-sync pytest --noconftest -q tests/test_photo_display_631.py
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import service.routers.v2 as v2mod
from service.config import settings


def _png_bytes() -> bytes:
    """A tiny real PNG so PIL/hash checks behave like stored bytes."""
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


EAN = "9008700124195"
FAMILY = {"x-cjena-family": "1"}


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class StubDB:
    """Row-first product_photo stub: rows carry the files' real hashes."""

    def __init__(self, root: Path, rows: list[dict]):
        self.root = Path(root)
        self.rows = rows

    def _enrich(self, ean: str) -> list[dict]:
        out = []
        for r in self.rows:
            r = dict(r)
            orig = (
                self.root / r["original_rel"]
                if r.get("original_rel")
                else self.root / r["source"] / f"{ean}.png"
            )
            thumb = (
                self.root / r["thumb_rel"]
                if r.get("thumb_rel")
                else self.root / "thumb" / r["source"] / f"{ean}.webp"
            )
            r.setdefault("sha256", _sha(orig) if orig.is_file() else "")
            r.setdefault("thumb_sha256", _sha(thumb) if thumb.is_file() else "")
            out.append(r)
        return out

    async def fetch(self, query: str, ean: str) -> list[dict]:
        return self._enrich(ean)


@pytest.fixture
def client(monkeypatch, tmp_path):
    from service.ratelimit import SlidingWindowRateLimiter

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))
    monkeypatch.setattr(settings, "photo_root", str(tmp_path))
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    return TestClient(app), tmp_path


def _seed(tmp_path: Path, source: str, data: bytes | None = None) -> None:
    data = data if data is not None else _png_bytes()
    d = tmp_path / source
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{EAN}.png").write_bytes(data)
    t = tmp_path / "thumb" / source
    t.mkdir(parents=True, exist_ok=True)
    (t / f"{EAN}.webp").write_bytes(data)


def _db(monkeypatch, tmp_path, rows):
    monkeypatch.setattr(v2mod, "_v2db", lambda: StubDB(tmp_path, rows))


OFF_ROW = {"source": "off", "licence": "CC-BY-SA"}
SHOP_ROW = {"source": "konzum", "licence": "proprietary"}


def test_twelve_combinations(client, monkeypatch, tmp_path):
    """3 rights × 2 session states × 2 sizes."""
    c, root = client
    _seed(root, "off")
    _seed(root, "konzum")
    _seed(root, "tommy")
    # none-right source: zoocity row with display right none — register it.
    _db(
        monkeypatch,
        root,
        [OFF_ROW, SHOP_ROW, {"source": "tommy", "licence": "proprietary"}],
    )
    # off = public: both sessions, both sizes -> 200
    for size in ("thumb", "full"):
        assert (
            c.get(f"/v2/products/{EAN}/photo", params={"size": size}).status_code == 200
        )
        assert (
            c.get(
                f"/v2/products/{EAN}/photo", params={"size": size}, headers=FAMILY
            ).status_code
            == 200
        )
    # konzum = family: anonymous 404, family 200
    _db(monkeypatch, root, [SHOP_ROW])
    for size in ("thumb", "full"):
        assert (
            c.get(f"/v2/products/{EAN}/photo", params={"size": size}).status_code == 404
        )
        r = c.get(f"/v2/products/{EAN}/photo", params={"size": size}, headers=FAMILY)
        assert r.status_code == 200
        assert r.headers["cache-control"] == "private, no-store"
    # tommy registered family; make a none-right source via an unregistered
    # source id in the register file is not possible here — use an EAN with
    # only a row whose source is not in the register: fails closed to none.
    _db(monkeypatch, root, [{"source": "ghost", "licence": "x"}])
    for size in ("thumb", "full"):
        assert (
            c.get(f"/v2/products/{EAN}/photo", params={"size": size}).status_code == 404
        )
        assert (
            c.get(
                f"/v2/products/{EAN}/photo", params={"size": size}, headers=FAMILY
            ).status_code
            == 404
        )


def test_response_hash_equals_indexed_sha(client, monkeypatch, tmp_path):
    c, root = client
    data = _png_bytes()
    _seed(root, "off", data)
    _db(monkeypatch, root, [OFF_ROW])
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 200
    assert hashlib.sha256(r.content).hexdigest() == _sha(root / "off" / f"{EAN}.png")
    rt = c.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert hashlib.sha256(rt.content).hexdigest() == _sha(
        root / "thumb" / "off" / f"{EAN}.webp"
    )


def test_corrupt_asset_404_not_served(client, monkeypatch, tmp_path):
    c, root = client
    _seed(root, "off")
    _db(monkeypatch, root, [OFF_ROW])
    # Snapshot the indexed hash, then corrupt the file: the row's sha256
    # no longer matches the served bytes.
    indexed = _sha(root / "off" / f"{EAN}.png")
    (root / "off" / f"{EAN}.png").write_bytes(b"corrupted")
    monkeypatch.setattr(
        v2mod, "_v2db", lambda: StubDB(root, [{**OFF_ROW, "sha256": indexed}])
    )
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 404


def test_off_row_never_authorises_shop_bytes(client, monkeypatch, tmp_path):
    """An indexed OFF row with a MISSING OFF file 404s — it must never fall
    back to the shop file for the same EAN (cr#631 leak regression)."""
    c, root = client
    _seed(root, "konzum")
    _db(monkeypatch, root, [OFF_ROW, SHOP_ROW])
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 404


def test_missing_thumb_metadata_fails_closed(client, monkeypatch, tmp_path):
    c, root = client
    d = root / "off"
    d.mkdir(parents=True)
    (d / f"{EAN}.png").write_bytes(_png_bytes())
    _db(monkeypatch, root, [OFF_ROW])
    # No thumb file: thumb_sha256 empty -> 404 (backfill pending).
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert r.status_code == 404


def test_public_off_cache_unchanged(client, monkeypatch, tmp_path):
    c, root = client
    _seed(root, "off")
    _db(monkeypatch, root, [OFF_ROW])
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.headers["cache-control"] == "public, max-age=86400"
    assert r.headers["x-photo-licence"] == "CC-BY-SA"


def test_invalid_session_is_anonymous(client, monkeypatch, tmp_path):
    c, root = client
    _seed(root, "konzum")
    _db(monkeypatch, root, [SHOP_ROW])
    for bad in ("0", "true", " 1 ", ""):
        r = c.get(
            f"/v2/products/{EAN}/photo",
            params={"size": "full"},
            headers={"x-cjena-family": bad},
        )
        assert r.status_code == 404


def test_denials_are_private_no_store(client, monkeypatch, tmp_path):
    """Gated and denied responses (including 404s) are private, no-store
    (Luna r1 finding 3)."""
    c, root = client
    _seed(root, "konzum")
    _db(monkeypatch, root, [SHOP_ROW])
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 404
    assert r.headers["cache-control"] == "private, no-store"
    # no rows at all -> also denied-cache
    _db(monkeypatch, root, [])
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 404
    assert r.headers["cache-control"] == "private, no-store"


def test_single_row_selection_no_fallthrough(client, monkeypatch, tmp_path):
    """The SELECTED row is the only authority: OFF row selected, its file
    missing -> 404 even though the shop row has bytes (Luna r1 finding 1)."""
    c, root = client
    _seed(root, "konzum")
    _db(monkeypatch, root, [OFF_ROW, SHOP_ROW])
    # No OFF file on disk -> selected OFF row has no asset -> 404.
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 404
    assert r.headers["cache-control"] == "private, no-store"


def test_row_exact_asset_via_rel(client, monkeypatch, tmp_path):
    """Luna r2 finding 1: the row's indexed relpath is the exact asset —
    with two same-source files, the row's rel decides which bytes serve."""
    c, root = client
    png = _png_bytes()
    d = root / "off"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{EAN}.png").write_bytes(png)
    (d / f"{EAN}.jpg").write_bytes(b"other-bytes-jpg")
    (root / "thumb" / "off").mkdir(parents=True, exist_ok=True)
    (root / "thumb" / "off" / f"{EAN}.webp").write_bytes(png)
    monkeypatch.setattr(
        v2mod,
        "_v2db",
        lambda: StubDB(
            root,
            [
                {
                    **OFF_ROW,
                    "original_rel": f"off/{EAN}.jpg",
                    "thumb_rel": f"thumb/off/{EAN}.webp",
                }
            ],
        ),
    )
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 200
    assert r.content == b"other-bytes-jpg"


def test_rel_pointing_at_missing_file_404(client, monkeypatch, tmp_path):
    """A rel whose file is missing is that row's missing asset — no glob
    fallback to another same-source file."""
    c, root = client
    d = root / "off"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{EAN}.png").write_bytes(_png_bytes())
    monkeypatch.setattr(
        v2mod,
        "_v2db",
        lambda: StubDB(root, [{**OFF_ROW, "original_rel": f"off/{EAN}.gone"}]),
    )
    r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 404


def test_read_failure_is_404_not_500(client, monkeypatch, tmp_path):
    """Luna r2 finding 2: an unreadable file (permission revoked after
    indexing) is the contract's 404 with private, no-store."""
    c, root = client
    d = root / "off"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{EAN}.png"
    f.write_bytes(_png_bytes())
    f.chmod(0o000)
    try:
        _db(monkeypatch, root, [OFF_ROW])
        r = c.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
        assert r.status_code == 404
        assert r.headers["cache-control"] == "private, no-store"
    finally:
        f.chmod(0o644)


def test_wildcard_ean_rejected(client, monkeypatch, tmp_path):
    c, root = client
    _seed(root, "off")
    _db(monkeypatch, root, [OFF_ROW])
    assert c.get("/v2/products/*/photo").status_code == 404
