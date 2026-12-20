# Lane report — typed-basket-596 (crawler#596 [S1][GROCERY R4·A])

Branch `lane/typed-basket-596`, worktree `/home/tomi/worktrees/necesrazbojnice-crawler/typed-basket-596`.
Guide: `/home/tomi/Research/jobs/2026-12-06-cjena-hr/codex-enrich-20261211/crawler-596.md`; DECISION comment 7675017249.

## What changed

- `service/basket_lines.py`
  - Added `BasketLinesResponse` + nested models: `BasketChosenOffer`, `BasketNearbyOffer`, `BasketSuggestion`, `BasketLine`, `BasketStore`, `BasketRankingEntry`, `BasketSplit`, `BasketAmbiguousLine`. `BasketStore` model validator: `complete=True` requires a non-null `total`.
  - `_LOYALTY_CONDITIONAL_TOKENS` + `_is_conditional_sale` — DECISION predicate: diacritic-folded lowercased `special_sale_type` contains kartica, card, vjeran, loyalty, club, coupon, voucher, bonus, plus, gratis, poklon, 1+1, 2+1, 3+1, n+1 → `conditional=True`; everything else (plain AKCIJA/Akcija/sale/promo) stays an ordinary `is_special` discount.
  - `_Candidate`: new `conditional`/`wholesale_case` fields. `_offer_pack` returns the canonical `wholesale_case` too. `_evaluate_candidate` computes the listing's wholesale flag and initial conditional from the row.
  - `_query_line_candidates`: retail-comparison rank puts `(conditional, wholesale_case)` first — ordinary retail offers beat cheaper flagged quotes; ties keep the #595 precedence chain unchanged. The winners loop refreshes `conditional` per winning row (same ordinal read as price_date/is_special); suggestions carry `store_id`, `chain_product_id`, `price`, `conditional`, `wholesale_case`.
  - `_ean_line_prices`: cheapest ORDINARY (non-conditional, non-wholesale-case) quote wins per (store, ean) via `_cheapest_price_rows`; a flagged quote wins only when no ordinary quote exists for that store, carrying its flags. Chosen payload carries the identity + flags.
  - `_nearby_line_prices`: nearby offers carry `store_id`, `chain_product_id`, `conditional`, `wholesale_case` (listing fetched by id). Both representations in `basket_lines_response` (canonical `nearby_suggestions` list + cell mirror) agree; the query-line chosen payload gained `store_id=sid`, `chain_product_id`, `conditional`, `wholesale_case`. Quantity pricing and the never-contributes-to-totals rule preserved.
- `service/routers/v2.py`: import `BasketLinesResponse`; `response_model=BasketLinesResponse, response_model_exclude_unset=True` on `/basket/lines` and the `/basket-lines/` alias (same handler, keeps alias shape).
- Tests: new `tests/test_basket_lines_schema.py` (7 tests: identity+complete-total with the guide fixture incl. `total→None` ValidationError; fuzzy brasnno suggestion identity/€1.40/missing/ranking; shared quotes preserve each winning store's identity; conditional/wholesale cannot win retail (and win flagged when alone); nearby mirror↔canonical agreement + no totals contribution; OpenAPI 200 → `BasketLinesResponse` $ref; the DECISION token ruling). Updated exact-dict assertions: `tests/test_basket_lines.py` suggestions fixture, EAN chosen key set, punitovci nearby dict (store_id=4, chain_product_id=3 per the offers_db insertion order); `tests/test_basket_large_list_517.py` two suggestion dicts + `CheckedQuote` keyed fields (+`special_sale_type`).
- CHANGELOG entry under Unreleased.

## Decisions

- Product ruling applied verbatim (comment 7675017249); no new product questions. IMPLEMENTATION answers followed: int store_id/chain_product_id, numeric price, bool conditional/wholesale_case, nearby quantity pricing preserved.
- Not touched: request validation, DB schema, adapters, frontend, split thresholds, #595 ranking precedence (flag-pair inserted before the existing rank chain; within-flag ordering unchanged), #579 facts.

## Evidence

- RED: `evidence/typed-basket-596/red.log` — 7 failed (guide test + siblings).
- GREEN: `evidence/typed-basket-596/green.log` —
  - `uv run pytest tests/test_basket_lines_schema.py -q` → 7 passed.
  - `uv run pytest -q -o addopts=` → **4351 passed, 474 skipped** (skips are the pre-existing "no local postgres reachable via sudo" environment skips; no failures).
  - `uv run ruff check .` → All checks passed; `ruff format --check` on the 5 touched py files → already formatted.
  - `uv run ty check` → All checks passed.
  - `evidence/typed-basket-596/openapi.json` exported with the guide command; references `BasketLinesResponse` (4 occurrences).
