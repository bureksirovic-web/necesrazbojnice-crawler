# Lane report — basket-r3-595 (crawler#595, GROCERY R3·A)

Branch `lane/basket-r3-595`, worktree `/home/tomi/worktrees/necesrazbojnice-crawler/basket-r3-595`.

## What was wrong

`service/basket_lines.py::_query_line_candidates()` built the winner `rank`
tuple once per quote group, outside the occurrence loop, reading `store_id`
still bound to the last row of the price-row grouping loop (stale). For
brand-only lines (#1689 rule 5, modal pack size preference) every store's
winner was therefore evaluated against whichever store owned the last price
row — winners depended on quote order.

## Fix

Moved the rank construction inside `for ordinal, store_id in occurrences:` so
each occurrence is ranked with its OWN store's `modal_sizes`. Rank precedence
(`modal flag, head_ranks, count * eff_price, unit_price, cp_id`) and the
`(rank, ordinal)` stable tie-break are unchanged (IMPLEMENTATION decision per
guide). Untouched: quote grouping/candidate eval (814–845), brand-only
eligibility + modal-size computation (891–912), winning-row metadata /
suggestions (933–973).

## Tests (tests-first)

New `tests/test_basket_order.py::test_brand_only_modal_winner_independent_of_quote_order`
per the guide fixture: `QueryLine(0, "nutella", Decimal(1), None, None)`,
chains `{1: "lidl", 2: "lidl"}`, listings 1–4 (200 g ×2, 400 g ×2), quotes
`(1,1,2.49) (1,2,2.49) (2,1,2.99) (3,1,1.99) (3,2,1.99) (4,2,2.89)`.
Original, reversed and seeded-shuffled (`random.Random(595).sample`) orders
all assert `{1: (1, 249), 2: (3, 199)}`.

- RED (pre-fix): `evidence/basket-r3-595/red.log` —
  `AssertionError: order=original: {2: (4, 289), 1: (3, 199)}` — matches the
  guide's verified failure exactly.
- GREEN: `evidence/basket-r3-595/green.log` — target test 1 passed; full
  suite `uv run pytest -q -o addopts=` → **4345 passed, 474 skipped**;
  `uv run ruff check` → All checks passed.

Edge cases from the guide: shared quote across stores with different modal
sizes (the fixture's cp1 quote spans stores 1/2 while modal sizes differ per
store); duplicate listings counted as distinct cp_ids in `per_store` sets so
they cannot inflate counts (unchanged code); equal modal frequencies fall
through to the unchanged rank precedence; explicit quantities keep existing
semantics (brand_only false → modal flag constant 0); winning metadata still
read from the winning row's ordinal (unchanged 933–973 block).

## Files (lane-owners globs)

- `service/basket_lines.py` (winners loop only)
- `tests/test_basket_order.py` (new)
- `CHANGELOG.md` (Unreleased entry)
- `evidence/basket-r3-595/{red,green}.log`

Rollback: `git revert` of the lane commit.