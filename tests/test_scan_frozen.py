"""Replay the #650 corpus through FastAPI and scratch PostgreSQL, without writes."""

import asyncio
from collections import Counter, defaultdict
import csv
from datetime import date
from decimal import Decimal
import hashlib
import json
import os
import random
import subprocess
from urllib.parse import quote

import pytest
import yaml

from scripts import rollout_scan_alias, scan_frozen as scan

INPUTS = json.loads((scan.FIXTURES / "inputs.json").read_bytes())
MANIFEST = json.loads((scan.FIXTURES / "manifest.json").read_bytes())


def cases():
    for town in scan.TOWNS:
        path = scan.FIXTURES / f"{town}.jsonl"
        for line in path.read_bytes().splitlines(keepends=True):
            yield pytest.param(line, id=json.loads(line)["request"])


@pytest.fixture(scope="module")
def replay(request):
    supplemental = getattr(request, "param", False)
    scan_alias = "1" if supplemental else "0"
    yield from _replay(supplemental=supplemental, scan_alias=scan_alias)


@pytest.fixture(scope="module")
def baseline_replay():
    yield from _replay(baseline=True)


def _replay(**kwargs):
    # All requests share one isolated read-only database.
    with asyncio.Runner() as runner:
        session = scan.client_for(MANIFEST["db"], **kwargs)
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


