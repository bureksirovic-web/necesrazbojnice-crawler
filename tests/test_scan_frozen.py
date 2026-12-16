"""Replay the #650 corpus through FastAPI and scratch PostgreSQL, without writes."""

import asyncio
from collections import defaultdict
import hashlib
import json
from urllib.parse import quote

import pytest

from scripts import scan_frozen as scan

INPUTS = json.loads((scan.FIXTURES / "inputs.json").read_bytes())
MANIFEST = json.loads((scan.FIXTURES / "manifest.json").read_bytes())


def cases():
    for town in scan.TOWNS:
        path = scan.FIXTURES / f"{town}.jsonl"
        for line in path.read_bytes().splitlines(keepends=True):
            yield pytest.param(line, id=json.loads(line)["request"])


@pytest.fixture(scope="module")
def replay():
    # Keep one read-only snapshot for all requests, including the negative test.
    with asyncio.Runner() as runner:
        session = scan.client_for(MANIFEST["db"])
        client, day = runner.run(session.__aenter__())
        try:
            assert day.isoformat() == MANIFEST["snapshot_date"]
            yield lambda request: runner.run(scan.lookup(client, request))
        finally:
            runner.run(session.__aexit__(None, None, None))


def assert_frozen(replay, line):
    request = json.loads(line)["request"]
    actual = scan.canonical(replay(request))
    assert actual == line, request


@pytest.mark.parametrize("line", list(cases()))
def test_scan_frozen(replay, line):
    assert_frozen(replay, line)


def test_one_changed_response_byte_fails(replay, tmp_path):
    original = (
        (scan.FIXTURES / "djakovo.jsonl").read_bytes().splitlines(keepends=True)[0]
    )
    mutated = bytearray(original)
    index = original.index(b'"min_price":') + len(b'"min_price":')
    mutated[index] = ord("8") if original[index] != ord("8") else ord("9")
    copy = tmp_path / "mutated.jsonl"
    copy.write_bytes(mutated)
    with pytest.raises(AssertionError, match="/v2/products/"):
        assert_frozen(replay, copy.read_bytes())


def test_snapshot_coverage():
    assert MANIFEST["SCAN_ALIAS"] == "0"
    assert (
        MANIFEST["seed_sha256"]
        == hashlib.sha256((scan.FIXTURES / "seed.sql").read_bytes()).hexdigest()
    )
    assert (
        MANIFEST["schema_sha256"]
        == hashlib.sha256(
            b"".join(path.read_bytes() for path in scan.SCHEMA)
        ).hexdigest()
    )
    codes = [ean for group in INPUTS.values() for ean in group]
    assert len({ean for ean in codes if ean.isdigit()}) == 60
    assert {ean[:2] for ean in INPUTS["own_brand"]} == {
        "02",
        "04",
        *(str(i) for i in range(20, 30)),
    }
    assert {ean.split(":")[1] for ean in INPUTS["chain_scoped"]} == set(
        INPUTS["own_brand"]
    )
    assert INPUTS["all_zero"] == ["0000000000000"]
    assert all(len(ean) == 8 for ean in INPUTS["upc_e"] + INPUTS["ean_8"])
    assert all(len(ean) == 14 for ean in INPUTS["case_code"])
    offers = defaultdict(set)
    misses = (
        INPUTS["unknown"] + INPUTS["all_zero"] + INPUTS["own_brand"] + INPUTS["weighed"]
    )
    hits = INPUTS["chain_scoped"] + INPUTS["multi_chain"] + INPUTS["single_chain"]
    for town in ("djakovo", "zagreb", "gornji-bogicevci"):
        lines = (scan.FIXTURES / f"{town}.jsonl").read_bytes().splitlines()
        records = {r["request"]: r for r in map(json.loads, lines)}
        assert len(records) == len(lines)
        expected = set()
        for ean in codes:
            request = f"/v2/products/{quote(ean)}/?town={town}"
            expected.add(request)
            detail = records[request]
            if ean in misses:
                assert detail["status"] == 404
            if ean in hits:
                assert detail["status"] == 200
            if detail["status"] == 200:
                offers[ean].update(row["chain"] for row in detail["response"]["chains"])
                basket = f"/v2/basket/?town={town}&eans={quote(ean)}"
                expected.add(basket)
                assert records[basket]["response"]["town"] == town
        assert records.keys() == expected
    assert all(len(offers[k]) > 1 for k in INPUTS["multi_chain"])
    assert all(len(offers[k]) == 1 for k in INPUTS["single_chain"])
    for key in INPUTS["chain_scoped"]:
        assert offers[key] <= {key.split(":")[0]}


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--db", scan.DB],
        ["--regen"],
        ["--regenerate", "--db", "other"],
        ["--regenerate", "--db", "cjena_stage_a/extra"],
    ],
)
def test_refuse_implicit_writes_and_unsafe_names(args, monkeypatch):
    monkeypatch.setattr(scan, "record", lambda *_: pytest.fail("unexpected recording"))
    with pytest.raises(SystemExit) as exc:
        scan.main(args)
    assert exc.value.code == 2
