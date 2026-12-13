# ai0-readers-mainfix — scratch-pg readiness poll + fresh-container retry (main CI green at e3602f35)

Branch: `lane/ai0-readers-mainfix`, reset to `gh/main` e3602f35 (#538 squash).

## Problem

Main CI is RED at e3602f35: `tests/test_ai_enrichment.py::test_db_precedence_and_visibility`
(and the sibling docker DB tests) fail at SETUP with a scratch-postgres readiness race —
the `_ScratchPg` readiness loop ran `docker exec ... psql` before the container's postgres
unix socket was bound:

```
psql: error: connection to server on socket "/run/postgresql/.s.PGSQL.5432" failed: No such file or directory
FATAL: the database system is shutting down
```

This blocks the whole merge loop.

## Fix (fixture-only; ports the proven PR #558 / #336 pattern)

Source of the pattern: `git show gh/lane/ai0-publish-333:tests/ai0/test_publish.py`
(PR #558, itself mirroring `tests/ai0/test_migration_336.py`'s #336 no-leak contract) and
the readers' own retry at `git show 92294a2d:tests/test_ai_enrichment.py` (byte-identical
to the file on this branch before the fix — the retry and leak-safe cleanup were already
present; the missing piece was the socket poll).

Changes to `tests/test_ai_enrichment.py` (fixture only — no test logic/assertion touched):

1. **Readiness socket poll**: `_ScratchPg._wait_socket()` runs
   `docker exec <name> test -S /run/postgresql/.s.PGSQL.5432` inside the readiness loop
   (180 × 0.5 s = 90 s window) BEFORE every `psql` call; a missing socket raises
   `CalledProcessError`, which the existing loop retries.
2. **Fresh-container retry** kept unchanged: `_start_pg(..., attempts=3)` retries with a
   FRESH container on any startup/seed failure and re-raises the last failure directly.
3. **No-leak cleanup** kept unchanged: `__init__` wraps startup in `except BaseException`
   and `docker rm -f`s the container before re-raising (the #336 contract — a failed
   startup never leaks a running `--rm` container).
4. `_docker_available()` ported from #558: `shutil.which("docker")` guard + 30 s timeout +
   returncode check (instead of `check=True`).
5. **Readiness-loop proof** (red-first substitute — the race is hard to reproduce locally):
   new pure-python test `test_scratch_pg_readiness_loop_polls_socket_before_psql` with fake
   docker (no container): the FIRST socket probe fails (the CI race window), the loop
   retries, the SECOND probe succeeds, and psql `SELECT 1` runs only after a successful
   probe. It also asserts the probe checks `/run/postgresql/.s.PGSQL.5432`. Runs without
   docker.

## Verification

- `.venv/bin/pytest tests/test_ai_enrichment.py -q` → **19 passed** (18 pre-existing + 1
  new readiness proof; the 5 docker DB tests included), **3 consecutive runs stable**
  (16.15 s / 15.94 s / 15.44 s) — `evidence/ai0-readers-mainfix/gate.log`.
- `ruff check` + `ruff format --check` + `ty check` on the touched file: clean (gate.log).
- CHANGELOG entry under Unreleased.

## PR

https://github.com/bureksirovic-web/necesrazbojnice-crawler/pull/563 — branch
`lane/ai0-readers-mainfix` @ a8d3d25 → main. Checks result appended below after the
single `gh pr checks 563` call (~10 min after open).

## CI result (single `gh pr checks 563` call, ~10 min after open)

All checks **pass**, exit 0:

- `build (3.13, ubuntu-24.04)` — pass, 9m26s
- `gitleaks (secret scan of full git history)` — pass, 11s
- `pip-audit (Python advisories, uv.lock)` — pass, 49s

The CI-green build on the PR head (which includes the e3602f35 main state) proves the
readers DB tests' SETUP race is fixed: the full CI suite, including
`test_db_precedence_and_visibility`, ran green.

## Verdict

GREEN. Fixture-only fix on lane/ai0-readers-mainfix (a8d3d25), PR #563 open to main,
CI green. Blockers: none.