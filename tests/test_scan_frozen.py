"""Replay the #650 corpus through FastAPI and scratch PostgreSQL, without writes."""

import asyncio
from collections import defaultdict
import hashlib
import json
from urllib.parse import quote

import pytest
import yaml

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


def priced_item(replay, ean, chain):
    basket = replay(f"/v2/basket/?town=djakovo&eans={ean}")["response"]
    (store,) = [s for s in basket["stores"] if s["complete"] and s["chain"] == chain]
    (item,) = store["items"]
    return item


@pytest.mark.parametrize(
    ("expanded", "key", "price"),
    [("0038000001086", "38000001086", 2.49), ("0112100003451", "112100003451", 3.29)],
)
def test_upc_e_target(replay, expanded, key, price):
    # The web resolver sends the padded UPC-A. Both APIs return its storage key.
    assert expanded in INPUTS["expanded_upc_e"]
    detail = replay(f"/v2/products/{expanded}/?town=djakovo")
    assert detail["status"] == 200
    assert detail["response"]["ean"] == key
    item = priced_item(replay, expanded, "lidl")
    assert (item["ean"], item["price"]) == (key, price)


def test_latest_promotion(replay):
    ean = "0038000001086"
    detail = replay(f"/v2/products/{ean}/?town=djakovo")["response"]
    (chain,) = detail["chains"]
    assert (chain["price_date"], chain["min_price"]) == ("2026-12-15", 2.49)
    assert chain["akcija"] is not None
    assert chain["akcija"]["history_min"] == 1.99
    item = priced_item(replay, ean, "lidl")
    assert (item["price_date"], item["price"]) == ("2026-12-15", 2.49)
    assert (item["regular_price"], item["special_price"]) == (3.49, 2.49)


@pytest.mark.parametrize("flag", ["0", "1"])
def test_approved_scan_alias(replay, monkeypatch, flag):
    # Same snapshot, same scan. Only the linked barcode is sold at Kaufland.
    monkeypatch.setenv("SCAN_ALIAS", flag)
    ean = "0038000001086"
    detail = replay(f"/v2/products/{ean}/?town=djakovo")["response"]
    basket = replay(f"/v2/basket/?town=djakovo&eans={ean}")["response"]
    chains = {row["chain"]: row for row in detail["chains"]}
    stores = {s["chain"]: s for s in basket["stores"] if s["complete"]}
    expected = {"lidl", "kaufland"} if flag == "1" else {"lidl"}
    assert chains.keys() == stores.keys() == expected
    assert detail["ean"] == "38000001086"
    if flag == "1":
        chain = chains["kaufland"]
        store = stores["kaufland"]
        (item,) = store["items"]
        assert store["store_code"] == "1330"
        assert item["ean"] == detail["ean"]
        assert item["alias_ean"] == chain["alias_ean"] == "3850000000015"
        assert item["price"] == chain["min_price"] == 2.79
        assert item["price_date"] == chain["price_date"] == "2026-12-15"


def test_scan_alias_scope(replay, monkeypatch):
    monkeypatch.setenv("SCAN_ALIAS", "1")
    # A chain filter can leave just the other side of the approved pair.
    detail = replay("/v2/products/3850000000015/?town=djakovo&chains=lidl")["response"]
    assert detail["ean"] == "3850000000015"
    (offer,) = detail["chains"]
    assert (offer["alias_ean"], offer["min_price"]) == ("38000001086", 2.49)

    # Two explicitly requested codes must not satisfy one another.
    basket = replay("/v2/basket/?town=djakovo&eans=0038000001086,3850000000015")
    assert_empty_basket(basket["response"])


def assert_empty_basket(basket):
    assert basket["ranking"] == []
    assert basket["cheapest"] is None
    assert basket["stores"]
    for store in basket["stores"]:
        assert store["complete"] is False
        assert store["total"] is None


def test_unavailable_latest_offer(replay):
    product = "/v2/products/0038000001086/?town=zagreb"
    basket = "/v2/basket/?town=zagreb&eans=0038000001086"
    # Neither the unavailable offer nor yesterday's available price may win.
    (previous,) = replay(product + "&date=2026-12-14")["response"]["chains"]
    assert previous["min_price"] == 0.99
    assert replay(product)["response"]["chains"] == []
    assert_empty_basket(replay(basket)["response"])
    (chain,) = replay(product + "&include_unavailable=true")["response"]["chains"]
    assert chain["min_price"] == 1.49
    included = replay(basket + "&include_unavailable=true")["response"]
    assert included["cheapest"]["total"] == 1.49


