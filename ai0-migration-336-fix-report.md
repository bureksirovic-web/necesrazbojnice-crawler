# AI0-ENRICH#8 migration fix — Luna FIX round 1 (PR #551, issue #336)

Branch: `lane/ai0-migration-336-fix` at base 936395b5 (PR head), pushed to
`lane/ai0-migration-336` (same PR #551, no new PR).

## Finding 1 — fixture startup failure leaked the --rm container

`tests/ai0/test_migration_336.py:54` (pre-fix): `_ScratchPg.__init__` ran
`docker run -d --rm ...` then polled readiness; on timeout it raised
`RuntimeError` BEFORE the module fixture's `yield`, so pytest never ran the
fixture teardown (`scratch.stop()`) and the container stayed up.

Fix: the whole startup (docker run + readiness loop) is wrapped in
`try/except BaseException:` which calls `docker rm -f <name>` (best-effort,
stdout/stderr devnull) and re-raises. Cleanup happens inside the constructor,
where it is guaranteed to run regardless of fixture lifecycle. Readiness
window widened from 60×0.5 s (30 s) to 180×0.5 s (90 s): measured on this
host (load avg ~40 during the fix run) postgres:16-alpine needs ~40 s to
accept connections, so the old 30 s window was an environmental flake —
the pre-fix code failed the same way at 936395b5 on a re-run.

Isolated test `test_scratch_startup_failure_leaves_no_container`:
- bad image (`postgres:336-tag-does-not-exist`) → `CalledProcessError`,
  `docker ps -aq --filter name=<name>` empty;
- never-ready container (`alpine:latest`, no psql, attempts=2) →
  `RuntimeError`, no leaked container (checked with `-a`, so stopped
  containers count too).

## Finding 2 — CREATE TABLE IF NOT EXISTS accepted wrong-shaped tables

`service/db/migrations/2026-12-11_ai_enrichment.sql:14` (pre-fix): bare
`CREATE TABLE IF NOT EXISTS` silently accepted any pre-existing table with
the same name, then `CREATE INDEX` ran against assumed columns — a
wrong-shaped pre-existing table produced a half-applied migration reported
as success.

Fix: after each of the three `CREATE TABLE IF NOT EXISTS` statements, a
`DO $$` block queries `information_schema.columns` for the full required
column set of that table (the exact columns the migration itself defines,
including the ones the indexes reference) and `RAISE EXCEPTION` naming the
missing columns when any is absent. The guard sits inside the migration's
`BEGIN; ... COMMIT;`, so the exception aborts the whole transaction: no
partial state survives. Idempotent re-apply on a correct table is
unchanged (all required columns present → guard passes).

Isolated test `test_wrong_shaped_table_fails_loudly`:
- pre-create `cjena.ai_synonyms (id integer, junk text)`;
- applying the migration raises (`CalledProcessError`, ON_ERROR_STOP);
- transaction aborted: `cjena.ai_product_enrichment` and
  `cjena.ai_store_names` do NOT exist (no half-apply), the wrong-shaped
  table keeps exactly its 2 columns;
- drop it, apply twice on the correct shape → success (idempotent).

## Proof

- `.venv/bin/pytest tests/ai0/test_migration_336.py -q` → **10 passed**
  (8 pre-existing + 2 new), evidence
  `evidence/ai0-migration-336-fix/pytest-green.txt`. Docker WAS available;
  no skips.
- `ruff check` + `ruff format --check` on the touched test file: clean
  (`evidence/ai0-migration-336-fix/ruff.txt`).
- No prod DB touched; all DDL ran in throwaway `--rm` containers.
- Croatian diacritics preserved (ćevapi/Konzum Črnomerec pins unchanged and
  green).