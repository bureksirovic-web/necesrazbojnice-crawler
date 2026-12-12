# basket-28v24-321 report — [A1-INTEGRITY#5] Offline 28 vs 24 fixture

Lane `basket-28v24-321`, branch `lane/basket-28v24-321`, worktree
`/home/tomi/worktrees/necesrazbojnice-crawler/basket-28v24-321` (from main @ 1916c9a7).
Issue: bureksirovic-web/necesrazbojnice-crawler#321 (epic bureksirovic-web/cjena-hr#1370).
Data clearance: class code + published grocery data only (Tomi ruling); fake DB, no
prod, no admin, no user data. Service files untouched (basket_opt.py, routers/v2.py,
basket_lines.py) — only the two new test files, this report and evidence.

## Verdict

DONE — new offline regression proves the cheaper-but-incomplete 24-item store is
never ranked on any of the three basket endpoints. Proving command green:

```
uv run --frozen pytest -q tests/test_basket_integrity_28v24.py   # 3 passed
```

No-regression: `tests/test_api_basket.py tests/test_basket_lines.py
tests/test_api_basket_plan.py` + new file → 119 passed, 13 skipped (skips are the
pre-existing DB-backed cases; offline fakes only, as designed).

## Files (lane-owned)

- `tests/test_basket_integrity_28v24.py` (new) — 3 tests:
  - `test_incomplete_store_cannot_rank_across_endpoints` — GET `/v2/basket/`:
    ranking `[("A", 56.0)]`, `cheapest == ranking[0]`; B `complete=false`,
    `total=null`, `missing_count=4`, `missing_eans == eans[24:]`.
    POST `/v2/basket/lines`: ranking `[{"store_id":1,"total":56.0}]`; B
    `missing=[24,25,26,27]`, missing entries keep EANs, `chosen=null`,
    `price=null`. POST `/v2/basket/plan/`: `single.store_id=="1"`,
    `single.total==56.0`. Each response's `rule` equals the fixture copy.
  - `test_complete_store_tie` — both stores complete at 56.00: GET tie order
    `(total, chain, store_code)` → `[("B",56.0),("A",56.0)]` (lidl B before
    spar A, per parent DECISION); lines and plan tie-break by numeric
    store_id → 1 before 2; plan `recommendation=="single"` (identical price
    vectors dedupe, no pair).
  - `test_rule_strings_match_endpoint_literals` — the fixture's three rule
    copies are pinned to the live endpoint literals by AST constant
    comparison over `service/routers/v2.py` + `service/basket_lines.py`
    (adjacent literals fold to one `ast.Constant`).
- `tests/fixtures/basket_28v24.json` (new) — shared input rows (town, chains,
  stores in B,A order, per-store price specs) + expected rule strings. Store A
  (spar, id 1) prices all 28 items at 2.00 €; store B (lidl, id 2) prices only
  items 1–24 at 1.00 €. Rule strings extracted from the service AST at
  generation time — no hand transcription.

## DECISION compliance (comments on #321, 2026-12-12)

1. Counterexample proved once: expectation deliberately flipped to the
   incomplete store (`[{"store_id": 2, "total": 24.0}]`), run observed RED
   (`1 failed, 2 passed` — the real endpoint answers `[{"store_id": 1,
   "total": 56.0}]`), expectation restored. Log:
   `evidence/basket-28v24-321/counterexample-wrong-expectation.log`.
2. GET tie order kept as the existing `(total, chain, store_code)` — lidl B
   then spar A on ties; numeric store_id tie-break asserted only for POST
   lines and single plan.
3. 28-vs-24 coverage assertions kept verbatim (Sol guide numbers: A 2.00×28,
   B 1.00×24, totals 56.0 / missing 4).
4. Tests-first order honoured: test committed alone as RED (fixture absent,
   `FileNotFoundError`), fixture committed next, GREEN proven from this
   worktree root on current main.

## Evidence

- `evidence/basket-28v24-321/counterexample-wrong-expectation.log` — RED with
  wrong expectation (DECISION 1).
- `evidence/basket-28v24-321/green.log` — `3 passed` on final bytes.

## Rollback

Test-only change; revert the lane branch (or delete the two files) — no service,
DB or deploy surface touched.

## Blockers

None. lane-done output: local check `4148 passed, 473 skipped`; PR
https://github.com/bureksirovic-web/necesrazbojnice-crawler/pull/552
(Fixes #321), CI GREEN (build, gitleaks, pip-audit), not merged.