# AI0-ENRICH#8 — additive migration for reviewed enrichment tables + cjena_enrich role

Ticket: bureksirovic-web/necesrazbojnice-crawler#336 (epic #305, display-names track).
Lane: impl-ai0-migration-336, branch lane/ai0-migration-336, base c88ca362.
Date: 2026-12-12.

## What shipped

- `service/db/migrations/2026-12-11_ai_enrichment.sql` — transactional,
  idempotent (`CREATE SCHEMA/TABLE/INDEX IF NOT EXISTS`), ADDITIVE ONLY.
  Creates three new tables in schema `cjena`:
  - `ai_product_enrichment`: batch_id, ean, display_name, brand, category,
    pack, bucket_tag, confidence, `product_kind_class` (closed CHECK:
    fresh_fruit|juice|flavoured|scented|other — staple word maps to default
    sense, e.g. "naranča" = fresh fruit, distinct from juice/flavoured/
    scented; ambiguity goes to review_status='quarantined', not a guess),
    `search_exclusions` jsonb (data only; live search stays pure DB),
    plus full provenance: source (CHECK retailer_raw|rule|ai_proposal|human),
    model_id, prompt_version, validator_version, review_status (CHECK
    proposed|auto_validated|reviewed|quarantined|rejected|rolled_back),
    reviewed_by, reviewed_at. Indexes on ean and (batch_id, review_status)
    for rollback-by-batch_id.
  - `ai_synonyms`: term, kind, target + same provenance columns/constraints.
  - `ai_store_names`: store_key, clean_name + same provenance columns/constraints.
  No ALTER of any existing table; nothing reads these until RC7/RC2 loaders opt in.
- `ops/provision-enrich-role.sql` — idempotent `CREATE ROLE cjena_enrich
  NOLOGIN` (guarded by pg_roles check) + GRANT INSERT, UPDATE, DELETE on
  exactly the three tables. Rollback documented in-file (REVOKE + DROP ROLE).
- `tests/ai0/test_migration_336.py` — 8 tests, red-first proven.

## Test harness decision

The ENRICHED guide used `pg_virtualenv` (not installed here). Host postgres
is live but role `tomi` lacks CREATEROLE (member of nothing with it;
`CREATE ROLE` → "permission denied to create role"), and rig-admin denies
agent ancestry, so role creation cannot run on the host server. The pytest
fixture therefore mirrors pg_virtualenv with a throwaway `postgres:16-alpine`
docker container (image already local on this rig), postgres superuser inside,
`--rm`, stopped after the module. Host DBs untouched.

## Evidence

Red first (no SQL files): `1 failed, 7 errors` — missing
`service/db/migrations/2026-12-11_ai_enrichment.sql`.

Green: `uv run pytest -q tests/ai0/test_migration_336.py` → `8 passed`.
Full suite: `uv run pytest -q` → `246 passed`.
`uv run ruff check .` → All checks passed; `ruff format` applied to the test.

Tests prove: schema cjena + sentinel created; migration + role SQL applied
TWICE (idempotent); three tables exist; sentinel column count and data
unchanged (no ALTER); cjena_enrich exists with INSERT/UPDATE/DELETE on
exactly the three tables and NOT on sentinel; all ten provenance/review
columns on ai_product_enrichment; CHECK constraints carry the full closed
vocabularies; Croatian diacritics (ćevapi, Črnomerec) round-trip byte-exact;
rollback `DROP TABLE` removes exactly the three new tables, sentinel survives.

Host prove command (ticket): `psql scratch -f service/db/migrations/2026-12-11_ai_enrichment.sql`
run twice on scratch DB `cjena_scratch_336_prove` — both applies OK (IF NOT
EXISTS notices), three tables listed, DROP TABLE rollback OK. The role half
of the prove command needs CREATEROLE; on this rig that is superuser-only
(rig-admin, agent ancestry denied) — operator runs it as postgres, or the
docker-container proof above stands in until then.

## Rollback

`DROP TABLE cjena.ai_product_enrichment, cjena.ai_synonyms, cjena.ai_store_names;`
(+ `DROP ROLE cjena_enrich;` if provisioned). Nothing reads the tables until
RC7/RC2 loaders opt in, so drop is safe.

## Owned files touched

service/db/migrations/2026-12-11_ai_enrichment.sql, ops/provision-enrich-role.sql,
tests/ai0/test_migration_336.py, CHANGELOG.md (created; repo had none),
ai0-migration-336-report.md, evidence/ai0-migration-336/.