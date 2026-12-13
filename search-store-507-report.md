# Lane report — search-store-507 (cr#507)

Ticket: [S2] Default search can attribute a foreign-chain price to a listing with inconsistent store references (bureksirovic-web/necesrazbojnice-crawler#507).
Branch: lane/search-store-507 (from main 1916c9a7). Base for PR: gh/main.

## Decision path taken

Parent decision (comment 7657640392) step 1 → **REACHABLE** → step 2: apply the existing store-chain predicate to the ordinary path.

1. **Reachability gate** (evidence/search-store-507/reachability.txt): isolated PostgreSQL fixture identical to `test_search_on_isolated_ci_postgres` (docker `cjena-507-pg`, postgres:16-alpine, 127.0.0.1:55441). Negation of the existing membership predicate (`NOT EXISTS chain_products JOIN stores ON s.chain_id = listing.chain_id`) → **inconsistent_store_references = 1** (chain_product_id 101 → store 15, chain `other`, 0.12). Schema does not rule it out.
2. **Fix**: `service/routers/v2.py` `_build_products_response` — `validate_store_chain=True` is now passed unconditionally to `_latest_prices` (was gated on `search_offer_identity`). Same predicate, no new SQL; the EXISTS rides inside the existing single price query. Unrelated `_latest_prices` callers (basket, akcija history, nearby) untouched.
3. **Tests-first**: `tests/test_search_store_identity_425.py` expectations flipped to 1.01 on both the synthetic path (line 354) and the isolated-PostgreSQL counterpart (line 476) before the code change.

## Proofs

- RED (`evidence/search-store-507/store-red.txt`): `uv run --frozen pytest -o addopts= -q tests/test_search_store_identity_425.py -k mismatched` → `assert 0.12 == 1.01`, 1 failed, EXIT=1.
- GREEN focused (same command after fix): 1 passed, EXIT=0 (`store-green.txt`).
- Full proving file (with CJENA_CI_DSN so the isolated-PG test runs): **13 passed**, EXIT=0 (`store-full.txt`).
- Digest delta (#425 freeze superseded for this path): valid-response ordinary `/v2/search/` digest **byte-identical** before/after: `a9dacf26d2754f952d9c6560e88291d0ef95c2c2b53ef85c5265e55a48cebf2b` (`digest-before.txt` / `digest-after.txt`). The mismatched fixture's digest changes exactly by the corrected price (0.12 → 1.01) — that IS the fix.
- Query count: unchanged, `price_batches = 1` before and after (probe prints in both digest files).
- Query plan (`query-plan.txt`, EXPLAIN ANALYZE on the isolated DB): before = plain scan of `cjena.current_store_prices`; after adds a Nested Loop Semi Join against `stores_pkey` + `chain_products_chain_id_code_key` index scans. Planning 1.57→3.24 ms, execution 0.46→0.59 ms on the 2-row fixture; no extra round-trip, no new query.
- Lint/format/type: `ruff check`, `ruff format --check`, `ty check` all clean.
- Regression subset (search/product-info files touching `_build_products_response`): 62 passed, 4 skipped; the only error is `test_search_recency_833.py` setup failing on `sudo: a password is required` — that test's own seeder hardcodes rig-mode `sudo -n -u postgres` and ignores CJENA_CI_DSN; environmental, not caused by this change.

## Deviations / notes

- None material. CHANGELOG entry added under Unreleased. The #425 CHANGELOG line "Default search responses stay unchanged" is now historical for mismatched rows only; the new entry documents the supersession.
- Blockers: none.

## Reconcile with main 546a1f37 (cr#548 merged)

Rebased onto gh/main (546a1f37). CHANGELOG resolved as union; v2.py conflict resolved keeping main's RC7-T3a canonical-name block + the unconditional `validate_store_chain=True`.

**Codex-flagged TypeError root cause:** the unconditional store-chain predicate puts `FROM public.chain_products listing` (the EXISTS) into the ordinary path's latest-price SQL. Four test fakes dispatch on the substring `"FROM public.chain_products"` BEFORE their price branch, so the price SQL (args `(ids, date, stores, …)`) landed in the chain-products branch — `test_storeless607` did `set(args[1])` on a `datetime.date` → `TypeError: 'datetime.date' object is not iterable` (6 tests); `test_basket_pack_parity` returned cp_rows for the price fetch → `KeyError: 'chain_product_id'` (7 tests); `test_pack_size_222` / `test_product_names_889` likewise (4 tests). Fix: dispatch the price SQL before the chain-products branch in all four fakes (+ the parity recorder accepts `**kwargs` for the new predicate kwarg). Production SQL and shop-specific pricing untouched.

Gates (`evidence/search-store-507/gates-reconcile.txt`): identity-425 **14 passed** (main added one test), storeless607 **15 passed**, reconcile-touched + search subset **111 passed, 4 skipped**, ruff check / format / ty clean.
