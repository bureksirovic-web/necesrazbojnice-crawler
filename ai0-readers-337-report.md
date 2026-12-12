# AI0-ENRICH#9 — readers for the reviewed enrichment tables (cjena-crawler#337, epic #305)

Lane: impl-ai0-readers-337, worktree `/home/tomi/worktrees/necesrazbojnice-crawler/ai0-readers-337`,
branch `lane/ai0-readers-337` from main `a5960377` (includes #551 migration tables + #329 extract).

## Verdict

DONE. `load_reviewed_names()` / `load_synonyms()` implemented, tests red-first proven,
18 passed on the proving command, ruff clean, existing #296/#297 enrichment tests green.

## Files (owned, hook-enforced)

- `service/ai_enrichment.py` (new) — the readers.
- `tests/test_ai_enrichment.py` (new) — red-first suite.
- `CHANGELOG.md` — one Unreleased note.
- `evidence/ai0-readers-337/` — red-first + green logs.

No router edits, no migrations, no prod DB access, no credentials, no #296 fallback change.

## Public interface (coordinated with D on #333)

- `load_reviewed_names(fetch=None, *, refresh=False, csv_path=None) -> dict[str, ReviewedName]`
  keyed by `global_ean_key`; `ReviewedName(display_name, brand, source, review_status,
  batch_id, tier)` with `.to_enrichment() -> (brand, name)` — the exact #296 shape the
  RC7 `display_name` path consumes as `canonical_name(enrichment=...)`.
- `load_synonyms(fetch=None, *, refresh=False) -> dict[str, Synonym]`
  (`term, kind, target, source, review_status, batch_id`) for the RC2 query-expansion hook.
- `lookup_reviewed_name(ean)` / `lookup_synonym(term)` — hot-path dict lookups on the
  published snapshot; no DB/filesystem/network work after preload.
- `invalidate_cache()` — whole-snapshot replacement for the #338 rollback drill and tests.
- `fetch` contract: `fetch(sql) -> list[dict]`; raising (relation absent, etc.) degrades
  to fallback, never to an error. Async callers (router preload) wrap their asyncpg fetch.

## Behaviour pinned by tests

1. **Table when present, fallback chain**: review tables read when they exist; names fall
   back to the #296 comma-separated `products.csv` (NOT a TSV, per the ENRICHED guide),
   then to nothing; synonyms have no file fallback. Absent table → CSV → {} — never an
   exception (docker tests against a real migrated scratch postgres AND a bare one).
2. **Precedence manual > reviewed > raw**: `source='human'` (manual) outranks
   `review_status='reviewed'`, which outranks `auto_validated`; table rows outrank the
   CSV per key; CSV fills only uncovered keys.
3. **Visibility**: names need `review_status IN (reviewed, auto_validated)`; synonyms
   additionally the #333 kind allowlist (`synonym`, `colloquial`, `brand_alias`).
   `proposed`/`quarantined`/`rejected`/`rolled_back` never surface. NULL display names
   skipped (never guessed), unglobal EAN keys (`chain:999`) skipped.
4. **Determinism**: same key in conflicting batches resolves by `(tier rank, batch_id, id)`
   — proven order-independent (both row orders give the same winner).
5. **Cache**: one read per process; same object on repeat calls; `invalidate_cache()` /
   `refresh=True` replace the snapshot whole (identity changes, fetch count grows).
6. **Rollback (#338 contract)**: after `review_status='rolled_back'` + invalidate, the
   stale batch never resurfaces; the rest of the table survives.
7. **Hot path**: after preload, 50 lookups with `Path.open`, `enrichment_names._read_table`
   and `socket.create_connection` all poisoned → zero new fetch calls, no exceptions.
8. **UTF-8**: `Dječja hrana Čokolino 500 g`, `ćokolino → čokolino` preserved byte-for-byte
   through DB and fallback paths.
9. **Malformed fallback**: CSV missing a required column → empty, no guesses.

## IMPLEMENTATION decisions (not in the spec text, recorded for D/#333 coordination)

- `auto_validated` (validator-approved, gate-passed per #333) is visible, ranked below
  `reviewed` and above raw. The spec's three tiers (manual > reviewed > raw) are honoured;
  auto_validated sits between reviewed and raw as the validator-approval tier.
- The CSV fallback merges per key (table rows win, CSV fills gaps) rather than replacing
  wholesale, so "raw catalogue fallback" coexists with reviewed rows in one table —
  matching the guide's fixture list (human precedence / reviewed rule / raw fallback /
  no record in one run).
- `review_status='raw'` + `source='retailer_raw'` labels on CSV-tier entries are synthetic
  tier labels on the dataclass, not DB vocabulary.
- Tie-break within a tier is `(batch_id, id)` max — lexicographic batch_id, then insertion
  id; a pure function of the rows, never input order.

## Proving

- RED: `.venv/bin/pytest tests/test_ai_enrichment.py -q` before the module existed →
  `ModuleNotFoundError: No module named 'service.ai_enrichment'` (`evidence/ai0-readers-337/red-first.txt`).
- GREEN: `18 passed` (`evidence/ai0-readers-337/green.txt`), docker scratch postgres via
  the exception-safe `_ScratchPg` pattern from `tests/ai0/test_migration_336.py`
  (90 s readiness window, container cleanup on startup failure); skip-with-reason guard
  when docker is unavailable (docker was available on this run).
- `ruff check` + `ruff format --check` clean on both files.
- Existing enrichment tests: `tests/test_enrichment_names_rc7.py` +
  `tests/test_api_names_rc7.py` → 12 passed (no regression in the #296/#297 path).
- No LLM call anywhere in the module; p95 search is untouched (no router edits — the
  RC7/RC2 hook tickets wire the loaders in; end-to-end p95 belongs to the integration check).

## Rollback

Revert the squash commit; nothing reads the tables until the hooks wire the loaders in
(the #336 migration contract: "nothing reads these tables until the RC7/RC2 loaders opt in").

## Blockers

None.

## CI rounds (history)

1. Run 49030041680 — build FAIL: `ty` unresolved-attribute on the dynamic `fetch.calls`
   double → fixed by typing the fetch double as a callable class (`_FakeFetch`).
2. Run 49031569417 — build FAIL: `ty` invalid-raise on `raise last` (`BaseException | None`)
   → fixed by re-raising the final attempt's exception directly; also the local full-suite
   round had hit an environmental postgres-in-container death mid-seed, so the scratch-pg
   fixtures now retry with a fresh container (3 attempts) before failing.
3. Run 49032320330 — CI GREEN (build 11m51s, gitleaks, pip-audit all pass); lane-check
   local: 4219 passed, 474 skipped.