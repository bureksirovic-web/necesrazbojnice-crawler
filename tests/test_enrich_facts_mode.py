"""Tests for scripts/ai0/enrich_batch.py --mode facts (cjena-crawler#583).

The facts mode is the slim Qwen residue runner (epic cr#577 scope v2):
leaf id + confidence only, 20 names per request, residue ordered by the
number of distinct available open (chain_product_id, store_id) offers in
the three gate towns (djakovo, zagreb, drenje-2), descending count,
ascending product_id. Non-EAN rows travel by product_id, never EAN.

Everything here is offline: the engine gate and the clock are
monkeypatched (as in tests/ai0/test_enrich_batch.py), ``_post_completion``
is patched to reply with ordered ``{"leaf_id", "confidence"}`` objects in
an array, and the offer counts are injected — the frozen snapshot is never
touched from tests.
"""

from __future__ import annotations

import asyncio
import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.ai0 import enrich_batch

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

FACTOR: dict[str, Any] = {"leaf_id": "voce.banane", "confidence": 0.95}

LEAF_TSV_COLUMNS = [
    "product_id",
    "chain_product_id",
    "ean",
    "chain",
    "name",
    "category",
    "off_tags",
    "leaf",
    "fresh",
    "kind",
    "source",
    "confidence",
    "review_status",
]


def facts_row(pid: int) -> dict[str, Any]:
    """One grocery residue row in the kind_rules (cr#582) row shape."""
    return {
        "product_id": pid,
        "chain_product_id": pid + 100,
        "ean": "",
        "chain": "boso",
        "name": f"Artikl {pid}",
        "category": "",
        "off_tags": "",
        "leaf": "",
        "fresh": None,
        "kind": None,
        "source": "",
        "confidence": 0,
        "review_status": "unknown",
    }


def residue_rows() -> list[dict[str, Any]]:
    """21 grocery rows, product_id 101..121, chain_product_id 201..221."""
    return [facts_row(pid) for pid in range(101, 122)]