@pytest.mark.parametrize("replay", [True], indirect=True, scope="module")
@pytest.mark.parametrize("flag", ["0", "1"])
def test_approved_scan_alias(replay, monkeypatch, flag):
    # Same snapshot, same scan. The supplemental fixture adds Boso's Đakovo
    # stores, so the town-scoped chain set is {boso, lidl}; the alias only
    # surfaces under SCAN_ALIAS=1 as a second Boso chain plus Kaufland.
    monkeypatch.setenv("SCAN_ALIAS", flag)
    ean = "0038000001086"
    product_request = replay(f"/v2/products/{ean}/?town=djakovo")
    basket_request = replay(f"/v2/basket/?town=djakovo&eans={ean}")
    assert product_request["status"] == basket_request["status"] == 200
    detail = product_request["response"]
    basket = basket_request["response"]
    chains = [row for row in detail["chains"]]
    stores = {s["chain"]: s for s in basket["stores"] if s["complete"]}
    expected_chains = {"boso", "lidl", "kaufland"} if flag == "1" else {"boso", "lidl"}
    assert {row["chain"] for row in chains} == expected_chains
    assert stores.keys() == expected_chains
    assert detail["ean"] == "38000001086"
    if flag == "1":
        alias_chain = next(row for row in chains if row["chain"] == "kaufland")
        assert alias_chain["alias_ean"] == "3850000000015"
        assert alias_chain["min_price"] == 2.79
        # The scanned identity stays; the alias is the sold barcode.
        lidl = stores["lidl"]
        (item,) = lidl["items"]
        assert item["ean"] == detail["ean"]
        assert item["price"] == 2.49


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
    assert "secrets." not in json.dumps(job)
    (checkout,) = [
        s for s in steps if s.get("uses", "").startswith("actions/checkout@")
    ]
    assert checkout["with"] == {"persist-credentials": False}
    (install,) = [s for s in steps if s.get("run", "").startswith("npm ci ")]
    fixture = "tests/fixtures/scan_frozen"
    web = f"{fixture}/web"
    assert install["working-directory"] == web
    assert (scan.ROOT / web / "package-lock.json").is_file()
    (replay,) = [step for step in steps if step.get("id") == "replay"]
    apply = ["git", "apply", f"--directory={fixture}", f"{fixture}/web.patch"]
    assert any(
        step.get("run") == " ".join(apply) for step in steps[: steps.index(replay)]
    )
    # Reject missing, stale or already-applied patches even without Node.
    subprocess.run([*apply[:2], "--check", *apply[2:]], cwd=scan.ROOT, check=True)
    assert replay["run"].strip() == (
        f"{web}/node_modules/.bin/vitest run "
        f"--config {web}/vitest.config.ts "
        "--configLoader native --no-cache --no-fsModuleCache "
        "tests/fixtures/scan_frozen/resolve.test.ts"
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


@pytest.mark.parametrize("replay", [True], indirect=True, scope="module")
def test_alias_fallback(replay, monkeypatch):
    monkeypatch.setenv("SCAN_ALIAS", "1")
    url = "/v2/products/3850000000015/?town=zagreb"
    detail = replay(url)["response"]
    assert detail["chains"] == []
    nearby = detail["nearby_offer"]
    assert nearby and (nearby["price"], nearby["alias_ean"]) == (5.19, "38000001086")
    assert detail["national_price_range"] == {
        "min": 2.4,
        "min_alias_ean": "38000001086",
        "max": 5.19,
        "max_alias_ean": "38000001086",
    }
    # The scanned barcode supplies the maximum when Lidl is excluded.
    filtered = replay(url + "&chains=boso")["response"]
    assert filtered["nearby_offer"] is None
    assert filtered["national_price_range"] == {
        "min": 2.4,
        "min_alias_ean": "38000001086",
        "max": 4,
    }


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
    assert len(INPUTS["chain_scoped"]) == 13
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
    hits = (
        INPUTS["chain_scoped"]
        + INPUTS["multi_chain"]
        + INPUTS["single_chain"]
        + INPUTS["expanded_upc_e"]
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


@pytest.mark.parametrize("replay", [True], indirect=True, scope="module")
@pytest.mark.parametrize("key", INPUTS["chain_scoped"])
def test_chain_scope(replay, key):
    expected = {key.split(":")[0]}
    detail_chains, basket_chains = set(), set()
    for town in scan.TOWNS:
        detail = replay(f"/v2/products/{quote(key)}/?town={town}")
        basket = replay(f"/v2/basket/?town={town}&eans={quote(key)}")
        assert detail["status"] == basket["status"] == 200
        detail_chains.update(
            c["chain"] for c in detail["response"]["chains"] if c["min_price"] > 0
        )
        basket_chains.update(
            s["chain"]
            for s in basket["response"]["stores"]
            if s["complete"] and s["total"] > 0
        )
    assert detail_chains == basket_chains == expected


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


@pytest.mark.parametrize("replay", [True], indirect=True, scope="module")
def test_alias_ean_same_chain(replay, monkeypatch):
    monkeypatch.setenv("SCAN_ALIAS", "1")
    ean = "0038000001086"
    detail = replay(f"/v2/products/{ean}/?town=djakovo")
    basket = replay(f"/v2/basket/?town=djakovo&eans={ean}")
    assert detail["status"] == basket["status"] == 200
    assert (
        scan.canonical(detail) + scan.canonical(basket)
        == (scan.FIXTURES / "web/alias.jsonl").read_bytes()
    )
    chains = {
        c.get("alias_ean"): c
        for c in detail["response"]["chains"]
        if c["chain"] == "boso"
    }
    items = {
        s["store_code"]: s["items"][0]
        for s in basket["response"]["stores"]
        if s["chain"] == "boso"
    }
    other = items["scan-third"]
    assert other["alias_ean"] == "3850000000015"
    assert (other["price"], other["unit_price_min"]) == (4, 10)
    assert other.get("best_price_30") is None
    for store, source, price, unit, low, previous in [
        ("ĐAKOVO-PAŠENICA", None, 2.40, 8, 2.70, 2.85),
        ("ĐAKOVO-ZVIJEZDA", "3850000000015", 3, 10, 3.30, 3.45),
    ]:
        item, chain = items[store], chains[source]
        assert item["ean"] == "38000001086"
        assert item.get("alias_ean") == source
        assert item["price"] == chain["min_price"] == price
        assert item["unit_price_min"] == chain["unit_price_min"] == unit
        assert item["base_quantity"] == chain["base_quantity"] == 0.3
        assert item["best_price_30"] == chain["akcija"]["best_price_30"] == low
        assert chain["akcija"]["history_min"] == previous


# --------------------------------------------------------------------------
# cr#629 (ENRICH-WEB 2): verified barcode links. Linked offers ride behind
# SCAN_ALIAS with `linked_from_ean` (the sold barcode the offer came from);
# the frozen SCAN_ALIAS=0 baseline reproduces byte-for-byte with the flag
# off or unset; the reviewed TSV loader validates every pair transactionally.
# --------------------------------------------------------------------------

THIRD_EAN = "3850000000022"  # valid check digit; same pack facts as 49/51


@pytest.mark.parametrize("replay", [True], indirect=True, scope="module")
def test_linked_from_ean_detail_and_basket(replay, monkeypatch):
    monkeypatch.setenv("SCAN_ALIAS", "1")
    ean = "0038000001086"
    detail = replay(f"/v2/products/{ean}/?town=djakovo")
    basket = replay(f"/v2/basket/?town=djakovo&eans={ean}")
    assert detail["status"] == basket["status"] == 200
    (kaufland,) = [c for c in detail["response"]["chains"] if c["chain"] == "kaufland"]
    assert kaufland["min_price"] == 2.79
    assert kaufland["linked_from_ean"] == "3850000000015"
    items = {
        s["store_code"]: s["items"][0]
        for s in basket["response"]["stores"]
        if s["chain"] == "boso"
    }
    third = items["scan-third"]
    assert third["ean"] == "38000001086"
    assert third["linked_from_ean"] == "3850000000015"
    assert third["price"] == 4.0
    assert third["price_date"] == "2026-12-15"
    # The scanned product's own store carries no link provenance.
    assert "linked_from_ean" not in items["ĐAKOVO-PAŠENICA"]


@pytest.mark.parametrize("replay", [True], indirect=True, scope="module")
def test_linked_offers_dedup_keep_store_facts(replay, monkeypatch):
    monkeypatch.setenv("SCAN_ALIAS", "1")
    # A duplicated scan resolves to one product; no store quotes it twice.
    basket = replay("/v2/basket/?town=djakovo&eans=0038000001086,0038000001086")[
        "response"
    ]
    assert basket["items_requested"] == 1
    for store in basket["stores"]:
        eans = [item["ean"] for item in store["items"]]
        assert len(eans) == len(set(eans))
    # Linked offers keep their own store, date and price, not the scan's.
    third = next(s for s in basket["stores"] if s["store_code"] == "scan-third")[
        "items"
    ][0]
    pasenica = next(
        s for s in basket["stores"] if s["store_code"] == "ĐAKOVO-PAŠENICA"
    )["items"][0]
    assert (third["price"], pasenica["price"]) == (4.0, 2.40)
    assert third["linked_from_ean"] == "3850000000015"
    assert "linked_from_ean" not in pasenica


BASELINE_PATH = scan.ROOT / "tests/fixtures/scan_alias0_frozen.json"
BASELINE = json.loads(BASELINE_PATH.read_bytes())


@pytest.mark.parametrize(
    "source,start,count,status,digest",
    [
        (
            "sampled-300.tsv",
            0,
            300,
            200,
            "f6b6f60207e98a7479d291d0a39a75e183f58e52cf9d19db7811d0570f0ce567",
        ),
        (
            "misses-20.tsv",
            300,
            20,
            404,
            "0749961b9ff7a411d54c94e44dfe84a2a5b2e3330f638ad2bb38439f1d822993",
        ),
    ],
)
def test_scan_alias0_panel(source, start, count, status, digest):
    # Web main 6cf85495969f8f6354b5e33105624b178ea2fbdf, ops/oracle/panels.
    panel = (scan.FIXTURES / "panels" / source).read_bytes()
    assert hashlib.sha256(panel).hexdigest() == digest
    rows = list(csv.DictReader(panel.decode().splitlines(), delimiter="\t"))
    assert len(rows) == count
    cases = BASELINE["cases"][start : start + count]
    assert sum(case["status"] == status for case in cases) == count
    if status == 200:
        # The crawl marks 21 listings unavailable. Keep their product details
        # while checking that the remaining offers really serve the panel town.
        assert Counter(
            (case["town"], offer["town_name"])
            for case in cases
            for offer in case["response"]["chains"]
        ) == {("zagreb", "Zagreb"): 227, ("djakovo", "Đakovo"): 52}
    for row, case in zip(rows, cases, strict=True):
        ean, town = row["ean"], row["town"]
        assert (case["source"], case["ean"], case["town"]) == (source, ean, town)
        assert case["request"] == f"/v2/products/{ean}/?town={town}"
        if status == 200:
            assert case["response"]["ean"] == ean
        else:
            assert case["response"] == {"detail": f"Product with EAN {ean} not found"}


def test_scan_alias0_catalogue():
    assert BASELINE["sample_seed"] == 629
    expected = random.Random(629).sample(scan.catalog_eans(), 50)
    for ean, case in zip(expected, BASELINE["cases"][320:], strict=True):
        assert (case["source"], case["ean"], case["town"]) == (
            "catalogue",
            ean,
            "zagreb",
        )
        assert case["request"] == f"/v2/products/{quote(ean)}/?town=zagreb"
        assert case["status"] == 200


@pytest.mark.parametrize(
    "case",
    [pytest.param(case, id=case["request"]) for case in BASELINE["cases"]],
)
def test_scan_alias0_frozen_baseline(baseline_replay, case):
    keys = ("request", "status", "response")
    assert scan.canonical(baseline_replay(case["request"])) == scan.canonical(
        {k: case[k] for k in keys}
    )


def test_scan_alias0_frozen_baseline_env_unset():
    # The flag defaults off: unset must reproduce every baseline case too.
    assert len(BASELINE["cases"]) == 370
    with asyncio.Runner() as runner:
        session = scan.client_for(MANIFEST["db"], scan_alias=None, baseline=True)
        client, _ = runner.run(session.__aenter__())
        try:
            assert "SCAN_ALIAS" not in os.environ
            for case in BASELINE["cases"]:
                keys = ("request", "status", "response")
                actual = scan.canonical(
                    runner.run(scan.lookup(client, case["request"]))
                )
                assert actual == scan.canonical({k: case[k] for k in keys}), case
        finally:
            runner.run(session.__aexit__(None, None, None))


def _seed_third_product(db):
    db.execute(f"""
        INSERT INTO products (ean, name) VALUES ('{THIRD_EAN}', 'Test žitarice 300 g');
        INSERT INTO chain_products (chain_id, product_id, code, name, unit, quantity)
        VALUES (2, (SELECT id FROM public.products WHERE ean = '{THIRD_EAN}'),
                'test-alias-third', 'Test žitarice 300 g', 'kg', '0.3');
    """)


def test_load_product_equiv_pairs_and_idempotence():
    from scripts import load_product_equiv as loader

    with scan.scratch(scan.DB) as db:
        _seed_third_product(db)
        row = ("3850000000015", THIRD_EAN, "E1", "hr#1837-test", "owner 2026-12-15")
        asyncio.run(loader.load_pairs(db, [row]))
        # The reversed identical approval is idempotent (sorted pair, no dup).
        asyncio.run(loader.load_pairs(db, [(THIRD_EAN, "3850000000015") + row[2:]]))
        n = asyncio.run(db.fetchrow("SELECT count(*) AS n FROM cjena.product_equiv"))[
            "n"
        ]
        assert n == 2  # the fixture pair (49, 51) plus the new sorted pair
        a, b = asyncio.run(
            db.fetchrow(
                "SELECT product_id_a, product_id_b FROM cjena.product_equiv "
                "WHERE product_id_b > 51"
            )
        ).values()
        assert (a, b) == (51, 52)  # stored sorted numerically, a < b


def test_load_product_equiv_rejects_conflicting_approvals_atomically():
    from scripts import load_product_equiv as loader

    with scan.scratch(scan.DB) as db:
        _seed_third_product(db)
        first = ("3850000000015", THIRD_EAN, "E1", "ref", "reviewer")
        existing = (
            "38000001086",
            "3850000000015",
            "E2",
            "fixture:38000001086+3850000000015",
            "fixture-reviewer",
        )
        for row in (existing, first):
            for index, value in enumerate(("E3", "new-ref", "new-reviewer"), start=2):
                conflict = (row[1], row[0], *row[2:index], value, *row[index + 1 :])
                with pytest.raises(ValueError, match="conflicting approval"):
                    asyncio.run(loader.load_pairs(db, [first, conflict]))
                saved = asyncio.run(
                    db.fetch(
                        "SELECT product_id_a, product_id_b, evidence_class, "
                        "evidence_ref, approved_by FROM cjena.product_equiv"
                    )
                )
                assert [tuple(r.values()) for r in saved] == [(49, 51, *existing[2:])]


def test_load_product_equiv_rejects_pack_mismatch_atomically():
    from scripts import load_product_equiv as loader

    with scan.scratch(scan.DB) as db:
        _seed_third_product(db)
        with pytest.raises(ValueError, match="incompatible or unverified"):
            asyncio.run(
                loader.load_pairs(
                    db,
                    [
                        ("3850000000015", THIRD_EAN, "E1", "t", "r"),
                        # 300 g žitarice vs 200 g keksi: different pack facts.
                        ("38000001086", "112100003451", "E2", "t", "r"),
                    ],
                )
            )
        # The transaction rolled back: the valid first row is not there.
        n = asyncio.run(db.fetchrow("SELECT count(*) AS n FROM cjena.product_equiv"))[
            "n"
        ]
        assert n == 1


def test_load_product_equiv_rejects_kind_flavour_mismatch():
    from scripts import load_product_equiv as loader

    with scan.scratch(scan.DB) as db:
        db.execute("""
            INSERT INTO product_info (ean, net_qty, ingredients)
            VALUES ('38000001086', '300 g', 'oats, sugar'),
                   ('3850000000015', '300 g', 'oats, honey');
        """)
        with pytest.raises(ValueError, match="incompatible or unverified"):
            asyncio.run(
                loader.load_pairs(
                    db, [("38000001086", "3850000000015", "E2", "t", "r")]
                )
            )


def test_load_product_equiv_rejects_cross_chain_synthetic():
    from scripts import load_product_equiv as loader

    with scan.scratch(scan.DB) as db:
        # Both codes exist, on different chains; synthetic codes never pair.
        with pytest.raises(ValueError, match="incompatible or unverified"):
            asyncio.run(
                loader.load_pairs(
                    db,
                    [
                        (
                            "spar:0208173059607",
                            "boso:0208173059607",
                            "E2",
                            "t",
                            "r",
                        )
                    ],
                )
            )
        # An unknown EAN is rejected too, before any insert.
        with pytest.raises(ValueError, match="unknown EAN"):
            asyncio.run(
                loader.load_pairs(
                    db, [("3850354000501", "3858883520002", "E1", "t", "r")]
                )
            )


def test_load_product_equiv_rejects_contradicting_existing_row():
    from scripts import load_product_equiv as loader

    with scan.scratch(scan.DB) as db:
        # The fixture pair (49, 51) was approved; the catalogue now contradicts.
        db.execute("UPDATE products SET quantity = 0.5, unit = 'kg' WHERE id = 51;")
        with pytest.raises(ValueError, match="incompatible or unverified"):
            asyncio.run(
                loader.load_pairs(
                    db, [("38000001086", "3850000000015", "E2", "t", "r")]
                )
            )


def test_linked_pairs_no_chaining(monkeypatch):
    from scripts import load_product_equiv as loader
    from service.routers import v2

    with scan.scratch(scan.DB) as db:
        _seed_third_product(db)
        # A–B and B–C exist; scanning A must never surface C.
        asyncio.run(
            loader.load_pairs(
                db, [("3850000000015", THIRD_EAN, "E1", "hr#1837-test", "r")]
            )
        )
        # Price C's Kaufland listing so a chained A–C would move the minimum.
        db.execute(f"""
            INSERT INTO prices (chain_product_id, store_id, price_date, regular_price)
            SELECT cp.id, 4, '2026-12-15', 9.99
            FROM chain_products cp JOIN public.products p ON p.id = cp.product_id
            WHERE p.ean = '{THIRD_EAN}';
        """)
        monkeypatch.setenv("SCAN_ALIAS", "1")
        monkeypatch.setattr(v2, "_v2db", lambda: db)
        assert set(asyncio.run(v2._scan_aliases(49, "38000001086"))) == {51}
        assert set(asyncio.run(v2._scan_aliases(51, "3850000000015"))) == {49, 52}
        assert set(asyncio.run(v2._scan_aliases(52, THIRD_EAN))) == {51}


def test_committed_tsv_first_record():
    # The reviewed register ships with the hr#1837 pair as its first record.
    from scripts import load_product_equiv as loader

    rows = loader.read_tsv(loader.TSV)
    assert rows[0] == (
        "3850354000501",
        "3858883520002",
        "E1",
        "hr#1837",
        "owner 2026-12-15",
    )


def test_read_tsv_rejects_malformed_rows(tmp_path):
    # Luna #681 finding 2: a short row used to raise IndexError on row[4];
    # every non-header row must carry exactly the five register columns.
    from scripts import load_product_equiv as loader

    header = "ean_a\tean_b\tevidence_class\tevidence_ref\tapproved_by\n"
    short = tmp_path / "short.tsv"
    short.write_text(header + "3850354000501\t3858883520002\tE1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected 5"):
        loader.read_tsv(short)
    long = tmp_path / "long.tsv"
    long.write_text(
        header + "3850354000501\t3858883520002\tE1\thr#1837\towner\txtra\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="expected 5"):
        loader.read_tsv(long)
    ok = tmp_path / "ok.tsv"
    ok.write_text(
        header + "3850354000501\t3858883520002\tE1\thr#1837\towner 2026-12-15\n",
        encoding="utf-8",
    )
    assert loader.read_tsv(ok) == [
        ("3850354000501", "3858883520002", "E1", "hr#1837", "owner 2026-12-15")
    ]


def test_load_product_equiv_parameterizes_ean_lookup():
    # Luna #681 finding 1: the EAN lookups must travel as asyncpg query
    # parameters ($1), one per EAN, not as inlined (quote-escaped) literals.
    from scripts import load_product_equiv as loader

    class RecordingConn:
        def __init__(self):
            self.calls = []

        async def fetch(self, sql, *args):
            self.calls.append((sql, args))
            if "public.products" in sql:
                return [{"id": 51}] if args[0] == "3850000000015" else [{"id": 52}]
            return [{"ok": True}]

        async def execute(self, sql):
            self.calls.append((sql, ()))

    conn = RecordingConn()
    row = ("3850000000015", THIRD_EAN, "E1", "hr#1837", "owner 2026-12-15")
    asyncio.run(loader.load_pairs(conn, [row]))
    assert conn.calls[0] == ("BEGIN;", ())
    assert conn.calls[-1] == ("COMMIT;", ())
    lookups = [(sql, args) for sql, args in conn.calls if "public.products" in sql]
    assert len(lookups) == 2  # each input resolved on its own
    assert [args for _, args in lookups] == [("3850000000015",), (THIRD_EAN,)]
    # The EANs appear only as parameters, never interpolated into the SQL.
    for sql, _ in lookups:
        assert "$1" in sql
        assert "3850000000015" not in sql and THIRD_EAN not in sql


@pytest.mark.parametrize("dsn", ["", "postgresql://localhost/cjena_stage_scan"])
def test_load_product_equiv_connects_to_requested_stage(monkeypatch, dsn):
    # Luna cr#681 r5 (finding 4): the DSN's actual database must match --db;
    # a matching (or absent) DSN connects to the validated cjena_stage_* db.
    from unittest.mock import AsyncMock

    import asyncpg

    from scripts import load_product_equiv as loader

    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(loader, "load_pairs", AsyncMock())
    loader.main(["--db", "cjena_stage_scan", "--dsn", dsn])
    connect.assert_awaited_once_with(dsn or None, database="cjena_stage_scan")


def test_load_product_equiv_rejects_dsn_database_mismatch(monkeypatch):
    # Luna cr#681 r5 (finding 4): a DSN naming a different database than --db
    # is refused before connecting — --db alone does not enforce staging-only.
    from unittest.mock import AsyncMock

    import asyncpg

    from scripts import load_product_equiv as loader

    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(loader, "load_pairs", AsyncMock())
    with pytest.raises(SystemExit):
        loader.main(
            ["--db", "cjena_stage_scan", "--dsn", "postgresql://localhost/other"]
        )
    connect.assert_not_awaited()


def test_load_product_equiv_rejects_empty_register(monkeypatch, tmp_path):
    # Luna cr#681 r5 (finding 3): an empty TSV register is rejected before
    # connecting — a 0-row "successful" load would silently drop the approvals.
    from unittest.mock import AsyncMock

    import asyncpg

    from scripts import load_product_equiv as loader

    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(loader, "load_pairs", AsyncMock())
    empty = tmp_path / "empty.tsv"
    empty.write_text("\t".join(loader.HEADER) + "\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        loader.main(["--db", "cjena_stage_scan", "--tsv", str(empty)])
    connect.assert_not_awaited()


def test_load_product_equiv_rejects_identical_and_self_resolving_pairs():
    # Luna #681 round-2 finding: identical EANs are rejected up front, and
    # each input must resolve to a DISTINCT product before validation and
    # insertion; the old combined `ean = $1 OR ean = $2` lookup let two EANs
    # landing on one product pass the row count and sort into a (id, id)
    # self-pair.
    from scripts import load_product_equiv as loader

    class SameProductConn:
        # One row per EAN parameter: both distinct EANs resolve to product 51.
        async def fetch(self, sql, *args):
            if "public.products" in sql:
                return [{"id": 51} for _ in args]
            return [{"ok": True}]

        async def execute(self, sql):
            pass

    with pytest.raises(ValueError, match="same product"):
        asyncio.run(
            loader.load_pairs(
                SameProductConn(),
                [("3850000000015", THIRD_EAN, "E1", "hr#1837", "owner")],
            )
        )

    with scan.scratch(scan.DB) as db:
        _seed_third_product(db)
        with pytest.raises(ValueError, match="identical EANs"):
            asyncio.run(
                loader.load_pairs(
                    db,
                    [("3850000000015", "3850000000015", "E1", "hr#1837", "owner")],
                )
            )
        # Nothing was inserted for the rejected row.
        n = asyncio.run(db.fetchrow("SELECT count(*) AS n FROM cjena.product_equiv"))[
            "n"
        ]
        assert n == 1  # only the fixture pair (49, 51)


@pytest.mark.parametrize(
    "conflict",
    [
        "UPDATE products SET quantity = 0.5, unit = 'kg' WHERE id = 51;",
        "UPDATE products SET name = 'Test žitarice zero 300 g' WHERE id = 51;",
        """INSERT INTO product_info (ean, net_qty, ingredients)
           VALUES ('38000001086', '300 g', 'oats, sugar'),
                  ('3850000000015', '300 g', 'oats, honey');""",
        "UPDATE chain_products SET quantity = NULL WHERE product_id = 51;",
        "UPDATE chain_products SET quantity = '0.5' WHERE product_id = 51;",
        "UPDATE chain_products SET name = 'Test žitarice 2 x 150 g' WHERE product_id = 51;",
        "UPDATE products SET ean = 'boso:0212345678901' WHERE id = 51;",
        "UPDATE products SET ean = '3850000000016' WHERE id = 51;",  # bad check digit
        "UPDATE products SET ean = '8999999999971' WHERE id = 51;",  # valid sample slot
        "INSERT INTO cjena.offer_pack (batch_id,chain_product_id,family,size,input_hash) VALUES (1,91,'mass',0.5,'test');",
        "INSERT INTO cjena.product_facts (batch_id,product_id,variant,confidence,source,review_status,input_hash) VALUES (1,51,'zero',1,'review','published','test');",
    ],
)
def test_product_equiv_publication(conflict, monkeypatch):
    from service.routers import v2

    monkeypatch.setenv("SCAN_ALIAS", "1")
    with scan.scratch(scan.DB) as db:
        db.execute(rollout_scan_alias.rollout_sql())
        # A previously approved row still exists after the evidence changes.
        monkeypatch.setattr(v2, "_v2db", lambda: db)
        assert 51 in asyncio.run(v2._scan_aliases(49, "38000001086"))
        db.execute(conflict)
        db.execute("SET ROLE cjena_ro;")
        assert asyncio.run(v2._scan_aliases(49, "38000001086")) == {}
        db.execute("RESET ROLE; DELETE FROM cjena.product_equiv;")
        with pytest.raises(
            RuntimeError, match="incompatible or unverified barcode pair"
        ):
            db.execute(
                "INSERT INTO cjena.product_equiv VALUES (49, 51, 'E2', 'test', 'reviewer');"
            )


def test_product_equiv_update():
    with scan.scratch(scan.DB) as db:
        db.execute("DELETE FROM cjena.product_equiv;")
        db.execute(
            "INSERT INTO cjena.product_equiv VALUES (49, 51, 'E2', 'test', 'reviewer');"
        )
        with pytest.raises(
            RuntimeError, match="incompatible or unverified barcode pair"
        ):
            db.execute("UPDATE cjena.product_equiv SET product_id_b = 50;")


def test_scan_alias_rollout_staging_only(monkeypatch):
    commands = []
    monkeypatch.setattr(
        rollout_scan_alias.subprocess,
        "run",
        lambda args, **kw: commands.append((args, kw)),
    )
    for name in ("other", "cjena_stage_a/extra", "cjena_stage_a host=other"):
        with pytest.raises(SystemExit):
            rollout_scan_alias.main(["--db", name])
    rollout_scan_alias.main([])
    ((args, options),) = commands
    assert args[-2:] == ["-d", "cjena_stage_scan"]
    assert options["check"] and "ON_ERROR_STOP=1" in args
    assert options["input"] == rollout_scan_alias.rollout_sql()


def test_scan_alias_fresh_rollout_and_reader_access(monkeypatch):
    from unittest.mock import AsyncMock

    from service import main

    async def boot():
        async with main.lifespan(main.app):
            pass

    with scan.scratch(scan.DB) as db:
        # Exercise the actual lifespan and SELECT checks over the same isolated
        # backend. Only pool lifecycle and unrelated checks are stubbed.
        pool = AsyncMock()
        pool.fetchrow = db.fetchrow
        monkeypatch.setattr(main, "db", None)
        monkeypatch.setattr(main, "v2_db", pool)
        monkeypatch.setattr(main.settings, "get_reg_db", lambda: AsyncMock())
        monkeypatch.setenv("SCAN_ALIAS", "0")
        db.execute("""
            DROP TABLE cjena.product_equiv;
            REVOKE SELECT ON public.products, public.chain_products, public.product_info,
                cjena.product_facts_active, cjena.offer_pack_active FROM cjena_ro;
        """)
        asyncio.run(boot())
        db.execute(rollout_scan_alias.rollout_sql())
        db.execute("SET ROLE cjena_ro;")
        monkeypatch.setenv("SCAN_ALIAS", "1")
        assert asyncio.run(
            db.fetchrow("SELECT cjena.product_equiv_valid(49, 51) AS ok")
        ) == {"ok": True}
        asyncio.run(boot())
        db.execute(
            "RESET ROLE; DROP FUNCTION cjena.product_equiv_valid(integer, integer); SET ROLE cjena_ro;"
        )
        with pytest.raises(RuntimeError, match="Run the scan alias rollout"):
            asyncio.run(boot())
        db.execute("RESET ROLE;")
        db.execute(rollout_scan_alias.rollout_sql())
        db.execute(
            "REVOKE SELECT ON cjena.product_equiv FROM cjena_ro; SET ROLE cjena_ro;"
        )
        with pytest.raises(RuntimeError, match="Run the scan alias rollout"):
            asyncio.run(boot())
        db.execute("""
            RESET ROLE;
            GRANT SELECT ON cjena.product_equiv TO cjena_ro;
            REVOKE SELECT ON cjena.offer_pack_active FROM cjena_ro;
            SET ROLE cjena_ro;
        """)
        with pytest.raises(
            RuntimeError, match="permission denied for view offer_pack_active"
        ):
            asyncio.run(boot())


@pytest.mark.parametrize("replay", [True], indirect=True, scope="module")
def test_scan_store_unit_price(replay, monkeypatch):
    monkeypatch.setenv("SCAN_ALIAS", "1")
    basket = replay("/v2/basket/?town=djakovo&eans=0112100003451")["response"]
    items = {s["store_code"]: s["items"][0] for s in basket["stores"]}
    promo = items["ĐAKOVO-ZVIJEZDA"]
    assert (promo["price"], promo["base_quantity"], promo["unit_price_min"]) == (
        3.60,
        0.2,
        17.45,
    )
    assert promo["store_unit_price"] == 7.20  # 3.60 / 0.5, not 3.60 / 0.2
    assert items["ĐAKOVO-PAŠENICA"]["store_unit_price"] == 17.45


@pytest.mark.parametrize("replay", [True], indirect=True, scope="module")
def test_scan_fallback_low(replay, monkeypatch):
    monkeypatch.setenv("SCAN_ALIAS", "1")
    detail = replay("/v2/products/0112100003451/?town=djakovo")["response"]
    (chain,) = [row for row in detail["chains"] if row["chain"] == "boso"]
    assert chain["min_price"] == 3.49
    assert chain["akcija"]["best_price_30"] == 3.80
    assert chain["best_price_30"] is None


def test_scan_fallback_quotes_one_store(monkeypatch):
    from service.routers.v2 import _aggregate_chains

    cp = dict(
        id=1,
        chain_id=1,
        code="a",
        name="Test 1 kg",
        brand=None,
        category=None,
        unit="kg",
        quantity="1",
    )
    near = dict(
        chain_product_id=1,
        store_id=1,
        price_date=date(2026, 12, 15),
        eff_price=Decimal("4"),
        best_price_30=Decimal("3.5"),
        unit_price=None,
    )
    cheap = dict(
        near,
        store_id=2,
        price_date=date(2026, 12, 14),
        eff_price=Decimal("3"),
        best_price_30=Decimal("2.5"),
    )
    locations = {
        1: {"nearby": True, "town_name": "Near", "distance_m": 1000},
        2: {"nearby": True, "town_name": "Far", "distance_m": 5000},
    }

    def offer():
        return _aggregate_chains(
            [cp], [near, cheap], {1: "boso"}, history_by_cp={}, locations=locations
        )["boso"][0]

    monkeypatch.setenv("SCAN_ALIAS", "0")
    legacy = offer()
    assert (legacy["price_date"], legacy["town_name"]) == ("2026-12-15", "Near")
    monkeypatch.setenv("SCAN_ALIAS", "1")
    row = offer()
    assert (row["min_price"], row["best_price_30"]) == (3, 2.5)
    assert (row["price_date"], row["town_name"], row["distance_km"]) == (
        "2026-12-14",
        "Far",
        5,
    )


@pytest.mark.parametrize(
    "url",
    [
        "/v2/products/0038000001086/?town=djakovo",
        "/v2/basket/?town=djakovo&eans=0038000001086",
        "/v2/products/3850000000015/?town=zagreb",
    ],
)
@pytest.mark.parametrize("replay", [True], indirect=True, scope="module")
def test_scan_snapshot(replay, monkeypatch, url):
    monkeypatch.setenv("SCAN_ALIAS", "1")
    fetch = scan.ScratchDB.fetch
    reads = []

    async def observe(db, sql, *args):
        (state,) = await fetch(
            db,
            """
            SELECT current_setting('transaction_isolation') AS isolation,
                   current_setting('transaction_read_only') AS readonly,
                   transaction_timestamp() AS started
        """,
        )
        reads.append((sql, state))
        return await fetch(db, sql, *args)

    monkeypatch.setattr(scan.ScratchDB, "fetch", observe)
    assert replay(url)["status"] == 200
    start = next(i for i, (sql, _) in enumerate(reads) if "product_equiv_valid" in sql)
    assert any("prices" in sql for sql, _ in reads[start + 1 :])
    for _, state in reads[start:]:
        assert state["isolation"] == "repeatable read"
        assert state["readonly"] == "on"
        assert state["started"] == reads[start][1]["started"]


def test_scan_alias_rollout_probes_validator_as_reader():
    with scan.scratch(scan.DB) as db:
        db.execute("DELETE FROM cjena.product_equiv;")
        # Simulate a missing grant immediately before the role switch.
        sql = rollout_scan_alias.rollout_sql().replace(
            "SET LOCAL ROLE cjena_ro;",
            "REVOKE SELECT ON public.product_info FROM cjena_ro; SET LOCAL ROLE cjena_ro;",
        )
        with pytest.raises(
            RuntimeError, match="permission denied for table product_info"
        ):
            db.execute(sql)
