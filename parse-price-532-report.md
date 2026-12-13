# parse-price-532 report (cr#532)

## What
`BaseCrawler.parse_price` admitted non-finite payloads like `nan5`: the digit guard at the top passes (`nan5` contains digits), `Decimal("nan5").quantize(...)` succeeds and returns a quiet NaN. Later, `keep_row`'s `price <= 0` comparison raises `decimal.InvalidOperation`, which propagates out of `parse_price_list` and drops the WHOLE price file instead of only the bad row.

## Fix (one place, shared)
`crawler/store/base.py` `parse_price`: after quantize, check `parsed.is_finite()`; a non-finite result raises `InvalidOperation` inside the existing try block and is routed through the existing invalid-format handling (warning log; `required=False` → None; required → `ValueError("Invalid price format: ...")`). No adapter code changed; currency normalization, separators, rounding and positivity policy untouched.

## RED-first evidence
- Tests committed alone at `5307476b` (pre-fix head): proving command `tests/test_kremic.py tests/crawler/store/test_{hgspot,ekupi}.py -k price` → **4 failed, 21 passed** (nan5/NaN123 end-to-end + parser contract; inf5/-inf5 already invalid-path, as the guide predicted).
- Fix committed alone at `29c6eb6d`, rebased onto main `19da11c5`: same command → **25 passed, 56 deselected**.
- Full suite on the fix head (pre-rebase): **4153 passed, 473 skipped** (the earlier 96 "failures" were an artifact of `--basetemp` inside the repo, which the #388 photo-root guard rejects; default tmp is green on main too).
- `ruff check` and `ruff format --check` clean on both touched files.

## Tests added
- `test_nonfinite_retail_price_skips_only_bad_row[nan5|inf5|-inf5|NaN123]` — bad retail row skipped, good row kept with price 4.50 and unit 9.00.
- `test_parse_price_rejects_nonfinite_payload[nan5|inf5|-inf5|NaN123]` — `required=False` → None; default raises `ValueError` with the standard message.

## Guide compliance
Followed the ENRICHED guide (files, test names, fixtures, proving command, decisions). IMPLEMENTATION decision (centralize in base.py, no adapter changes) honored. CHANGELOG entry added under Unreleased.

## Merge state
Lane based/rebased on gh/main `19da11c5`; no conflicts with other lanes' files (CHANGELOG resolved keeping both sides). Needs: CI green, separate-lane review, Codex automatic review read.