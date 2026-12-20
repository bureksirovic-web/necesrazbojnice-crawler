# #510 (diabpharm robots dedup, guide fixture extension): lane report

Guide: ENRICHED (codex gpt-6.2-sol). The dedup FIX itself already landed via
PR #540 (c7ea4a77, merged); this lane adds the guide's mixed
Allow/Disallow-duplicate fixture to `test_robots_duplicate_rules_are_deduplicated`
and proves it red on the fix's parent 69978feb. Files: tests/test_diabpharm.py
only. crawler/store/diabpharm.py unchanged (the fix is on main); CHANGELOG.md
unchanged (the #510 entry under [Unreleased] already exists and is reused per
the guide).

## The extension
Fixture per the guide:
```
User-agent: CJENA-HR-CRAWLER
Disallow: /nonexistent
Disallow: /wp-admin/
Disallow: /nonexistent
Allow: /nonexistent
Allow: /nonexistent
```
`crawler2._ensure_robots()` then assert:
- `_raw_disallows == ["/nonexistent", "/wp-admin/"]` (shared pattern once,
  first-seen order kept),
- `_raw_allows == ["/nonexistent"]` (two copies collapse to one),
- `_robots_allow(crawler2.CSV_URL) is True` (no rule matches the CSV path).
Direction and tie tests retained unchanged.

## Proofs
- Red on parent 69978feb (isolated run, exact guide prediction):
  `_raw_disallows == ['/nonexistent', '/wp-admin/', '/nonexistent']` (extra
  trailing copy) and `_raw_allows == ['/nonexistent', '/nonexistent']` (two
  copies) — both assertions fail on the parent.
- Green on head (d359e466 + this lane): `uv run pytest
  tests/test_diabpharm.py` → 33 passed.
- `ruff check`, `ruff format --check` on the touched files clean; `ty check`
  clean.

## Rollback
Revert the scoped PR (lane/diabpharm-dedup-510) — one test extension.
