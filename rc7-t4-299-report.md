# #299 (RC7-T4) — product detail rejects degenerate EANs before lookup: lane report

Guide: ENRICHED (codex gpt-6.3-astra, main 24d7f55a; prerequisite #298 merged
in 24d7f55a via PR #556). Lane: rc7-t4-299, branched from gh/main e3602f35.
Files: common/barcodes.py, service/routers/v2.py,
tests/test_scan_ean_1229.py (new). Nothing else touched: normalize_barcode,
KNOWN_SAMPLE_EANS, EAN keys, checksum validation, raw_name, accessory
filtering, relevance tiers, ranking, quantities, unit prices, #222 suffix
semantics, basket endpoints, basket_opt.py, photo/history endpoints,
Croatian text, production resources — all untouched.

## The defect
GET /v2/products/{ean}/ served sample slots: all-zero barcodes and known
chain sample EANs (incl. zero-padded variants) went through normalization and
the products lookup like real keys.

## The fix
- common/barcodes.py: `is_degenerate_ean(barcode)` after
  `is_known_sample_ean` — reuses `is_all_zero_barcode` and
  `is_known_sample_ean` (zero-stripped comparison, so padded variants match).
  Synthetic `chain:code` keys contain ":" and are never degenerate.
- service/routers/v2.py: import extended; `product_detail` rejects
  `is_degenerate_ean(ean)` BEFORE `normalize_barcode` and the database
  fetchrow, raising the existing 404 format
  `{"detail": "Product with EAN <ean> not found"}` with the submitted EAN.
  Checksum enforcement left to RC7-T8 per the guide decision.

## Proofs (red first)
- tests/test_scan_ean_1229.py, 8 tests: parameterized 0000000000000 and
  8999999999971 → 404 with the exact detail, ZERO db calls (fetchrow never
  reached); edge cases 00000000 → 404, 08999999999971 → 404 (padded sample),
  spar:0000000000000 → 200 (synthetic key preserved), 2001234500009 → 200
  (restricted key), 4006381333932 → 200 (invalid checksum still served),
  4006381333931 → 200 (valid control); 200-path asserts exactly one db call.
- Red first: pre-fix run failed the degenerate parameters (200 instead of
  404). Mutation (guard removed): degenerate parameters red again; restored:
  8 passed.
- Guide proving commands: `uv run pytest tests/test_scan_ean_1229.py
  tests/test_barcodes*.py` → 30 passed; `uv run ruff check` clean;
  `uv run ruff format --check --diff` → 502 files already formatted;
  `uv run ty check` clean.

## Rollback
Revert the scoped PR (lane/rc7-t4-299).