@pytest.fixture
def open_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clock inside [00:30, 05:30); engine-load OK — the gate is open."""
    monkeypatch.setattr(enrich_batch, "_engine_load_ok", lambda: True)
    monkeypatch.setattr(
        enrich_batch, "_local_now", lambda: datetime(2026, 12, 13, 2, 0, 0)
    )


def read_cache(cache_dir: Path) -> list[dict[str, Any]]:
    path = cache_dir / "proposals.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def make_post(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    """Patch _post_completion; capture every batch; reply with an array of
    FACTOR objects (one per name, order preserved)."""
    batches: list[list[dict[str, Any]]] = []

    async def fake_post(
        row: dict[str, Any], mode: str, base_url: str, timeout: float
    ) -> str:
        names = row["names"]
        batches.append(names)
        return json.dumps([FACTOR] * len(names))

    monkeypatch.setattr(enrich_batch, "_post_completion", fake_post)
    return batches


# ---------------------------------------------------------------------------
# The ticket test: batching, town ranking, non-EAN identity, zero quarantine
# ---------------------------------------------------------------------------


def test_facts_batches_prioritized_non_ean_residue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    batches = make_post(monkeypatch)
    summary = asyncio.run(
        enrich_batch.run(
            residue_rows(),
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={121: 9, 101: 4},  # remaining zero
            base_url="http://fake-engine",
        )
    )
    assert summary["gate"] == "open"
    # Exactly two requests: 20 names + 1 name.
    assert len(batches) == 2
    assert len(batches[0]) == 20
    assert len(batches[1]) == 1
    ids = [item["product_id"] for batch in batches for item in batch]
    # Offer-ranked: 121 (9 offers), 101 (4 offers), then ascending product_id.
    assert ids[:3] == [121, 101, 102]
    assert ids[-1] == 120
    assert sorted(ids) == list(range(101, 122))
    # 21 proposed records, distinct product IDs, qwen-sourced.
    records = read_cache(tmp_path / "cache")
    assert len(records) == 21
    assert summary["proposed"] == 21
    assert summary["quarantined"] == 0
    pids = [rec["product_id"] for rec in records]
    assert len(set(pids)) == 21
    for rec in records:
        assert rec["status"] == "proposed"
        assert rec["source"] == "qwen"
        assert rec["leaf"] == "voce.banane"
        assert rec["confidence"] == 0.95


# ---------------------------------------------------------------------------
# Gate: closed gate or outside [00:30, 05:30) -> zero requests
# ---------------------------------------------------------------------------


def test_facts_zero_requests_when_gate_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    batches = make_post(monkeypatch)
    # Outside the window, engine-load fine.
    monkeypatch.setattr(
        enrich_batch, "_local_now", lambda: datetime(2026, 12, 13, 12, 0)
    )
    monkeypatch.setattr(enrich_batch, "_engine_load_ok", lambda: True)
    summary = asyncio.run(
        enrich_batch.run(
            residue_rows(),
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
        )
    )
    assert summary["gate"] == "closed"
    assert batches == []
    # Inside the window but engine-load fails -> also closed.
    monkeypatch.setattr(
        enrich_batch, "_local_now", lambda: datetime(2026, 12, 13, 2, 0)
    )
    monkeypatch.setattr(enrich_batch, "_engine_load_ok", lambda: False)
    summary = asyncio.run(
        enrich_batch.run(
            residue_rows(),
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
        )
    )
    assert summary["gate"] == "closed"
    assert batches == []


# ---------------------------------------------------------------------------
# Quarantine: unknown leaf, extra fields, boolean confidence, confidence<0.8
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("item", "reason_part"),
    [
        ({"leaf_id": "voce.banane", "confidence": True}, "confidence"),
        ({"leaf_id": "voce.banane", "confidence": 0.5}, "confidence"),
        ({"leaf_id": "nepostojeci.list", "confidence": 0.95}, "leaf"),
        ({"leaf_id": "", "confidence": 0.95}, "leaf_id"),
        (
            {"leaf_id": "voce.banane", "confidence": 0.95, "extra": 1},
            "unexpected",
        ),
    ],
)
def test_facts_quarantine_cases(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    open_gate: None,
    item: dict[str, Any],
    reason_part: str,
) -> None:
    async def fake_post(
        row: dict[str, Any], mode: str, base_url: str, timeout: float
    ) -> str:
        return json.dumps([item])

    monkeypatch.setattr(enrich_batch, "_post_completion", fake_post)
    summary = asyncio.run(
        enrich_batch.run(
            [facts_row(101)],
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={101: 1},
            base_url="http://fake-engine",
        )
    )
    assert summary["quarantined"] == 1
    assert summary["proposed"] == 0
    rec = read_cache(tmp_path / "cache")[0]
    assert rec["status"] == "quarantined"
    assert reason_part in rec["reason"]


# ---------------------------------------------------------------------------
# Wrong response length: retry twice WITHOUT shifting identities
# ---------------------------------------------------------------------------


def test_facts_wrong_length_retries_twice_without_shifting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    calls: list[list[int]] = []

    async def fake_post(
        row: dict[str, Any], mode: str, base_url: str, timeout: float
    ) -> str:
        names = row["names"]
        calls.append([item["product_id"] for item in names])
        n = len(names)
        if len(calls) < 3:
            return json.dumps([FACTOR] * (n - 1))  # wrong length, twice
        return json.dumps([FACTOR] * n)

    monkeypatch.setattr(enrich_batch, "_post_completion", fake_post)
    summary = asyncio.run(
        enrich_batch.run(
            [facts_row(121)],
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={121: 9},
            base_url="http://fake-engine",
        )
    )
    # 1 initial + 2 retries, same batch identities every time.
    assert len(calls) == 3
    assert calls[0] == calls[1] == calls[2] == [121]
    assert summary["proposed"] == 1
    rec = read_cache(tmp_path / "cache")[0]
    assert rec["product_id"] == 121
    assert rec["leaf"] == "voce.banane"


def test_facts_wrong_length_exhausts_after_two_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    calls: list[int] = []

    async def fake_post(
        row: dict[str, Any], mode: str, base_url: str, timeout: float
    ) -> str:
        calls.append(len(row["names"]))
        return "[]"  # always wrong length (0 != 1)

    monkeypatch.setattr(enrich_batch, "_post_completion", fake_post)
    summary = asyncio.run(
        enrich_batch.run(
            [facts_row(121)],
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
        )
    )
    assert len(calls) == 3  # never retried more than twice
    assert summary["rejected"] == 1
    assert read_cache(tmp_path / "cache")[0]["status"] == "rejected"


# ---------------------------------------------------------------------------
# Residue selection: exclusions + no_match recheck + dedup
# ---------------------------------------------------------------------------


def test_facts_residue_exclusions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    batches = make_post(monkeypatch)
    rows = [
        facts_row(101),  # residue: everything silent
        dict(facts_row(102), review_status="published"),  # reviewed
        dict(facts_row(103), source="conflict-unknown"),  # conflict
        dict(facts_row(104), source="rule"),  # weak-parent abstention
        dict(facts_row(105), classifier_reason="ambiguous_rule"),  # ambiguous
        dict(facts_row(106), leaf="voce.banane"),  # already classified
        facts_row(101),  # duplicate product_id -> dedup keeps the first
    ]
    summary = asyncio.run(
        enrich_batch.run(
            rows,
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
        )
    )
    assert len(batches) == 1
    assert [item["product_id"] for item in batches[0]] == [101]
    assert summary["residue"] == 1
    assert summary["proposed"] == 1


# ---------------------------------------------------------------------------
# Resume: cached products skipped; facts cache keys isolated from other modes
# ---------------------------------------------------------------------------


def test_facts_resume_and_cache_key_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    batches = make_post(monkeypatch)
    cache = tmp_path / "cache"
    rows = residue_rows()[:2]
    first = asyncio.run(
        enrich_batch.run(
            rows,
            cache,
            4,
            mode="facts",
            offer_counts={101: 4},
            base_url="http://fake-engine",
        )
    )
    assert first["proposed"] == 2
    # Rerun facts: both cached -> zero requests.
    batches.clear()
    second = asyncio.run(
        enrich_batch.run(
            rows,
            cache,
            4,
            mode="facts",
            offer_counts={101: 4},
            base_url="http://fake-engine",
        )
    )
    assert second["processed"] == 0
    assert second["cached_skipped"] == 2
    assert batches == []
    # Facts keys are isolated from the product-mode keys of the same rows.
    for row in rows:
        facts_key = enrich_batch._row_key(row, "facts")
        product_key = enrich_batch._row_key(row, "product")
        assert facts_key != product_key
        assert facts_key == enrich_batch.facts_work_key(row)


# ---------------------------------------------------------------------------
# TSV export matching leaf.tsv columns
# ---------------------------------------------------------------------------


def test_facts_tsv_export_matches_leaf_columns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    make_post(monkeypatch)
    tsv = tmp_path / "kind_qwen.tsv"
    summary = asyncio.run(
        enrich_batch.run(
            residue_rows()[:3],
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
            facts_tsv=tsv,
        )
    )
    assert summary["proposed"] == 3
    with tsv.open(encoding="utf-8") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        assert reader.fieldnames == LEAF_TSV_COLUMNS
        rows = list(reader)
    assert len(rows) == 3
    for row in rows:
        assert row["source"] == "qwen"
        assert row["leaf"] == "voce.banane"
        assert row["review_status"] == "published"
        assert float(row["confidence"]) == 0.95


def test_facts_rows_without_product_id_are_quarantined_not_collapsed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    """Luna fix round 2 on PR #611: rows without a valid product_id must
    be quarantined BEFORE dedup/ranking — they used to collapse into one
    residue entry (None as dedup key) and rank as product 0."""
    batches = make_post(monkeypatch)
    rows = [
        dict(facts_row(101), product_id=None),
        dict(facts_row(102), product_id=None),
        facts_row(103),
    ]
    summary = asyncio.run(
        enrich_batch.run(
            rows,
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
        )
    )
    # The two pid-less rows stay distinct and are quarantined, not sent.
    assert summary["quarantined"] == 2
    assert summary["proposed"] == 1
    records = read_cache(tmp_path / "cache")
    assert len(records) == 3
    keys = {rec["work_key"] for rec in records}
    assert len(keys) == 3
    no_pid = [rec for rec in records if rec["product_id"] is None]
    assert len(no_pid) == 2
    assert {rec["name"] for rec in no_pid} == {"Artikl 101", "Artikl 102"}
    for rec in no_pid:
        assert rec["status"] == "quarantined"
        assert "product_id" in rec["reason"]
    # Only the valid row went to the model.
    assert [item["product_id"] for item in batches[0]] == [103]


def test_facts_rows_without_product_id_never_reach_ranking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    batches = make_post(monkeypatch)
    rows = [dict(facts_row(101), product_id=None)]
    summary = asyncio.run(
        enrich_batch.run(
            rows,
            tmp_path / "cache",
            4,
            mode="facts",
            offer_counts={101: 99},  # a stray count must not rank it
            base_url="http://fake-engine",
        )
    )
    assert summary["proposed"] == 0
    assert summary["quarantined"] == 1
    assert batches == []  # no model request for a pid-less row


def test_facts_tsv_rerun_includes_cached_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    """Luna fix on PR #611: a resume rerun must export cached facts too —
    a fully-cached rerun used to overwrite the TSV with a header only."""
    make_post(monkeypatch)
    tsv = tmp_path / "kind_qwen.tsv"
    cache = tmp_path / "cache"
    rows = residue_rows()[:3]
    first = asyncio.run(
        enrich_batch.run(
            rows,
            cache,
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
            facts_tsv=tsv,
        )
    )
    assert first["proposed"] == 3
    # Fully-cached rerun: zero new requests, TSV still carries all records.
    second = asyncio.run(
        enrich_batch.run(
            rows,
            cache,
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
            facts_tsv=tsv,
        )
    )
    assert second["processed"] == 0
    assert second["cached_skipped"] == 3
    with tsv.open(encoding="utf-8") as fh:
        data = list(csv.DictReader(fh, delimiter="\t"))
    assert len(data) == 3
    assert {row["product_id"] for row in data} == {"101", "102", "103"}
    # Partial rerun: one cached + one new -> the export has both.
    partial = asyncio.run(
        enrich_batch.run(
            [residue_rows()[0], facts_row(104)],
            cache,
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
            facts_tsv=tsv,
        )
    )
    assert partial["processed"] == 1
    assert partial["cached_skipped"] == 1
    with tsv.open(encoding="utf-8") as fh:
        data = list(csv.DictReader(fh, delimiter="\t"))
    # Luna r3 on PR #611: the export carries ALL cached facts records —
    # 102/103 are cached but absent from the partial queue — overlaid by
    # the current run's records.
    assert {row["product_id"] for row in data} == {"101", "102", "103", "104"}


def test_facts_tsv_partial_rerun_keeps_cached_outside_queue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    """Luna r3 finding 1 on PR #611: a rerun whose queue holds ONLY new
    rows used to drop every cached product absent from the queue."""
    make_post(monkeypatch)
    tsv = tmp_path / "kind_qwen.tsv"
    cache = tmp_path / "cache"
    first = asyncio.run(
        enrich_batch.run(
            residue_rows()[:2],
            cache,
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
            facts_tsv=tsv,
        )
    )
    assert first["proposed"] == 2
    # Rerun with a queue of ONE brand-new row: nothing cached in it.
    second = asyncio.run(
        enrich_batch.run(
            [facts_row(201)],
            cache,
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
            facts_tsv=tsv,
        )
    )
    assert second["processed"] == 1
    assert second["cached_skipped"] == 0
    with tsv.open(encoding="utf-8") as fh:
        data = list(csv.DictReader(fh, delimiter="	"))
    assert {row["product_id"] for row in data} == {"101", "102", "201"}


def test_facts_tsv_duplicate_work_key_current_record_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, open_gate: None
) -> None:
    """Luna r3 finding 2 on PR #611: cached records loaded before the new
    ones could export a stale fact after a fresh proposal for the same
    work_key. Dedup by work_key, current records take precedence."""
    make_post(monkeypatch)
    tsv = tmp_path / "kind_qwen.tsv"
    cache = tmp_path / "cache"
    # Two pid-less rows sharing EVERY facts_work_key component (same
    # chain_product_id/chain/name) but a different ean: both quarantine,
    # the second (current) record must be the one exported.
    rows = [
        dict(facts_row(101), product_id=None, chain_product_id=900, ean="AAA"),
        dict(facts_row(101), product_id=None, chain_product_id=900, ean="BBB"),
    ]
    summary = asyncio.run(
        enrich_batch.run(
            rows,
            cache,
            4,
            mode="facts",
            offer_counts={},
            base_url="http://fake-engine",
            facts_tsv=tsv,
        )
    )
    assert summary["quarantined"] == 2
    with tsv.open(encoding="utf-8") as fh:
        data = list(csv.DictReader(fh, delimiter="	"))
    assert len(data) == 1
    assert data[0]["ean"] == "BBB"
