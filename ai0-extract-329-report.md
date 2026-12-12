# AI0-ENRICH#1 — extract raw retailer names (issue #329, epic #305)

Lane: `lane/ai0-extract-329` at main `c88ca362`. Verdict: DONE.

## What was built

- `scripts/ai0/extract_names.py` — read-only extractor (SELECT only, no DDL,
  no writes to the DB):
  - `extract(conn, out_path)` → writes two JSONL queues:
    - product-name queue at `out_path`: one row per (chain, raw_name),
      fields `chain, raw_name, ean, unit, quantity, brand, category,
      source_row_hash, key`. Duplicate (chain, raw_name) collapses to the
      lowest-`chain_products.id` row; NULL ean rows are kept (`ean: null`).
    - store queue at `<stem>.stores.jsonl`: distinct (chain, store_name,
      address) rows plus `city`.
  - `row_key(raw_name, chain)` = `sha256("chain|raw_name")` (base key).
  - Row `key` per amendment [B24]:
    `sha256(chain|ean|raw_name|quantity|unit|source_row_hash|prompt_version|validator_version|model_id)`
    with `PROMPT_VERSION="ai0-display-names-1"`,
    `VALIDATOR_VERSION="ai0-validator-1"`, `MODEL_ID="qwen4-35b-a3b"`.
    `source_row_hash` = sha256 of the source row (id, chain_id, product_id,
    code, brand, name, category, unit, quantity), so any field change changes
    the key and invalidates the proposal.
  - Idempotent: deterministic ordering (chain, name, id) and keys → byte-identical
    output across runs.
  - Croatian diacritics preserved: `json.dumps(..., ensure_ascii=False)`, UTF-8.
  - CLI: `--dsn` (default `$DB_DSN`), positional out path.
- `tests/ai0/test_extract_names.py` — 6 tests against a scratch Postgres DB
  (created/dropped per session, peer auth; `AI0_TEST_ADMIN_DSN` to override,
  default `postgresql:///postgres`). Fixture: 3 chains (konzum/spar/lidl),
  duplicate raw name within and across chains, NULL-ean rows, diacritic names
  (Dječji, Čokolino, Šperl), duplicate store rows.

## RED → GREEN evidence

- RED: `evidence/ai0-extract-329/red.txt` — 6 errors,
  `FileNotFoundError: .../scripts/ai0/extract_names.py` (test written first).
- GREEN: `evidence/ai0-extract-329/green.txt` — `6 passed in 3.80s`.
- Prove command: `uv run pytest tests/ai0/test_extract_names.py -q` →
  `6 passed in 1.15s` (also `.venv/bin/pytest`, same result).
- `ruff check scripts/ai0/extract_names.py tests/ai0/test_extract_names.py` →
  `All checks passed!`

## Acceptance checklist

1. ≤3 files + CHANGELOG/report/evidence: yes.
2. `extract(conn, out_path)`, `row_key(raw_name, chain)`: yes.
3. One JSONL row per (chain, raw_name) with ean/unit/quantity/brand/category;
   second store queue: yes (tests assert fields and dedup).
4. [B24] key over all 9 components; any component change invalidates: yes
   (`test_work_key_follows_amendment_b24` mutates each component).
5. Idempotent + stable keys: yes (`test_extract_is_idempotent`).
6. Read-only SQL, no DDL in the script; service/, prod DB, basket_opt.py
   untouched: yes.
7. Diacritics preserved through JSONL: yes (`test_diacritics_survive_utf8`,
   raw-byte checks, no `\u` escapes).
8. Prove command green; ruff clean: yes.

## Notes

- Test DB is a scratch database dropped after the session; prod `cjena` DB
  untouched.
- Full suite not run (S ticket, focused per brief).