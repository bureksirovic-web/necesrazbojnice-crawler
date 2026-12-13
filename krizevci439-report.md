# krizevci439 report — remaining acceptance scope (lane 2026-12-13)

## What was done

The adapter (`crawler/store/krizevci.py`, chain `krizevci`) merged on main via
PR #487; #439 stayed open for (a) the stores.csv branch rows (deferred to the
#464 pattern — `get_mapped_store` returned nothing, lat/lon None) and (b) the
guide's new fixture test. Both are done in this lane.

### stores.csv branch rows (enrichment/stores.csv)

Rows 10701–10703 appended, chain `krizevci`, tokens 001/002/003 (the
adapter's store tokens; the seven census records include HQ + ŠAMUGA at the
same 001 address, so one row per physical branch, prices never duplicated):

| id | code | address | town | postcode | lat | lon |
|---|---|---|---|---|---|---|
| 10701 | 001 | P. Zrinskog 1 | Križevci | 48260 | 46.0220970 | 16.5466360 |
| 10702 | 002 | I. Z. Dijankovečkog 2 | Križevci | 48260 | 46.025795 | 16.545684 |
| 10703 | 003 | Trg K. Lukaša 3 | Sveti Ivan Žabno | 48214 | 45.945362 | 16.605370 |

- 001 has NO census coords; used the guide's OSM value — Nominatim node
  448144525 ("Ljekarna Križevci, 1, Ulica Petra Zrinskog"), re-queried live
  2026-12-13 in this lane, same node/coords. 002/003 from census
  (nodes n448144527 / n12863473544). Evidence:
  `evidence/krizevci439/geocoding.md`.
- ID range: rebase onto gh/main showed max 10700 (lepes rows merged), so
  10701+ chosen; open PR #570's 10694–10698 untouched, no collisions
  (`uniq -d` on column 1 empty).
- Verified `get_mapped_store` resolves all three tokens with the appended
  values (proving venv).

### Tests

- New `tests/test_krizevci.py::test_published_prices_and_missing_barcode` —
  the guide's exact acceptance fixture (published header + two rows;
  C004640/C014044, barcode 5703538933097/krizevci:C014044, price
  5.20/0.48, unit_price 0.02/0.48, anchor same, quantity 250/ML,
  special_price/anchor_price_date None). **It passed against merged main
  code on the first run** — the adapter already produced the table; recorded
  honestly in `evidence/krizevci439/red.log`, no red was observable.
- `test_iter_stores_yields_stores_with_provenance` previously asserted
  "lat/lon stay None" (the pre-#464 state); updated to assert the three
  appended records (address/city/zipcode/lat/lon per store).
- `crawler/store/krizevci.py` iter_stores docstring: the "append deferred
  to #464, lat/lon stay None" sentence now points at the appended rows.

## Proving

- Guide command (`~/Research/jobs/2026-12-06-cjena-hr/.venv/bin/python -B
  -m pytest --noconftest -p no:cacheprovider -o addopts= -qs
  tests/test_cakovec.py tests/test_istarske.py tests/test_pharmacy_barcodes_416.py
  tests/test_krizevci.py`): **99 passed** (`evidence/krizevci439/green.log`;
  guide's baseline was 64 without the new test).
- Full `uv run pytest -q -o addopts=`: 4349 passed, 474 skipped. One failure
  on the first full run — `tests/ai0/test_migration_336.py::test_scratch_startup_failure_leaves_no_container`
  — a docker scratch-container-name collision between two of my own parallel
  runs; passed on rerun and in the file re-run (12 passed), unrelated to this
  diff.
- `uv run ruff check .` + `ruff format --check` on the touched files: clean.

## Rollback

`git revert` of this lane's commit: rows back to None coords, the #464
deferral state returns.
