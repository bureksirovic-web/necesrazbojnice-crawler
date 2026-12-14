# prod-facts-590 lane report — [GROCERY F6·D] Prod facts tables (needs-admin)

**Lane:** prod-facts-590 · **Worktree:** /home/tomi/worktrees/necesrazbojnice-crawler/prod-facts-590 (branch lane/prod-facts-590, rebased onto gh/main 9063c5ba) · **Issue:** bureksirovic-web/necesrazbojnice-crawler#590 · **needs-admin issue:** https://github.com/bureksirovic-web/necesrazbojnice-crawler/issues/622 · **Delivery:** issue-only (binding IMPLEMENTATION decision)

## What was done

1. **One `needs-admin` issue (#622, labels needs-admin + ops)** referencing #590, #577, #580, #589, with exact operator commands via `rig-admin`, execution order, verification and rollback:
   - Window checks: refuse during active `cjena-crawl.service` and across 08:20/10:30/13:00/19:00 Europe/Zagreb (timer `RandomizedDelaySec=300`, `TimeoutStartSec=4h` → safe windows 14:00–18:25 after the 13:00 run finished, or after 19:35).
   - Prerequisite: #589 evidence ≥95% per four-axis stratum (`scripts/ai0/sample_review.py` `gate()`, `FOUR_AXIS_GATE_THRESHOLD`); refuse otherwise.
   - Capture previous head INCLUDING NULL → `/var/backups/cjena-facts-head-pre-590.txt` for rollback.
   - Migration `service/db/migrations/2026-12-13_product_facts.sql` (lines 45–106: batch tables, singleton head, active views), additive + idempotent.
   - `GRANT USAGE ON SCHEMA cjena` + `GRANT SELECT` on BOTH active views to `cjena_ro` (the reader `service/product_facts.py` facts_for/pack_for uses); no write grant.
   - Batch load outside crawl slots via `scripts/facts/merge.py --dsn postgresql:///cjena?host=/run/postgresql`: rules+OFF only, BOTH Qwen overlays excluded (empty TSVs), grocery scope incl. Boso + NTL, #588 overrides.
   - Verification: `\d cjena.product_facts`, active count, `{"status":"healthy"}` (service/main.py:438-439), uptime-probe continuity (:8123/health), next scheduled crawl exit status. Rollback: one `UPDATE cjena.facts_head` to captured value/NULL + additive DROP block.
   - Note in issue: `pipeline-current` (v0.1.8) predates the facts code; operator clones fresh main to `pipeline-facts` and runs from there.

2. **Repo test (RED→GREEN):** `tests/test_product_facts.py::TestProductFactsScratchDB::test_prod_facts_admin_rollout`, reusing the `test_migration_twice_and_key_constraints` scratch-DB pattern. On the isolated scratch DB: superuser applies migration; the API role (provision role, cjena_ro analogue) is DENIED on both new views pre-grant (InsufficientPrivilegeError); after migration + SELECT grants exactly one active row `leaf_id='voce.banane'` — asserted both directly and through the real `facts_for` reader; no API write permission (insert rejected); resetting head to NULL returns zero active rows and `facts_for([101]) == [None]`.

## Prove

- RED: `evidence/prod-facts-590/red.log` — AttributeError, method absent.
- `.venv/bin/python -B -m unittest tests.test_product_facts.TestProductFacts` (CJENA_CI_DSN=…:55432) → **6 passed** (`evidence/prod-facts-590/green-prove.log`); full module → **8 passed** (`green-module.log`).
- ruff check + format --check + ty check on the touched test: clean.
- Full suite: `uv run pytest -q -o addopts=` → **4783 passed, 8 failed, 27 errors** (`evidence/prod-facts-590/full-suite.log`). The 8 failed + 27 errors reproduce IDENTICALLY on clean baseline 9063c5ba with the same venv/DSN (same test set; `evidence/prod-facts-590/full-suite-baseline-note.txt`): every one is environmental — direct `sudo -n -u postgres psql` paths die with `sudo: a password is required` (passwordless sudo removed, incident hr#1528). No lane-attributable failure; `tests.test_product_facts` 8/8 green on the CI DSN.

## Do-not-touch compliance

Production DB, credentials, migration contents, importer, process_products, crawler timers, API code, refresh units (#591): untouched. Prod snapshot never cloned. Only the repo test + CHANGELOG + evidence changed in the worktree.

## Blockers

None for the lane. Operator execution of #622 remains (privileged, rig-admin only).