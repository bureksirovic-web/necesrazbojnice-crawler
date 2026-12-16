# enrich-nightly-636 report (cr#636, ENRICH-WEB 7)

## What shipped
- `scripts/enrich/nightly.py` — nightly run: catalogue (grocery scope, 7-day window, per-chain grouping) → arrivals (EANs without an `enrich_outcome` row) → terminal outcome `matched_off`/`no_source` under the #632 freshness quarantine; `audit/enrich-coverage.md` + `.json` per field and per chain, count + listing-weighted, vs the 10,000/20,900 targets. INSERT ON CONFLICT DO NOTHING: idempotent, never overwrites.
- `scripts/enrich/cli.py` — `nightly` subcommand (REMAINDER passthrough).
- `ops/systemd/cjena-enrich-nightly.{service,timer}` (01:30 Zagreb persistent, after crawl) + `cjena-enrich-refresh.{service,timer}` (weekly Mon 02:30, re-runs the #632 importer). Operator installs.
- `tests/test_enrich_nightly_636.py` — 5 tests: arrival outcomes within 24 h + idempotency + no-overwrite (disposable DB); per-chain catalogue SQL against a minimal real schema; OFF quarantine + field classification; classify-arrivals-only-new; scoreboard md/json content.
- CHANGELOG Unreleased entry.

## Verification
- `.venv/bin/python -B -m pytest -s -p no:cacheprovider --basetemp=.pytest-636 -q tests/test_enrich_nightly_636.py` → 5 passed.
- ruff check + format, ty check clean.
- End-to-end `main()` over a disposable DB: 2 outcomes written (matched_off/no_source), scoreboard md+json written, rc 0.

## Notes
- AC12 (3 consecutive staging nights + committed scoreboard diff) is the post-merge operator run; the units ship here, the operator installs them.
- Photo target stays "pending decode count" in the scoreboard (cr#632 Luna r3 rule: the target counts DECODABLE photos verified at fetch time).
