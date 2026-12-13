# Lane report — basket-facts-579

Issue: bureksirovic-web/necesrazbojnice-crawler#579 [GROCERY R5·A] "Shopping
list on facts: eligibility + unit rule + pack_for" (GOAL F2/F4).
Branch: lane/basket-facts-579 (base gh/main c084aea1).

## Verdict: GREEN

## What shipped
- `service/basket_lines.py` — `BASKET_FACTS=1` opt-in facts path (default
  OFF, byte-identical to today's response):
  - **Eligibility (ruling 3):** candidate kept iff the product's published
    facts leaf ∈ `resolve_query` intent leaves AND the query lemma appears
    in the listing's `product_name_lemmas` ("tikvice" cannot buy cucumbers).
    Unknown facts (no published facts row) never win → line keeps today's
    text ranking.
  - **Unit rule (ruling 2):** bare amount N = N × leaf default unit
    (`leaf_default_unit`: kg produce, kom eggs, l milk packs); explicit
    amount×unit must be compatible (kg line cannot answer a litre request);
    incompatible explicit size excludes the line per store; conditional /
    wholesale-case offers cannot win a retail comparison (#596 flags
    unchanged).
  - **Bulk reads only:** ONE `facts_for(product_ids)` + ONE
    `pack_for(chain_product_ids)` + ONE lemma-table read per request,
    between the concurrent listing reads and per-line evaluation
    (`_bulk_facts_context`).
  - Refactor: `_query_line_candidates` split into `_line_listing_data`
    (fetch) + `_evaluate_line_candidates` (evaluate); a one-call
    `_query_line_candidates` wrapper keeps the #517 direct callers working.
- `ops/oracle/compare.py` (NEW) — acceptance oracle. Fixture mode (default,
  offline fake-v2-db harness) builds the Đakovo/Zagreb/Drenje owner-list and
  sized-list responses, extracts per-store winners (ean, name, store, price,
  pack_count), diffs vs committed `ops/oracle/expected/*.json`; exit 0 on
  PASS. `--base-url` live mode implemented; staging run deferred until
  cjena_stage_grocery is provisioned (per guide).
- `tests/test_basket_facts_579.py` (NEW, red-first) — 7 tests: tikvice
  ineligible line excludes winner; flag-off keeps today's text ranking
  byte-for-byte; conditional/wholesale cannot win; unit-rule kg/l/kom
  parameterisation; explicit incompatible size excludes the line.
- `CHANGELOG.md` — entry under Unreleased.

## Evidence
- `evidence/basket-facts-579/red.log` — 7 failed before implementation.
- `evidence/basket-facts-579/green.log`:
  - `uv run pytest tests/test_basket_facts_579.py -q` → **7 passed**
  - `uv run python ops/oracle/compare.py` → **oracle PASS** (exit 0)
  - `uv run pytest -q -o addopts=` → **4426 passed, 475 skipped**
- Pre-existing flake `tests/ai0/test_migration_336.py::test_scratch_startup_failure_leaves_no_container` failed once in a full run, passes in isolation and on stashed base; not lane-related.

## Blockers
- None. Staging oracle run (`--base-url`) awaits cjena_stage_grocery.

## Luna review fixes (PR #613, head 6d964d6)
- **S1 (CI `ty check` fail):** fixed all 12 diagnostics — `ops/oracle/compare.py` (typed town-id lookup for the `store_id` arithmetic; `setattr` patches for `_v2db`/`_search_matched_product_ids`/`_latest_prices`/`facts_for`/`pack_for`/`ensure_loaded`), `_facts_expected_base` guards `line.family is None` before the tuple return. `uv run ty check` → **All checks passed!**
- **S2 (`packs_by_cp` fetched but unconsumed):** wired into the facts path — `_evaluate_line_candidates` marks `facts_no_pack` on a candidate whose product has published facts but no `pack_for` row (candidate still built → shown in suggestions), and the winners loop skips `facts_no_pack` candidates so they cannot win the sized comparison. New test `test_pack_for_none_candidate_shown_but_cannot_win` (packs suite 7 → **8 passed**): store 1's cheaper no-pack offer loses to its known-pack offer; unknown-weight listing appears in `ambiguous` suggestions.
- Re-proved after fixes: facts tests 8 passed; full suite **4427 passed, 475 skipped**; oracle PASS; ruff check+format clean; ty clean.