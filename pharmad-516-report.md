# pharmad-516 lane report — #516 S3 nits verification

## Nit 1 (ordinal wording) — ALREADY FIXED, verified here
Commit dcfb9290 (merged via PR #537) corrected the SALE_ROW comment: the Omron row
is product #11 of 699 and the first `posebni_oblik_prodaje=da` row in
evidence/pharmad-442/aktualni.xml. Independent verification 2026-12-13:
- total proizvodi in capture: 699 ✓
- `<sku>C009407</sku>` at position #11 ✓
- first "da" row (all da rows: 11, 13, 37, 38, 39) ✓
- captured row byte-equal to SALE_ROW in tests/test_pharmad.py (whitespace-normalized) ✓

## Nit 2 (stale PR #512 body) — recorded, no action
PR #512 body cites old head c1e2d1d8 and a 3753-test count, superseded by the
force-push (final merged head 5546e26d). Body not edited (merged PR); this note
is the record per the guide.

## Proving commands (guide)
- `uv run --offline --no-sync ruff check crawler/store/pharmad.py tests/test_pharmad.py` → All checks passed
- `uv run --offline --no-sync pytest -q tests/test_pharmad.py` → 26 passed

No data edits, no adapter/test/fixture/CHANGELOG changes (guide: none needed).
