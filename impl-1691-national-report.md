# impl-1691-national — national fallback for non-grocery chains in /v2/search (crawler#544)

Lane `lane/impl-1691-national` from base 3508387. Split from hr#1691 S1
(/v2/search town scope has no national fallback for non-grocery chains;
Đakovo 'iphone' category=elektronika returned only grocery offers although
bigbang/centar_tehnike/hgspot/instar/links carry 1,611 iPhone SKUs with EAN
and 2026-12-11 prices).

## What changed

### service/routers/v2.py

1. **`category` query param on /v2/search/** — new param mapped through
   `_SEARCH_CATEGORY_PARAMS` onto the chain registry categories
   (`service/chain_categories.py::get_chain_category`): elektronika +
   namjestaj → electronics_home, sport, odjeca → fashion, auto, knjige →
   books, drogerija, ljekarna, beba, ljubimci, grocery/hrana. Candidates are
   restricted to chains whose registry category equals the mapped category,
   intersected with an explicit `chains=` when both are given. **Unknown
   category → 422** (IMPLEMENTATION decision, documented in the param
   description: fail loudly rather than silently ignore a typo'd filter;
   the web owns user-facing wording). Direct non-HTTP callers that leave the
   Query default sentinel in place are treated as no filter.

2. **National fallback** — after the town-scope and 20 km-nearby candidate
   passes, when `town` is given and no `store_id` selection is active, a
   separate national candidate pass runs over the eligible non-grocery chains
   (`get_chain_category` not in {grocery, other} — the guide's binding
   decision), from all of their stores outside the town scope. Local and
   nearby matches keep priority: they matched first and the national pass
   excludes already-matched product IDs. The national pass runs BEFORE
   truncation (guide decision: separate national candidate and price pass
   before truncation; rank device class first, then local, nearby, national
   — the existing tiering does this via `_apply_town_relevance_tiering`).
   `_build_products_response` gains `national_store_ids`/`national_locations`
   kwargs: national stores join the price scope; their locations carry
   `nearby=True`/`outside_town_scope=True` with the actual source town, so
   the existing representative, `has_town_offer` and out-of-town/online
   wording (#1585 `price_scope`) apply unchanged. Fail-open: a cancelled
   national probe degrades honestly (`degraded=True`), never a 500.

3. **price_scope attribution** — the existing enum is ["store", "chain"]
   (guide decision: reuse `price_scope="chain"` and actual source town; web
   owns wording). National fallback offers are attributed as `chain` with the
   national source branch (`store_id`/`store_key`/`store_name` = the Zagreb
   bigbang branch, `store_town_name` = Zagreb, `offer_scope` = "nearby",
   `town_name` = Zagreb), distinguishing them from ordinary in-scope chain
   aggregates by the out-of-town store town.

4. **Accessory demotion** — unchanged mechanism (`_payload_accessory_demoted`
   already query-aware): for a bare model query ('iphone 15') the device
   ("Apple iPhone 15", no marker word) outranks the case ("Maskica za iPhone
   15", marker "za" demoted); explicit accessory queries ('maskica za
   iphone') keep accessories because "maskica"/"za" intent flows through the
   existing tiers. Pinned by tests.

### tests

- `tests/test_search_store_identity_425.py`: SearchDB extended with store 16
  (Zagreb-only bigbang, chain_id 3, excluded from town locations), an
  opt-in electronics dataset (`db.electronics`, three 2026-12-11 bigbang
  offers: iPhone 15 @ 699.00 EAN 169000000001, Maskica @ 9.99 EAN
  169000000002, Galaxy S24 @ 599.00 EAN 169000000003), scope-respecting
  fake candidate selection, and listing-to-store chain equality replacing the
  hardcoded speed169 validation. New
  `test_electronics_national_device_before_case`: Đakovo +
  category=elektronika → EANs [device, case] in order, chains[0]
  (699.0, 16, "bigbang:BBZG", "Branch 16", "Zagreb", "chain"),
  has_town_offer False; repeated for q=iphone, q=samsung galaxy, limit=1.
  Milk fixtures untouched (12 original tests still green).
- `tests/test_electronics_national.py` (new): local eligible offer suppresses
  national fallback; explicit accessory query keeps accessories; unknown
  category → 422; category ∩ chains= intersection (empty intersection →
  honest empty 200); duplicate EAN merges local + national offers (no
  duplicate EANs, device first, no grocery leakage); hr missions-data.ts
  probe terms (televizor, tanjur, lopta, pelene, akvarij, termometar,
  akumulator, bilježnica) don't crash and return honest results.

## Acceptance

1. Đakovo iphone/elektronika returns bigbang national offers —
   `test_electronics_national_device_before_case` proves it with the seeded
   fixture.
2. Device ranks above case for bare model query; explicit accessory queries
   keep accessories — both tests above.
3. No grocery leakage (national chains exclude grocery/other), no duplicate
   EANs (grouping unchanged), no selected-store widening (national pass
   skipped when `store_id` is set) — pinned in tests/test_electronics_national.py.
4. Probe terms from hr missions-data.ts don't crash —
   `test_hr_probe_terms_do_not_crash`.

## Evidence

- red.log: 6 failed (device-before-case, local-suppression, accessory,
  422, intersection, duplicate-EAN) before the implementation —
  evidence/impl-1691-national/red.log
- green.log: 8 passed after — evidence/impl-1691-national/green.log
- Full suite: 4164 passed, 473 skipped (`uv run --frozen pytest -q`);
  ruff check clean on all changed files.

## Deviations

- The 425 guide's fixture sketch (store 16 excluded from db.locations,
  `db.rows` with listing ids 101/102) was implemented with the ticket's
  concrete seed (three products incl. EAN 169000000003, 699.00/9.99/599.00
  at 2026-12-11) as the ticket's own test spec requires; the guide's
  "(799.0, 16, ...)" quote was superseded by the ticket's 699.00.
- `category` maps both `elektronika` and `namjestaj` to
  electronics_home (the registry has no separate furniture category;
  bauhaus/jysk/ikea are electronics_home).

## Reviewer fix round (PR #548, head 6fca64a1 → next)

1. **S2 — `national_fallback` field:** town-scoped product rows now carry
   `national_fallback` (bool), mirroring `has_town_offer`'s exact
   convention: present on every town-scoped row, `true` when any product in
   the EAN group came from the national candidate pass, `false` otherwise;
   absent when no town is selected (national pass never runs). Pinned by
   `test_national_fallback_field_convention` and assertions in the
   local-suppression and 425 device-before-case tests. hr#1696's
   `SearchHit.nationalFallback` mirror now has a producer.
2. **S3a — cancelled national details:** `_search_store_details` on the
   national path is now wrapped in its own `QueryCanceledError` handler:
   the national matches are dropped (local results kept), `degraded=True`,
   and `national_store_ids` cleared — no more mislabelled
   `has_town_offer=True` on a degraded 200.
3. **S3b — CHANGELOG count:** the electronics file now genuinely has 7
   tests (the fix round added the convention test); the entry lists them.
4. **CI fallout (head 397df97a):** the #409 flag-off byte-digest pin broke
   on the additive `national_fallback` key — re-pinned to
   `8e2d2294...` (verified against a scratch PG at the 33859 test server);
   `tests/test_search_category_intent_409.py` added to lane ownership.