def test_resolver_ci():
    workflow = yaml.safe_load((scan.ROOT / ".github/workflows/ci.yml").read_text())
    # PyYAML loads the unquoted YAML 1.1 key "on" as True.
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["pull_request"] == {"branches": ["main"]}
    job = workflow["jobs"]["scan-resolver"]
    assert "if" not in job and "needs" not in job
    assert not job.get("continue-on-error")
    steps = job["steps"]
    assert all("if" not in step and not step.get("continue-on-error") for step in steps)
    # Luna #652 r7: the job is self-contained — no private-repo checkout, no
    # CJENA_WEB_READ_TOKEN; the resolver runs against the committed snapshot.
    checkouts = [
        step for step in steps if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert all("repository" not in step.get("with", {}) for step in checkouts)
    assert not any(
        "CJENA_WEB_READ_TOKEN" in str(step.get("with", {})) for step in steps
    )
    assert (scan.FIXTURES / "web-snapshot/app/scan/resolve/route.ts").is_file()
    (pnpm_setup,) = [
        step for step in steps if step.get("uses", "").startswith("pnpm/action-setup@")
    ]
    assert (
        pnpm_setup["with"]["package_json_file"]
        == "tests/fixtures/scan_frozen/package.json"
    )
    (replay,) = [step for step in steps if step.get("id") == "replay"]
    assert replay["working-directory"] == "tests/fixtures/scan_frozen"
    assert replay["run"].strip() == (
        "pnpm exec vitest run --config vitest.config.ts resolve.test.ts"
    )
    assert job["outputs"]["replay"] == "${{ steps.replay.outcome }}"
    gate = workflow["jobs"]["scan-resolver-required"]
    assert gate["needs"] == "scan-resolver" and gate["if"] == "always()"
    assert not gate.get("continue-on-error")
    (check,) = gate["steps"]
    assert "if" not in check and not check.get("continue-on-error")
    assert check["run"].strip() == (
        'test "${{ needs.scan-resolver.result }}" = success && '
        'test "${{ needs.scan-resolver.outputs.replay }}" = success'
    )


def test_nearby_offer(replay):
    detail = replay("/v2/products/4335619355767/?town=zagreb")["response"]
    assert detail["has_town_offer"] is False
    offer = detail["nearby_offer"]
    assert offer is not None
    assert 0 < offer["distance_m"] < 20_000
    assert (offer["chain"], offer["city"], offer["address"], offer["price"]) == (
        "lidl",
        "Velika Gorica",
        "Test 1",
        5.19,
    )


def test_reviewed_pack(replay):
    detail = replay("/v2/products/4002174000233/?town=djakovo")["response"]
    (chain,) = detail["chains"]
    assert "250 g" in chain["raw_name"]
    item = priced_item(replay, "4002174000233", "spar")
    for row in (chain, item):
        assert (row["unit"], row["base_quantity"], row["unit_price_min"]) == (
            "kg",
            0.5,
            3.58,
        )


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
    # cr#652 (Luna r14 finding 1): raw UPC-E inputs whose expansion is a
    # seeded product resolve end-to-end (raw key first, expansion fallback —
    # the web resolver's candidate order); 01234514 stays a miss because its
    # expansion (12100003454) is not in the corpus.
    _resolved_upc_e = {"03810806", "11234511"}
    misses = (
        INPUTS["unknown"]
        + INPUTS["all_zero"]
        + INPUTS["own_brand"]
        + INPUTS["weighed"]
        + [e for e in INPUTS["upc_e"] if e not in _resolved_upc_e]
    )
    hits = (
        INPUTS["chain_scoped"]
        + INPUTS["multi_chain"]
        + INPUTS["single_chain"]
        + INPUTS["expanded_upc_e"]
        + [e for e in INPUTS["upc_e"] if e in _resolved_upc_e]
    )
    for town in ("djakovo", "zagreb", "gornji-bogicevci"):
        lines = (scan.FIXTURES / f"{town}.jsonl").read_bytes().splitlines()
        records = {r["request"]: r for r in map(json.loads, lines)}
        assert len(records) == len(lines)
        expected = set()
        for ean in codes:
            request = f"/v2/products/{quote(ean)}/?town={town}"
            expected.add(request)
            detail = records[request]
            basket = f"/v2/basket/?town={town}&eans={quote(ean)}"
            expected.add(basket)
            assert records[basket]["status"] == 200
            response = records[basket]["response"]
            assert response["town"] == town
            if ean in misses:
                assert detail["status"] == 404
                assert response["unknown_eans"] == [ean]
                assert_empty_basket(response)
            if ean in hits:
                assert detail["status"] == 200
            if detail["status"] == 200:
                offers[ean].update(row["chain"] for row in detail["response"]["chains"])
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
