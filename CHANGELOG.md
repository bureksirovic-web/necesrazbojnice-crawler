# Changelog

## Unreleased

- AI-0 extract (issue #329, epic #305): `scripts/ai0/extract_names.py` dumps
  distinct raw retailer names per EAN into JSONL work queues (read-only SQL).
  One row per (chain, raw_name) with ean, unit, quantity, brand/category; a
  second queue lists distinct store/branch names (chain, raw store name,
  address). Row keys follow amendment [B24]:
  `sha256(chain|ean|raw_name|quantity|unit|source_row_hash|prompt_version|validator_version|model_id)`.
  Croatian diacritics preserved verbatim (UTF-8, `ensure_ascii=False`).
  Tests in `tests/ai0/test_extract_names.py` (scratch Postgres fixture DB).