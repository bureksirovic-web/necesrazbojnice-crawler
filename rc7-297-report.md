# rc7-297 report — RC7-T3a: search + detail emit `display_name` from the unfiltered EAN listing set (Fixes bureksirovic-web/necesrazbojnice-crawler#297)

## Verdict

DONE. Lane `lane/rc7-297`, worktree `/home/tomi/worktrees/necesrazbojnice-crawler/rc7-297`.
Commits: `4e367f1d` (test, alone) → head of `lane/rc7-297` (feat + tests green). Proving command:
`uv run --frozen pytest tests/test_api_names_rc7.py tests/test_product_names_889.py
tests/test_enrichment_names_rc7.py tests/test_product_names_rc7.py
tests/test_rc7_names_268.py -q` → **88 passed** (evidence `evidence/rc7-297/green.txt`).
Red-first: 3 failed / 2 passed on the pre-fix head with value assertions
(`assert 'APPLE' == 'Golden apple classic'`), evidence `evidence/rc7-297/red-first.txt`.
Full suite: **4150 passed, 473 skipped, 0 failed** (`pytest -q -o addopts=`, 366 s).
`ruff check`, `ruff format --check`, `ty check` all clean on the touched files.

## Binding decision honoured

`display_name` is the normalized display slot and takes #295's sentence casing;
`raw_name` and `name` stay byte-identical to the published retailer string
(uppercase abbreviations preserved), because #889 requires the raw retailer name
to remain visible as the legal price-list name.

## What changed (service/routers/v2.py only, +57 lines)

1. **Imports**: `service.enrichment_names.lookup_enrichment_name`,
   `service.product_names.{NameSource, canonical_name}`.
2. **`_build_products_response`**: after the filtered `cp_rows` fetch, one
   additional batched identity query for all candidate EANs:
   `SELECT pr.ean, cp.name, cp.brand, c.code AS chain FROM public.chain_products cp
   JOIN public.products pr ON pr.id = cp.product_id JOIN public.chains c ON c.id = cp.chain_id
   WHERE ltrim(pr.ean, '0') = ANY($1::text[])`. The query is unfiltered (no chain_id,
   no listing_filter), matches normalized zero-padded aliases via `ltrim`, joins chain
   codes, and is wrapped in `try/except Exception  # noqa: BLE001` degrading to an
   empty map (never a 500, never breaks strict-fake tests). Results re-keyed in Python
   by `global_ean_key`, kept only for candidate keys, cached per EAN, and folded
   through `canonical_name(listings, enrichment=lookup_enrichment_name(ean))`; only a
   non-empty canonical name enters the map (missing/usable names → legacy fallback).
3. **`_assemble_products`**: new keyword-defaulted-None param `canonical_names`
   (staples' direct call at the old line 4564 / new 4609 stays unchanged, no extra
   SQL). After the existing `payload.update(name=..., display_name=..., raw_name=...)`,
   the override touches ONLY `display_name` (and only when no stored `display_name`
   wins — stored-wins gate) and the additive `name_source` key (chain code |
   `"enrichment"` | None). `name`/`raw_name` calculations untouched. Row access uses
   `.get()` defensively: some strict-fake DBs answer the identity SQL from their
   `FROM public.chain_products` branch with rows lacking `ean`, which degrades to the
   legacy path instead of raising.

Search (`/v2/search/`) and detail (`/v2/products/{ean}/`) share `_build_products_response`,
so both emit the canonical name from the unfiltered set while the filtered offer scope
(staples excluded by design) is untouched. `/v2/products/list/` builds payloads inline
and was not in scope.

## Tests (tests/test_api_names_rc7.py, 5 tests)

- `test_filtered_search_and_detail_share_unfiltered_display_name` — guide's main test:
  spar-filtered search gets `display_name="Golden apple classic"`, `name_source="lidl"`,
  `name="APPLE"`, `raw_name==b"APPLE"`, chains spar-only; detail same identity, both
  chains; exactly ONE identity SQL per request.
- `test_enrichment_name_wins_with_enrichment_source` — mocked enrichment
  `("Fresh", "Apple classic")` → source `"enrichment"`.
- `test_padded_ean_alias_shares_identity` — identity row `008710671203939` folds into
  `8710671203939`.
- `test_retailer_local_codes_keep_legacy_names` — `spar:88` pseudo-EAN: no identity
  row, `name_source` None, legacy display.
- `test_nameless_listings_keep_legacy_fallback` — no usable names → `display_name`
  None, `name_source` None (legacy path).

Fixture enforces chain filtering on the offer SQL and returns BOTH rows for the
identity SQL, per the guide. `lemma_lookup.reset()` in the fixture (module-global
cache); `lookup_enrichment_name` monkeypatched via `raising=False`.

## Decisions recorded

- **OpenAPI**: `display_name`/`name_source` NOT added to `_PRODUCT_OFFER_PROPERTIES` —
  the schema there pins only `chains`/`has_town_offer` extras and no test pins the
  product-level key set; leaving it out keeps the diff minimal (additive fields pass
  through since the routes use `openapi_extra` only). Revisit if #295 part-3 declares
  them.
- **Staples**: direct `_assemble_products` call unchanged (keyword default None), per
  guide; `tests/test_v2_staples.py` statement counter (counts `db.fetch` only) stays 1.
- **Golden byte pin**: `tests/test_search_category_intent_409.py::test_flag_off_matches_pre_change_response_bytes` (DB-backed, runs only in CI) pinned the exact search response bytes pre-#409; the additive `display_name`/`name_source` keys changed them, so the pin was re-captured to CI's deterministic digest `fea6640697ed...2c85d28fb2` (comment updated; flag-off behaviour itself unchanged).
- **Guide discrepancy**: `tests/test_search_rank_218.py` does not exist in HEAD or
  history (lead confirmed stale filename); replacement proving command used, as above.
- **Benign noise**: `uv run` prints `name table .../service/data/hr/chain_tags.tsv
  missing; using an empty table` — pre-existing, not a blocker.

## Rollback

`git revert` the feat commit (or checkout `4e367f1d` for v2.py); no DB migration, no data
writes, no crawler changes.

## Data clearance

Class code only (chain codes, EANs, public listing names). No client/member data.