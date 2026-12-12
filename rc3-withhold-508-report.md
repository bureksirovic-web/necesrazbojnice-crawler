# lane rc3-withhold-508 — crawler#508 report

Ticket: bureksirovic-web/necesrazbojnice-crawler#508 — no unit quote can leave a
retail multipack with an unverified 16× weight. Parent ruling: WITHHOLD.

## Change

`service/routers/v2.py::_scale_unproven()` gains one narrow gate after the
existing contradictory-rate suppression: when the canonical pack is a
`name-slash` MASS multipack (pack_count > 1, non-wholesale) whose title carries
an explicit outer PACK marker, and no supplier row proved the scale (no rate,
or the #45 fallback signature), the division fails closed — headline price
kept, `unit_price_min = null`. No mass invented from the N/1 count.

Preserved: independently verified rates (supplier row's own unit price proves
the scale → released before the gate), contradictory-rate suppression, ordinary
retail slash conventions (piece rows, beverages), wholesale case-marker
behaviour, #506's quote-confirmed multipack mass (`source="quantity"` branch in
`canonicalise_pack`). `service/pack_size.py` untouched (read-only reference).

## Proof

- RED: `tests/test_pack_canonical_266.py::test_retail_multipack_missing_quote_withholds_unverified_mass`
  failed pre-fix with `assert 1.67578125 is None` — `evidence/rc3-withhold-508/withhold-red.txt` (EXIT=1).
- GREEN: same test passes — `evidence/rc3-withhold-508/withhold-green.txt`.
- Proving set: `tests/test_pack_canonical_266.py tests/test_pack_property_266.py
  tests/test_unit_metric_tools.py tests/test_basket_pack_parity.py` —
  **175 passed** — `evidence/rc3-withhold-508/prove-set.txt` (EXIT=0).
- `ruff check`, `ruff format --check`, `ty check` clean on touched files.

## RC3 replay (guide commands, 2026-12-12 sweep cache + /mnt/e/cjena/archive)

Original replay record located at
`scratch/sol-tempo-20261212/out/506.pr.md` (cache
`real-user-sweep-20261210/runs/2026-12-12/cache`, archive
`/mnt/e/cjena/archive`). Deviation: the record's `--quote-cache <same-cache>`
pointed at the cache DIRECTORY (no quotes.pkl exists there); the tool pickles
it and crashed with IsADirectoryError. Reran with the tool default
(OUTPUT/quotes.pkl, built from the archive) — the cache is only a speed
optimisation; quotes come from the archive.

- Post-fix replay: 9,533 matched / 1,011 unmatched of 10,544 — identical to
  the original record's counts (`evidence/rc3-withhold-508/replay.log`).
- `unit_metric.py --max-rate 1` post-fix: 501 defects, no_unit_price=501,
  coverage 86.64 % (baseline 86.64 %), rate 4.7529 % → gate FAIL;
  `evidence/rc3-withhold-508/unit-metric.log`.
- Pre-fix baseline replay (same cache, stashed fix): byte-identical
  `replayed.json` (`cmp` → IDENTICAL), same 501/4.7529 %/86.64 % — the 4.75 %
  gate failure is pre-existing at the base commit, NOT a regression of this
  fix. Zero changed rows: the broad sweep cohort lacks the six #508 products
  (as the ticket and #506's record state), so the intentional withholding is
  proven by the unit test, not visible in this cohort's aggregates.
  `evidence/rc3-withhold-508/replay-base.log`, `unit-metric-base.log`.

## Constraints

Separate worktree/branch from #506; `service/pack_size.py` untouched; no
production changes.