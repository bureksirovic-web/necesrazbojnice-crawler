# Lane report — intent-592 (crawler#592, S1 grocery I1·A Query intent lexicon)

Branch `lane/intent-592` from `82c93518` (gh/main 8d62841e era base; behind-only).
Guide: `crawler-592.md` + parent DECISION comment 7673744875 (binding).

## What shipped

1. **`data/taxonomy.yaml`** — new PRODUCT leaf per DECISION 7673744875:
   `kruh.tortilje` ("Tortilje", parent kruh, unit kom, inc [tortilja, tortilje,
   tortilla], exc [cips, cipsi, nachos, slana]). Leaf count 135→136; the pin in
   `tests/test_taxonomy.py` updated in the same commit (per lead).
2. **`data/staple-buckets.json`** — vendored verbatim from
   `necesrazbojnice@f64eff57:web/lib/data/staple-buckets.json` (34 buckets,
   sha256 recorded in provenance).
3. **`scripts/generate_query_intent.py`** (new) — deterministic generator.
   Inputs: taxonomy inc phrases (via `service/taxonomy.load_taxonomy`) + the
   34 staple buckets. Explicit reviewed mappings (CAT-6 fixtures, Q1 words with
   no bare inc phrase — ulje/jogurt/sir/luk/sol, #592 owner pairs, tortilja
   DECISION) preserved over generated matches (guide binding). Regeneration on
   unchanged inputs is byte-identical (verified: same sha256 twice,
   4d19fc35…055 pre-format inputs; re-verified after ruff format).
4. **`service/query_intent.py`** (new) — cached `load_intents()` +
   `resolve_query(query)`. Resolution: exact folded key in `queries` first
   (curated + staples), else inc/exc matcher over the generated per-leaf block,
   longest inc phrase wins (A7 kava-fix rule → "tortilja cips" beats bare
   "tortilja"), exc vetoes leaf; folds diacritics/đ/case/whitespace. Returns
   `{leaf_ids, commodity[, variant]}`; blank/unknown → None. Commodity: folded
   singular Croatian identifiers (bucket `id` for staples, e.g. `tortilja_cips`).
5. **`data/query_intent.yaml`** — regenerated: 55 queries, 892 lemma rows,
   136-leaf inc/exc block; provenance now names `data/taxonomy.yaml` (sha256)
   and the staple-bucket upstream pin; #415 top-500 caveat retained.
6. **`tests/test_query_intent.py`** — 9 tests: the 4 pre-existing CAT-6
   fixtures (provenance test updated to the generated provenance), plus
   all-20-Q1-words, owner pairs + tortilja DECISION + skyr variant, all-34
   staple buckets, folding/whitespace/qualified milk-coffee/None, and
   no-non_food-leaf for generated intents.
7. **CHANGELOG** — entry under Unreleased.

## Why coverage was 3/25 before

There was no loader at all: `data/query_intent.yaml` was a static 13-key
fixture snapshot (CAT-6 #408) and only `tests/test_query_intent.py` read it;
no `service/query_intent.py` existed (RED = ImportError). The fix is exactly
the brief: generate the lexicon from the taxonomy and add the loader.

## Results

- RED: `uv run pytest tests/test_query_intent.py -q` → ImportError
  (`evidence/intent-592/red.log`).
- GREEN: proving command → 9 passed; full suite
  `uv run pytest -q -o addopts=` → see green.log. First full run: 1 failed
  (`tests/ai0/test_migration_336.py::test_scratch_startup_failure_leaves_no_container`)
  + 3 errors (`tests/test_ai_enrichment.py` scratch-pg docker race) — all four
  pass in isolation (31 passed) and are docker-container races under load,
  not this diff (no DB/docker code touched). Baseline confirmation at
  `82c93518` (worktree /tmp/base-82c93518): see baseline note below.
- ruff check + ruff format --check clean on the three new/edited py files.

## Acceptance checklist

- [x] taxonomy leaf kruh.tortilje (PRODUCT decision, verbatim fields)
- [x] data/query_intent.yaml generated from inc + 34 staple buckets
- [x] service/query_intent.py loads it (resolve_query per guide)
- [x] owner pairs: tikvice/krastavci→[povrce.krastavci], tortilja čips→[sl.cips]
      (commodity tortilja_cips), čokolino→[tj.zitarice], tortilja→[kruh.tortilje],
      skyr borovnica→[skyr]+variant borovnica
- [x] all 20 Q1 core words resolve to taxonomy-valid leaves
- [x] edge cases: diacritics/uppercase/whitespace; qualified mlijeko/kava keep
      specific leaves; all 34 buckets resolve; blank/unknown → None; regeneration
      byte-identical; no generated grocery intent targets non_food
- [x] reviewed mappings preserved over generated matches (guide binding)

## Deviations / notes

- Lead extended lane-owners to include scripts/generate_query_intent.py,
  data/staple-buckets.json, tests/test_taxonomy.py (stale cat1 lane checked).
- Q1 curated words ulje/jogurt/sir/luk/sol map bare nouns to the leaf family
  (e.g. jogurt → [jogurt.tekuci, jogurt.cvrsti, jogurt.vocni]) — the taxonomy
  has no bare inc phrase for them; documented in the generator.
- Full-suite docker scratch-pg tests are flaky under load (pre-existing
  pattern documented in CHANGELOG #555/#336 entries).