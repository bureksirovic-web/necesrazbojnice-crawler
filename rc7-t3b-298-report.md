# RC7-T3b (#298) — shared display_name assembly for the list endpoint

Lane rc7-t3b-298, branch `lane/rc7-t3b-298`, from main 546a1f37. Data-clearance: class code + published grocery data (owner ruling 2026-10-02). Part of bureksirovic-web/cjena-crawler#268; depends on crawler#297 (RC7-T3a, merged via PR #547).

## What changed

- `service/routers/v2.py`
  - Extracted the RC7-T3a inline canonical-name lookup from `_build_products_response` into the shared async helper `_canonical_names_for_products(products)` — same batched `ltrim(pr.ean,'0') = ANY(...)` identity query, same EAN-keyed `(display_name, name_source)` mapping, same degrade-to-legacy-on-error behaviour, empty page → no query.
  - `products_list` (`/v2/products/list/`) now calls the same helper and resolves `display_name` with the `_assemble_products` precedence: stored `display_name` wins, then the canonical name from the UNFILTERED EAN listing set, then the legacy product name. ONE batched identity lookup per page.
  - Response keys unchanged (no `name_source`, per the binding IMPLEMENTATION decision); `name` and `raw_name` stay legacy byte-identical (#889/#295); ranking, quantities, prices, barcode normalization, #222 suffixes, basket endpoints, pagination SQL untouched.

## Tests (tests-first, RED alone committed as 894f49b2 (post-rebase; pre-rebase ebbd2036))

Moved into the guide proving file `tests/test_api_names_rc7.py` after the T3a tests (reuses its `_CatalogFixture`; per the ENRICHED guide, the guide proving line runs this file):

1. `test_list_and_filtered_search_share_unfiltered_display_name` — `/v2/search/?q=apple&chains=spar` and `/v2/products/list/?cursor=0&limit=1` return the same EAN and `display_name == "Golden apple classic"`; list `name`/`raw_name` are `None`; `next_cursor == 1`, `has_more is True`; `catalog.identity_calls == 2` (one per request). RED before implementation: list returned `display_name=None`.
2. `test_stored_display_name_wins_in_list` — stored display_name outranks canonical listings.
3. `test_empty_list_page_skips_identity_lookup` — empty page performs no identity query (`identity_calls == 0`).

## Proving commands (run in this worktree)

```
uv run --frozen pytest tests/test_api_names_rc7.py tests/test_product_names_889.py tests/test_search_relevance_128.py -q   # guide command: 50 passed, 2 skipped (evidence/rc7-t3b-298/green.txt); RED at ebbd2036: list display_name None (evidence/rc7-t3b-298/red.txt)
uv run --frozen pytest tests/test_api_names_rc7.py tests/test_product_names_889.py tests/test_search_relevance_128.py -k 'not live'   # guide's command: 47 passed, 2 deselected
uv run --frozen pytest tests/test_display_name_t3b.py tests/test_api_names_rc7.py tests/test_product_names_889.py tests/test_search_relevance_128.py tests/test_product_names_rc7.py tests/test_enrichment_names_rc7.py -k 'not live'   # 81 passed
uv run --frozen pytest tests/test_v2_public.py tests/test_rowcap188.py tests/test_threat_controls.py -k 'not live'   # 12 passed, 25 skipped (DB-backed skips), list endpoint unaffected
```

Lane check (full): `uv run --frozen ruff check` clean; `uv run --frozen pytest -q -o addopts=` → **4194 passed, 474 skipped** (5m52s). `ruff format --check` clean on both touched files.

## Acceptance criteria

1. `/v2/products/list/` and `/v2/search/` return the same `display_name` for the same EAN — proven by test 1.
2. Shared T3a assembly (extracted helper, behaviour unchanged for search/detail) — proven by the guide's prove set (47 passed) and the full RC7 name suite (81 passed).
3. Stored display_name wins; empty page no lookup; one batched lookup per page — tests 2, 3 and identity_calls assertions.
4. List response keys preserved, legacy name/raw_name byte-identical — code + tests.

## Rollback

`git revert` of 53f19971 (impl, post-rebase onto gh/main 72e06a84); the RED test commit ebbd2036 stays valid documentation. Branch head after this report update: the commit carrying it (cited in the lane report to the orchestrator).

## Rebase resolution (2026-12-12, onto gh/main 72e06a84)

Conflict in `service/routers/v2.py` between main's cr#507 change (unconditional `validate_store_chain=True` on the `_latest_prices` call) and this lane's extraction of the T3a lookup into `_canonical_names_for_products`. Resolved preserving BOTH: the shared helper call (`canonical_names = await _canonical_names_for_products(products)` — ONE lookup, not two) plus main's cr#507 comment and unconditional store-chain validation; the lane's now-obsolete conditional `price_args` was dropped. Post-rebase shas: RED 894f49b2, impl 53f19971, tests-move 9678135e, report ff751d36/1f023478/5ec07f89. Guide proving command re-run green after rebase: 50 passed, 2 skipped. #299 untouched. No DB migration, no config, no prod units touched.

## Evidence

- `evidence/rc7-t3b-298/red.txt` — RED at ebbd2036 (list `display_name None`).
- `evidence/rc7-t3b-298/green.txt` — guide proving command, final head: 50 passed, 2 skipped.
