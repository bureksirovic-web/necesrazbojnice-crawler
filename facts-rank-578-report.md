# cr#578 — Search ranks by facts: leaf + lemma first, text second, price third

Lane: `lane/facts-rank-578` (worktree `facts-rank-578`), branch from gh/main ad039cf6.

## What shipped

- **New `service/facts_rank.py`** — `rank_by_facts(products, query, *, intent=None, lemma_lookup=None)`:
  one bulk `facts_for` call per request (order + multiplicity preserved), intent from
  `resolve_query`, query lemmas through the same offline lemma table the search predicate uses.
  Tiers: 0 = published facts on an intent leaf with commodity/lemma match; 1 = intent leaf,
  no match; 2 = other leaf; 3 = no published fact → legacy position kept exactly. Inside a
  tier: legacy `_search_tier` desc, local before national fallback, ascending eligible price
  (min positive chain `min_price`), original position. Annotates rows with a private `_facts`
  dict (leaf, commodity, brand, variant).
- **`service/routers/v2.py`** — `SEARCH_FACTS=1` (default OFF) opts in via `_facts_rerank`
  (fail-open to the legacy order); called AFTER the legacy sort and BEFORE truncation in both
  the intent branch and the town branch. `_assemble_products` retains the private
  `_product_id` through EAN grouping (`payload["_product_id"] = pids[0]`); `_product_id` and
  `_facts` are stripped before serialization.
- **`service/search_groups.py`** — `group_search_cards` groups facts-annotated rows by
  (facts leaf, facts commodity, normalized facts brand, facts variant, unit family, wholesale);
  the commodity joins the key so krastavac and tikvica under povrce.krastavci never collapse.
  Emitted card fields unchanged; unannotated rows keep the legacy path exactly.

## Edge-case contract (tested)

| Case | Behaviour | Test |
|---|---|---|
| Flag off | legacy order, legacy name-driven grouping, no private fields | `test_flag_off_preserves_legacy_response` |
| Missing/quarantined/unknown facts | legacy ranking preserved exactly (tier 3 keeps position) | `test_missing_facts_preserve_legacy_ranking` |
| Missing intent (unknown query) | response exactly the flag-off response | `test_unknown_intent_preserves_response_exactly` |
| Local vs national fallback, same tier+price tier | local first | `test_local_precedes_national_fallback` |
| Duplicate EANs | product identity kept (`_product_id` per row), group members/sizes per row | `test_duplicate_eans_keep_identity_and_sizes` |
| Separate variants/brands/unit families/wholesale | key components kept distinct in grouping | key contract in `group_search_cards` |

## Tikvice fixture (owner case)

Query `tikvice` → intent leaf `povrce.krastavci` (curated owner mapping), commodity
`tikvica`. Products: 1 krastavac (bq 1, min 0.50), 2 tikvica (bq 1, chains konzum 1.50 /
lidl 1.20), 3 tikvica (bq 2, min 2.00). Expected: order [2, 3, 1] — leaf+commodity match
beats the cheaper krastavac; ascending price inside the matched tier; one group
sizes=[1,2], count=2, cheapest shop lidl at 1.20. → `test_tikvice_leaf_and_lemma_beat_price`.

## Judge pools

`web/acceptance/expect/judge-pools.tsv` (job repo `origin/main`, 26 073 data rows) is read
per query (first 300 rows/query); the target/not labels are assertions only: every target row
must outrank every non-target row of the same query. 20 parameterisations, all green
(čokolino pool is all-target → vacuous, guarded).

## Proof

- Red first: `evidence/facts-rank-578/red.log` (6 failed — `service.facts_rank` absent).
- `uv run pytest tests/test_facts_rank.py -q` → **26 passed**.
- Full suite `uv run pytest -q -o addopts=` → **4407 passed, 475 skipped**
  (first run: 1 flaky failure in `tests/ai0/test_migration_336.py::test_scratch_startup_failure_leaves_no_container`,
  passes in isolation and on rerun; unrelated to this lane).
- `ruff check` + `ruff format --check` + `ty check` on touched files: clean.

## Rollback

`git revert` the lane commit; `SEARCH_FACTS` defaults OFF, so production behaviour is
unchanged until the flag is set.