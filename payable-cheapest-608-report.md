# Lane report — payable-cheapest-608 (crawler#608, GOAL F3)

Branch `lane/payable-cheapest-608`, remote `gh` = bureksirovic-web/necesrazbojnice-crawler, base `main`.
Binding guide: ENRICHED comment on cr#608 (codex gpt-6.3-astra, crawler main 41f363f).

## What shipped

- `service/basket_lines.py`
  - New `payable` + `chain_data_date` additive keys on EVERY line payload of
    `basket_lines_response` (both query and exact-EAN branches, ~L1365→now shifted):
    - `payable` (bool) = available AND NOT wholesale-case pack AND no
      loyalty/conditional marker (`_LOYALTY_COND_RE`: `vjernost*|vjerno*|kartic*|gastro|horeca`
      folded tokens on the listing's own name; wholesale-case comes from
      `CanonicalPack.wholesale_case`, not the name).
    - `chain_data_date` (ISO date | null) = the chain's newest accepted price
      date from `cjena.chain_latest_price`, via `_chain_data_dates` — ONE extra
      query per request keyed by the request's chain ids (no per-row round
      trips). Probe failure → `{}` → null on every line (fail-soft,
      /health/info pattern; no fallback scan of public.prices).
  - `_Candidate` carries `wholesale_case` / `loyalty_conditional` (strictly
    additive; the lru_cached `_pack` call is shared with `_offer_pack`).
  - Ranking, totals, store sets and ordering unchanged; equal-price ties keep
    existing order; wholesale-case rows still render labelled.
- `service/routers/v2.py`
  - `_aggregate_chains` rows (the per-chain rows the search/product paths and
    scan resolve consume; `wholesale_case` already at L1631) now carry
    `payable` next to it, via the same `is_payable_retail` predicate.
  - No `/health` contract change, no `/v2/search` ordering change.
- `tests/test_basket_lines_608.py` (NEW)
  - `test_payable_wins_each_case` parameterized over the 5 required fixtures
    with real field names and exact `min_price` values:
    (a) metro `MLIJEKO 6x1L GASTRO 2,4 L` @ 4.50 never beats konzum plain @ 6.90;
    (b) lidl `MLIJEKO VJERNOST KARTICA 1 L` @ 3.99 never wins;
    (c) stale lidl row (price_date 2026-12-01 < chain_data_date 2026-12-13) never wins;
    (d) unavailable lidl row never wins;
    (e) plain payable lidl @ 5.49 wins.
  - `test_chain_data_date_null_on_probe_failure` — null date, payable kept, no crash.
  - `test_aggregate_chain_rows_expose_payable` — `_aggregate_chains` payable flag.

## RED proof

`evidence/payable-cheapest-608/red.log` (git add -f): pre-change run —
`7 failed` with `KeyError: 'payable'` / missing additive keys,
`uv run pytest tests/test_basket_lines_608.py -q`.

## Proving

- `uv run pytest tests/test_basket_lines_608.py -q` → 7 passed.
- `uv run --frozen pytest -q -o addopts=` → 1 failed, 4350 passed, 474 skipped;
  the single failure is the known pre-existing docker-race flake
  `tests/ai0/test_migration_336.py::test_scratch_startup_failure_leaves_no_container`
  (flagged in the brief as not ours).
- `uv run --frozen ruff check` → All checks passed.
- `uv run ty check` → All checks passed.

## Not touched (per guide)

Retailer adapters, DB schema, `service/v2.py`-side frozen word-list rules
(the marker regex is new additive vocabulary in basket_lines.py, not an edit
of the frozen lists), `/health` contract, grocery scope YAML, /v2/search ordering.

## Companions

- hr-side age check `web/lib/scan-prices.ts` — hr companion lane, not this lane;
  this PR only supplies the data contract (`payable`, `chain_data_date`).
- #1604 kill-switch — hr-side, stays as-is.

## Rollback

`git revert` the lane commit — lines lose the two additive keys; the hr
selection degrades to raw cheapest.