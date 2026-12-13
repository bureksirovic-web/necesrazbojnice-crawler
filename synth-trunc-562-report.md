# synth-trunc-562 — crawler#562 residual (zoocity/europa92 import_row_count_mismatch)

**Root cause:** synthetic barcode `f"{chain}:{product_id}"` (common/barcodes.py synthesize_chain_code) exceeded products.ean VARCHAR(50) when product_id was a long product name. The importer (#717) skipped the product row + its price rows → gate import_row_count_mismatch rejected the chain-day. Measured 2026-12-12 (scratch pg repro): zoocity 60 chars/€41.00 row; europa92 54 chars/€129.99 row.

**Fix:** truncate the product_id tail so the whole code ≤ 50 chars (prefix kept). MAX_BARCODE_LENGTH=50 defined in common/barcodes.py (VARCHAR(50)/#717, centar_tehnike precedent).

**Red-first:** test_synthesize_truncate_562.py (5 tests) — red at main (zoocity len 60 > 50), green after. ljekarna_fett barcode test updated to truncated form.

**Prove:** `uv run python -m pytest tests/ -q` → 4136 passed, 473 skipped.

**Rollback:** `git revert` — codes over 50 again; zoocity/europa92 reject daily.
