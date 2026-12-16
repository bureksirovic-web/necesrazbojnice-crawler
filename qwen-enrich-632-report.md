# cr#632 ENRICH-WEB 5 — OFF exact-barcode load: quarantine, allergen age, attribution, photo queue

Branch: `lane/qwen-enrich-632` (rebased onto `7dd11339` = cr#670 merge).

## What shipped

1. **`scripts/off_import.py`**:
   - `--dump-date` REQUIRED (fail closed, rc=2); `dump_midnight_epoch` UTC.
   - Canonicalisation: incoming codes and allowlist through `normalize_barcode`
     (GTIN-14/leading-zero variants); GS1 restricted circulation numbers rejected.
   - Freshness quarantine (`freshness_quarantine`): missing/malformed/future
     `last_modified_t` or edited within 30 days of the dump do not load;
     exactly 30 days qualifies (guide edge case). Quarantined duplicate codes
     never suppress a later eligible row (`seen` marked only on load).
   - Allergen age (`allergens_too_old`): allergens load only from records under
     three calendar years old (exactly three suppresses them); displayed
     allergens always carry `check_pack` (in `sources`); OFF tags normalised
     (`en:milk` -> `milk`).
   - Photo queue: `--photo-queue` JSONL, deduplicated by (source, ean,
     image_url), source `off`.
   - Idempotent writes: `upsert_rows` (COPY into temp table + INSERT ON
     CONFLICT (ean) DO UPDATE); other-source facts never deleted.
2. **`service/product_info.py`**: OFF-contributing records carry
   `attribution` (binding Croatian wording), `database_license` `ODbL 1.1`,
   and `check_pack` when OFF allergens present; `filter_for_display` exposes
   them (OFF = public right).
3. **`scripts/enrich/off_report.py`** (new): read-only staging coverage
   report reusing ceiling.py `load_catalogue`/`scan_off`/`_weighted`; reports
   distinct currently-listed grocery-scope products with label facts and a
   decodable photo against the parent-set targets (>= 10,000 / >= 20,900 =
   90% of the #628 union ceilings). Staging run pending.

## Tests

- `tests/test_off_import.py` (new, 7 tests): the guide's fixture
  (`test_off_exact_match_quarantine_and_allergens`), provenance/check_pack,
  three-year allergen suppression, missing/future timestamps fail closed,
  restricted/unmatched codes, quarantined-duplicate-no-suppress, dump-date
  required.
- `tests/test_product_info_178.py` (+2): attribution/licence/check_pack on
  OFF records; chain-only records carry none.

Prove: `.venv/bin/python -B -m pytest -s -p no:cacheprovider --basetemp=.pytest-off-632 -q tests/test_off_import.py tests/test_product_info_178.py` -> 22 passed.
`uv run ruff check` + `uv run ty check` clean.

## Rollback

`git revert` — import reverts to plain COPY; no schema change.
