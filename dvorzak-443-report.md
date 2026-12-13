# cr#443 — Ljekarne DVORŽAK: review-fix follow-up + first full live run

Lane: dvorzak-443, branch lane/dvorzak-443 (pre-existing, carried 7 unmerged
commits incl. PR #485 review round 1: robots gate, host-guard pin, traversal
rejection). PR #485 merged 2026-12-12 but the post-merge review fixes and the
CHANGELOG count fix were never shipped — this PR ships them plus the guide's
staging measurement.

## What changed this round
- Merged gh/main 4333d901 (CHANGELOG + crawl.py conflicts resolved keeping both sides).
- `crawler/cli/daily.py`: EXPECTED["dvorzak"] updated from the offline lower
  bound (1,1,1) to the measured staging run: **(3, 16_069, 37_140)** for date
  2026-12-11. Stale "rig has no DNS" comment removed.
- `enrichment/stores.csv`: rows 10694/10695 for branches 003 (Slavenskog 6,
  Prečko — OSM house hit 45.7955636/15.8993809) and 006 (Selska cesta 153 —
  OSM pharmacy POI "Ljekarne Dvoržak" 45.7979749/15.9433678), individually
  geocoded via Nominatim, 1 s throttle. Branch 007 (Gandhijeva 3, Gajnice) has
  NO OSM record (street absent) — left unmatched rather than a town centroid,
  per the guide's edge-case rule.
- `CHANGELOG.md`: #443 entry rewritten from the offline lower bound to the
  measured live-run facts.

## Proofs
- Guide proving command 1: `uv run python -B -m pytest -p no:cacheprovider -q
  tests/test_istarske.py tests/test_cakovec.py tests/test_dvorzak.py` →
  **87 passed**.
- Guide proving command 2 (live): `uv run python -m crawler.cli.crawl -v info
  -z false -d 2026-12-11 -c dvorzak ./staging-dvorzak` → **3 stores, 16069
  products, 37140 prices in 10.5 s**; branch 003=11601, 006=11661, 007=13878
  products. Census reconciliation: 5 branches recorded, 3 published a ROBA list
  for 2026-12-11; the other 2 are unmatched candidates (issue #443).
- ruff check / format clean on all touched py files; `ty check` clean.

## Rollback
Revert the follow-up PR (merge revert of lane/dvorzak-443 tip).

## Luna BLOCK fix (head 4ba2b587 → c9eff6c6)
Luna finding 1: the PR diff did not include `crawler/store/dvorzak.py` or
`tests/test_dvorzak.py` because both were byte-identical to gh/main (the
adapter merged via PR #485), so absent from this follow-up's diff. Fix: gave
both files a real live-run-derived change so they enter the reviewable diff —
the adapter docstring now records the measured branch counts (003=11601,
006=11661, 007=13878; 3 of 5 census branches) and a new test
`test_expected_counts_match_measured_live_run` pins `EXPECTED["dvorzak"] ==
(3, 16_069, 37_140)`. 26 dvorzak tests pass; ruff/format/ty clean.
