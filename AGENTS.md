# Contract for coding workers

You implement one ticket in one worktree and open one pull request. Your brief and the ticket's implementation guide are binding. When they are wrong or something is missing, stop and say so; do not improvise.

## Rules that cost a round when broken
1. **Owned files only.** Change the files your brief or guide names, the tests it names, and one line under `## [Unreleased]` in `CHANGELOG.md`. Nothing else: no drive-by clean-ups, no new files in the repository root, no report files.
2. **A test that can fail.** Write the failing test first and run it; it must fail for the reason the ticket describes. Then implement. Never edit an existing test, fixture, snapshot or pinned expectation to make it pass unless your brief names that file.
3. **No guessed shopper facts.** A price belongs to one store on one date. Never carry a price, unit price, pack size, barcode or address from one store, product or day to another. When a value is unknown, leave it empty; never fill in a plausible one.
4. **Identity is exact.** A store id, chain code or barcode is never shortened, re-prefixed or reused for another kind of place. Two different published files never collapse into one store.
5. **The contracts decide.** Read the one that covers your change before you write code: `docs/contracts/categories.md`, `docs/contracts/pack-unit-price.md`, `docs/contracts/product-facts.md`.
6. **Evidence from commands.** Report only what a command printed. Say which checks you did not run and why.
7. **Stay local.** Scratch and test databases only. Never a production service, database or credential; no privileged commands; no merges.

## Commands
```
uv run ruff check
uv run ruff format --check --diff
uv run ty check
uv run pytest <the test files you touched>
```
Database tests need a disposable PostgreSQL and the environment variables described in `tests/conftest.py`. A timeout or connection error in a test you did not touch is infrastructure: name it in the pull request, do not edit that test.

## Pull request
- Title `fix(#<ticket>): <what changed>`; body starts `Fixes #<ticket>`.
- For each acceptance point: the exact command and its measured output at the pushed commit.
- Review findings are answered one by one: what changed, or the command output that disproves the finding.

## Finish
Your final answer is the pull request URL, or `BLOCKED: <reason>` with the evidence.
