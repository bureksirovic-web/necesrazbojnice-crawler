# AI0-ENRICH#5 — publish the reviewed AI-0 batch (transactional upsert + #296 fallback)

Ticket: bureksirovic-web/necesrazbojnice-crawler#333 (epic #305, display-names track).
Lane: impl-ai0-publish-333, branch lane/ai0-publish-333, base a5960377.
Date: 2026-12-12.

## What shipped

- `scripts/ai0/publish.py` — `publish(validated, decisions, out_dir, *, dsn=None, conn=None)`.
  - **Batch approval verified before any write.** The one batch-evidence
    record (a `decisions` entry carrying `batch_evidence`) must supply the
    trusted review artifact (`packet_jsonl` + its `packet_sha256`), BOTH
    evaluation sets (`reference` + `holdout`, distinct digests, positive n),
    the RC1/RC2/RC3/RC7 scoreboard (each `after >= before`), protected-field
    equality (`protected_equal`) and the #338 rollback proof
    (`rollback_proven`). The artifact digest is recomputed with
    `validate.batch_sha256`; a changed byte (one appended newline) or any
    missing set voids the batch → zero writes, reasons recorded.
  - **The actual #332 gate runs** (`sample_review.gate`, bound to the trusted
    digest, exact artifact→map binding) and only the INTERSECTION of
    explicitly approved, gate-passed identities and the closed [B25]
    allowlist is published. `quarantined` writes nothing; `rc3_report`
    writes ONLY `pack_conflicts.csv`.
  - **Transactional upsert** into the #551 tables
    (`cjena.ai_product_enrichment`, `cjena.ai_synonyms`,
    `cjena.ai_store_names`) with full #8 provenance (`batch_id`,
    `source='ai_proposal'`, `model_id`, `prompt_version`,
    `validator_version`, `review_status='reviewed'`, `reviewed_by`,
    `reviewed_at`, `product_kind_class`, `search_exclusions`). One
    transaction per batch under a per-batch advisory lock
    (`pg_advisory_xact_lock(hashtext(batch_id))`), so the manual/earlier-
    reviewed preservation check and the inserts are serialized — a
    same-batch replay is idempotent (zero duplicates). Manual (`human`) and
    earlier-reviewed rows for the same natural identity (EAN /
    `(term,kind,target)` / `store_key`) win and are skipped.
  - **`products.csv`** — the #296 comma-delimited format
    `barcode,brand,name,unit,quantity` with the RAW name/brand/unit/quantity
    (never the model's generated name/brand/category), EAN bytes preserved,
    Croatian diacritics kept UTF-8. Existing (manual) rows survive the
    atomic replacement; only unseen EANs are appended.
  - **`pack_conflicts.csv`** — `batch_id,work_key,ean,reason` with
    `reason=pack_conflict`, no notes (parent DECISION on #333).
  - Fallback + RC3 files are staged beside their destinations
    (`<name>.tmp-<hex>`) and atomically replaced via `os.replace`; a failed
    replace leaves the destination at its exact prior bytes.
  - `product_kind_class` maps a proposal `product_kind` onto the migration's
    closed 5-value CHECK (`fresh_fruit|juice|flavoured|scented|other`); a
    kind outside that set (e.g. `dairy`) stores as `other`. `ambiguous` never
    publishes. Brand aliases map to brand, synonyms map to EAN; `colloquial`
    is not emitted (only explicit review would set it).
  - DB boundary: `dsn` opens an asyncpg connection; `conn` accepts an
    asyncpg connection or a test fake with `transaction()/fetch()/execute()`.
    With neither, the publish is file-only.
- `tests/ai0/test_publish.py` — 14 tests, red-first proven (proven red as
  `ModuleNotFoundError: scripts.ai0.publish` before the module existed).

## Tests (proving command)

`.venv/bin/pytest tests/ai0/test_publish.py -q` → **14 passed**.

Coverage: loader round-trip (`enrichment_names_table` returns
`{"3850171710119": ("Dalekovo", "MLIJ.TRAJ.2,8% 1L")}`); PostgreSQL manual-row
precedence ("Manual Milk" survives, AI0 row skipped); fresh-EAN upsert with
full provenance + idempotent replay (zero duplicates); second-table failure
rolls the whole transaction back (both the live scratch-pg and a pure-python
fake-conn proof); Cyrillic-`а` branch slug rejected, valid slug lands in
`ai_store_names`; changed-artifact-byte / missing-holdout / scoreboard
regression / protected-inequality / missing-rollback-proof each void the
batch; `quarantined` vs `rc3_report` routing; `ambiguous` never publishes;
Croatian diacritics preserved UTF-8; fallback preserves the existing manual
row; replacement failure preserves prior bytes.

DB tests use a throwaway postgres container (mirrors
`tests/ai0/test_migration_336.py::_ScratchPg`, readiness window 90 s,
exception-safe cleanup) and skip with a reason when docker is unavailable;
the pure-python parts always run.

## Checks

- `ruff check` + `ruff format --check` clean on both files.
- Full `tests/ai0/` suite: 233 passed, 23 skipped (one transient docker-timing
  flake in the pre-existing `test_migration_336::test_scratch_startup_failure_
  leaves_no_container` under container contention; re-runs green, not caused by
  this change).

## Do-not-touch honoured

`service/` untouched (loader imported in the test only); no upstream schema,
migration, live-search, prod DB/config, secrets or `enrichment/products.csv`
changes. Fallback fixtures live only under `tmp_path`.

## Rollback

Drop the batch's rows: `DELETE FROM cjena.ai_product_enrichment WHERE
batch_id = '<id>'` (and the same for `ai_synonyms` / `ai_store_names`); the
#296 fallback is operator-curated and replaced atomically. Nothing reads the
tables until the RC7/RC2 loaders opt in (#338 is the downstream drill).
---

## Luna FIX round — same-batch duplicate EAN (Luna finding, head 802f3de2)

**Finding (binding):** in the `products.csv` writer (`scripts/ai0/publish.py`
`_write_files`), `existing_keys = {row[0] for row in existing}` was built ONCE
from the existing file and never updated as new products were appended. Two
approved entries with the SAME EAN within one batch both passed the
`if product["ean"] in existing_keys: continue` check and both were appended →
duplicate barcode rows in `products.csv`; with a unique-EAN constraint the DB
insert could also fail and roll the whole batch back. The DB path
(`_write_db`) had the same hole: its `skip_ean` set only reflected DB rows,
never same-batch repeats.

**Fix (preserves all #333 decisions — batch approval gate, transactional
upsert, manual > reviewed > raw precedence, atomic file replace):**

1. `publish()` now deduplicates the projected batch BEFORE either boundary
   sees it: products by EAN (first approved occurrence wins), synonyms by
   `(term, kind, target)`, store names by `(store_key, clean_name)`. One
   reviewed row per barcode, always.
2. `_write_files` updates `existing_keys` AS it appends
   (`existing_keys.add(product["ean"])`), so a same-batch dupe that somehow
   reaches the writer is skipped too (belt-and-braces; the existing manual
   row still wins over any batch row).
3. Module docstring documents the collapse contract.

**Red-first proofs (new tests, proven red at 802f3de2 — 3 failed):**

- `test_same_batch_duplicate_ean_single_csv_row` — two approved entries, same
  EAN, one batch: `products.csv` has exactly ONE row for the EAN (the first);
  `published == 1`, `fallback_rows == 1`. Red: 2 rows appended, `published == 2`.
- `test_same_batch_duplicate_ean_db_single_insert` — fake-conn DB boundary
  (no docker): exactly ONE `INSERT INTO cjena.ai_product_enrichment` reaches
  the transaction, so a unique-EAN constraint can never be hit. Red: 2 inserts.
- `test_db_same_batch_duplicate_ean_unique_constraint` — scratch postgres
  (the module's `_ScratchPg`/`applied` fixtures, fixtures only, no live DB,
  no admin) with a `CREATE UNIQUE INDEX ... (ean)` enforced: the same-batch
  duplicate publishes cleanly — transaction commits with ONE enrichment row,
  no duplicate-key failure, and `products.csv` carries one row for the EAN.
  This is the rollback/DB-boundary proof: dedup prevents the batch ever
  reaching the duplicate-key state that would roll it back. Red at 802f3de2:
  duplicate-key violation aborts the transaction.

Evidence: `evidence/ai0-publish-333/red-first.txt` (3 failed at 802f3de2),
`evidence/ai0-publish-333/green.txt` (17 passed after the fix).

**Proving commands:** `.venv/bin/pytest tests/ai0/test_publish.py -q` →
**17 passed** (14 pre-existing + 3 new); full `tests/ai0/` 236 passed,
23 skipped; `ruff check` + `ruff format --check` clean on both files.

---

## CI fix: scratch-pg readiness race (PR #558 CI BUILD FAILED, fixture-only)

CI failed at fixture setup of `test_db_manual_row_precedence` and
`test_db_upsert_provenance_and_idempotent_replay`: the docker postgres
container's socket was not up when `docker exec ... psql ... CREATE SCHEMA
cjena` ran —

```
psql: error: connection to server on socket "/run/postgresql/.s.PGSQL.5432" failed: No such file or directory
```

Fix (fixtures only; `publish.py` logic and all #333 decisions untouched, in
`tests/ai0/test_publish.py`):

1. `_ScratchPg` readiness loop now polls the container's unix socket
   (`docker exec <name> test -S /run/postgresql/.s.PGSQL.5432`) BEFORE every
   `psql` call, inside the existing 90 s window.
2. Ported the retry pattern from `tests/test_ai_enrichment.py` @
   `gh/lane/ai0-readers-337` (92294a2d): `_start_pg(name_prefix, prepare)`
   retries with a FRESH container on any startup/seed failure (the
   `CREATE SCHEMA cjena` + migration seeding now runs inside `prepare`), and
   re-raises the final failure directly.
3. Exception-safe cleanup kept: a failed `_ScratchPg` startup removes the
   container (`docker rm -f`) before re-raising — the #336 no-leak contract.

Proofs: `.venv/bin/pytest tests/ai0/test_publish.py -q` → **17 passed**;
full `tests/ai0/` → 236 passed, 23 skipped; `ruff check`,
`ruff format --check` and `ty check` clean on the test file. Evidence:
`evidence/ai0-publish-333/pytest-publish-readiness-fix.txt`,
`evidence/ai0-publish-333/lint-ty-readiness-fix.txt`.

---

## Luna FIX round 2 — same-EAN duplicate, unapproved FIRST occurrence (finding at head 20275968)

**Finding (binding):** duplicate entries with the SAME EAN used whichever
appeared FIRST in `validated`, even if that entry was not approved; a later
APPROVED entry was then discarded. Mechanism at 20275968: the EAN dedup ran
on the projected `products` list AFTER the gate, but the gate itself counts
the stratum's decisions — with two same-EAN entries and the first one's
decision rejected, the stratum sat at 1/2 = 50 % < 98 %, the whole stratum
failed closed, and the later APPROVED entry never reached `products.csv` or
the DB (red proof: 0 CSV rows, 0 enrichment inserts). With a larger batch
the unapproved first occurrence could also win the barcode slot and publish
the wrong raw name/brand.

**Fix (preserves all #333 decisions):** new `_collapse_same_ean()` runs
between batch-approval verification and the gate:

1. Same-EAN `publish_candidate` entries collapse to ONE reviewed item per
   barcode — the first gate-passed APPROVED occurrence wins (an entry whose
   identity carries an `accepted` decision); if none is approved, the first
   occurrence in validated order stands. `quarantined`/`rc3_report` entries
   and entries without a usable EAN pass through untouched.
2. The kept decisions and the review artifact are REBUILT to match the
   surviving set (the gate requires exact identity coverage and a
   digest-bound artifact): decisions filtered to survivors, `bound_sha256`
   rebound to the rebuilt artifact's `batch_sha256`. The ORIGINAL
   batch-evidence record was already verified by `_verify_evidence` (digest,
   both evaluation sets, scoreboard, protected equality, rollback proof)
   before the collapse; the gate re-verifies the rebuilt binding.
3. The post-gate EAN/synonym/store dedup (round 1) remains as a safety net
   (e.g. cross-stratum same-EAN).

All #333 decisions intact: batch-approval verification (original artifact),
transactional upsert under the advisory lock, manual > reviewed > raw
precedence, atomic file replace.

**Red-first proofs (proven red at 20275968 — 2 failed):**

- `test_same_ean_first_unapproved_later_approved_publishes` — two validated
  entries, SAME EAN, FIRST rejected decision, LATER approved: red at
  20275968 → `products.csv` had NO row for the EAN (`ean_rows == []`,
  `published == 0`); green after → the approved occurrence's raw
  name/brand publish (`[EAN, "DrugaMarka", "DRUGI ODOBREN Naziv", "l", "1"]`).
- `test_same_ean_first_unapproved_later_approved_db_insert` — fake-conn DB
  boundary (no docker): red at 20275968 → 0 enrichment inserts; green after
  → exactly ONE insert carrying the approved entry.

Evidence: `evidence/ai0-publish-333/red-first-round2.txt` (2 failed at
20275968), `evidence/ai0-publish-333/green-round2.txt` (19 passed after).

**Proving commands:** `.venv/bin/pytest tests/ai0/test_publish.py -q` →
**19 passed** (17 pre-existing + 2 new); full `tests/ai0/` → 238 passed,
23 skipped; `ruff check`, `ruff format --check` and `ty check` clean on
both touched files.

## Luna FIX round 2 close-out (parent directive, head ff495c0a → merge of gh/main 72e06a84)

- Reversed-order coverage added (parent directive): `test_same_ean_approved_first_unapproved_later_approved_wins` — APPROVED entry first, UNAPPROVED duplicate later: the approved name wins (`[EAN, "PrviMarka", "PRVI ODOBREN Naziv", "l", "1"]`), the unapproved row never preempts it. Both orderings now pinned.
- Merged `gh/main` (72e06a84, #559 readers) into `lane/ai0-publish-333`; the only conflict was `CHANGELOG.md` — resolved keep-both (all #558 entries above the #337 readers entry). `publish.py` logic and all approved-wins tests intact.
- Post-merge proofs: `.venv/bin/pytest tests/ai0/test_publish.py -q` → **20 passed** (18 + 2 round-2 + 1 reversed-order); `ruff check` + `ty check` clean on both touched files. Evidence `evidence/ai0-publish-333/green-round2.txt` (19, pre-merge), this merge's push re-triggers Luna review per her BLOCK note (CI-status-only blocker on ff495c0a).

## Luna FIX round 3 (PR #558, BLOCK finding at head bacccb8d)

**Finding (binding, Luna overnight review):** `scripts/ai0/publish.py:357` —
`_collapse_same_ean()` rebuilt the reviewed artifact, then rebinds accepted
decisions to its NEW digest. The publisher could change the identity set
AFTER approval and pass the gate without proof the revised batch was
reviewed.

**Fix (parent directive, round 3):** preserve the original artifact and
digest through the approval gate; collapse happens DOWNSTREAM of the gate
on the publish rows only (DB projection + CSV), never mutating the reviewed
artifact/decisions.

- New `_verify_decision_binding()` (publish.py): every decision must be
  bound to the APPROVED artifact digest, and the decisions must cover the
  approved artifact's identities EXACTLY per stratum (no post-approval
  shrink/swap/extension). Any mismatch voids the batch — zero writes.
- `publish()` order is now: `_verify_evidence` (batch evidence) →
  `_verify_decision_binding` (original digest + exact coverage) → #332
  `gate` on the ORIGINAL untouched artifact/digest/decisions →
  `_collapse_same_ean` (publish projection only) → projection gate on the
  rebuilt collapsed artifact. The original artifact, its digest and the
  approved decisions are never mutated.
- Parent directive addition — NEGATIVE duplicate: a same-identity
  (same work_key/EAN) duplicate with CONFLICTING item data (different
  raw name/brand) is handled deterministically: the first APPROVED
  occurrence wins the barcode row and the loser is RECORDED as a
  `same_ean_conflict` row in `pack_conflicts.csv`
  (`batch_id,work_key,ean,reason`) — never silently dropped. Identical-
  data duplicates still collapse silently.

**Red-first at bacccb8d** (evidence `evidence/ai0-publish-333/red-first-round3.txt`):
- `test_post_approval_rebind_voided_by_original_digest_gate` — two
  same-EAN approved entries whose decisions are bound ONLY to the
  collapsed batch's digest D' (≠ approved D): at bacccb8d the rebind
  laundered D' and published (`wrote=True`); after the fix the
  original-digest binding check voids the batch (zero writes).
- `test_same_identity_conflicting_data_records_conflict` — same
  work_key, different stratum, conflicting raw name/brand: at bacccb8d
  the conflict was silently dropped (0 conflict rows); after the fix the
  winner's row publishes and the loser lands in `pack_conflicts.csv`.
- `test_collapse_downstream_of_gate_carries_approved_name` — green both
  before and after (pins the downstream-collapse contract: the collapsed
  CSV carries the first APPROVED occurrence's raw name/brand).

**Green (evidence `evidence/ai0-publish-333/green-round3.txt`):**
`.venv/bin/pytest tests/ai0/test_publish.py -q` → **23 passed** (20
existing + 3 new; both previous-round EAN orders stay green); full
`tests/ai0/` → 244 passed, 23 skipped; `ruff check` + `ruff format
--check` + `ty check` clean on both touched files.

**Luna findings checked once** (gh api issues/558/comments before the
single push): the round-3 BLOCK matches this fix; SOL diagnosis and
proof-ai0-f3 verification (7/7) noted, no additional binding findings
beyond the FIX directive already implemented.

## Luna FIX round 4 (PR #558, BLOCK findings at head 05043d40)

Two binding findings, both fixed in `scripts/ai0/publish.py`:

**Finding 1 — second gate rebinds after the original approval gate
(`publish.py:665`).** The round-3 design ran a SECOND gate over the
COLLAPSED artifact with the kept decisions REBOUND to the rebuilt
digest. An approved batch could therefore publish a modified identity
set: a stratum failing the original ≥98 % review (1/2 = 50 %) passed
the second gate at 100 % on the publisher's own rebinding — no proof
the collapsed batch was reviewed. Fix: the ORIGINAL accepted identities
are the SOLE publication authority. ONE gate over the original artifact
and the original decisions; `_collapse_same_ean()` (artifact rebuild +
digest rebinding) deleted entirely. The same-EAN dedup now operates
solely on the gate's approved write rows: the first approved occurrence
wins the barcode slot, a losing occurrence with different publish data
is recorded as a `same_ean_conflict` row in `pack_conflicts.csv`
(round-3 contract preserved), identical-data duplicates collapse
silently. No digest rebinding anywhere after the original gate.

**Finding 2 — batch_id derived from `products` only (`publish.py:717`).**
`batch_id = sorted({p["batch_id"] for p in products})[0] or ""`: a valid
batch of ONLY reviewed store names or ONLY synonyms (e.g. a human row
owns every EAN, so no enrichment rows survive) derived `""` — the rows
landed under the empty batch_id (or, for entries with empty row
provenance, the projection dropped them entirely: `batch_id is None →
continue`), breaking provenance and batch-based rollback. Fix:
`batch_id` derives from the verified batch evidence
(`batch_evidence.batch_id`, authoritative when present) cross-checked
against every write row's provenance batch_id, validated BEFORE any
write: a non-string/blank evidence batch_id, row provenance
inconsistent with the evidence, or ≥2 disagreeing non-empty row ids
without evidence all reject the batch with zero writes. Store-only and
synonym-only batches now write their rows under the verified batch_id;
rollback by `DELETE ... WHERE batch_id = $1` removes them (pinned on
scratch postgres in both new tests).

**Red-first at 05043d40** (evidence
`evidence/ai0-publish-333/red-05043d40-final.txt`):

- `test_second_gate_rebind_publishes_stratum_that_failed_original_gate`
  — stratum 1/2 accepted (50 % < 98 %): at 05043d40 the rebound second
  gate published the failed stratum (`published=1`, one CSV row for the
  approved identity); after the fix the original gate voids it (zero
  rows).
- `test_store_only_batch_writes_rows_under_verified_batch_id` — store
  row landed under `''` instead of the evidence batch_id `storeonly-1`;
  after the fix it carries `storeonly-1` and `DELETE ... WHERE
  batch_id='storeonly-1'` removes it (rollback-by-batch_id proof).
- `test_synonym_only_batch_writes_rows_under_verified_batch_id` — with
  a human row owning the EAN, the synonym rows were dropped by the
  `batch_id is None` projection skip (0 synonym rows); after the fix
  they land under `synonly-1` and the batch_id delete removes them.

Fixture updates (synthetic only): `make_evidence()` carries a
synthetic `batch_id`; the three 1-vs-2-entry same-EAN tests
(`test_same_ean_first_unapproved_later_approved_publishes`,
`..._db_insert`, `..._approved_first_unapproved_later_approved_wins`)
now carry 48 approved filler entries so the stratum genuinely passes
the ≥98 % gate (49/50) instead of relying on the rebound second gate
publishing a 1/2 stratum. The synonym test reapplies the #336 migration
(an earlier rollback test drops `ai_synonyms` on the module-scoped
scratch pg) so it is order-independent.

**Green:** `.venv/bin/pytest tests/ai0/test_publish.py -q` → **26
passed** (23 previous + 3 new); `ruff check` + `ruff format --check` +
`ty check` clean on both touched files. No other modules touched; no
DB/admin beyond the scratch postgres containers the suite already uses.

## Luna FIX round 5 (PR #558, parent repro hr#1611 comment 7662433785, head de7ba900)

**Repro (parent, exact):** one entry, packet at rate 1 / seed 7, its
original decisions and evidence kept UNTOUCHED; `raw_name` changed on a
COPY of the validated entry (`TEST-REVISED`), `run_publish` only on the
copy. A regenerated packet would have a different digest, yet actual
output: `published=1`, changed name written. Separate controls with an
unchanged packet ALSO accepted changed barcode and quantity — those
fields were absent from `review_context` entirely.

**Root cause — the binding-scope gap.** The #332 gate and the
publisher's original-digest checks bind decisions to the artifact by
(stratum, identity) and digest only. They never compare the validated
entry's DATA against the approved artifact's record. Source-only fields
(`raw_name`, barcode/`ean`, `quantity`, `brand`) reach `products.csv`
and the DB rows unbound: `review_context` carried `raw_name` only, and
`barcode`/`quantity` were in no binding at all. A revised copy shares
work_key/stratum, so identity coverage, exact-stratum match and digest
bindings all pass — the altered row publishes.

**Fix (2 parts).**

1. **FORMAT CHANGE — exact binding-scope dependency (task item 4):**
   `scripts/ai0/sample_review.py` (NOT in the round's owned-file list —
   scope expanded as the task's format-change clause anticipates):
   `_parse_entry` now extracts `brand`/`ean`/`quantity` alongside
   `raw_name`, and the packet record's `review_context` gained the
   source-only bindings: `{"raw_name", "brand", "ean", "quantity"}`.
   Dependency: every packet consumer sees a changed artifact digest
   (tests recompute digests via `make_packet`, none hardcode bytes;
   `tests/ai0/test_sample_review.py` asserts no `review_context`
   content — verified green). The publisher's binding comparison
   (`publish.py`) is meaningless without these bindings: `barcode` and
   `quantity` exist nowhere else in the approved evidence.
2. **`scripts/ai0/publish.py` — comparison BEFORE deduplication.** New
   `_packet_records()` indexes the approved artifact by
   `(stratum, identity)`. Each approved entry (route
   `publish_candidate` + gate-approved) must satisfy, against its record:
   - every `_SOURCE_ONLY_FIELDS` value (`raw_name`, `brand`, `ean`
     — the barcode —, `quantity`) equals the record's `review_context`
     binding;
   - `_project_publishable(entry["proposal"])` equals the record's
     `publishable` (the reviewed projection);
   - the record and its `review_context` exist at all (fail-closed).
   Any discrepancy returns `PublishResult(reasons=...)` with ZERO writes:
   no DB rows, no `products.csv`, no `pack_conflicts.csv` — the batch is
   void, no post-approval rebinding. The comparison runs after the
   original gate and BEFORE the same-EAN dedup, so a dedup winner cannot
   launder a loser's altered source data either.

**Red-first at de7ba900** (evidence
`evidence/ai0-publish-333/red-first-round5.txt`):

- `test_revised_copy_raw_name_voids_batch` — at de7ba900: `published=1`,
  `TEST-REVISED` written to `products.csv`; after: void, zero writes.
- `test_revised_copy_barcode_voids_batch` — changed `ean` published
  (field absent from `review_context`); after: void.
- `test_revised_copy_quantity_voids_batch` — changed `quantity`
  published; after: void.
- `test_revised_copy_raw_name_and_barcode_together_voids_batch` — the
  gap in one assertion: identity coverage + digest bindings all pass on
  the copy; only the source-field binding catches it.
- Control `test_unchanged_copy_positive_control_publishes_one_row` —
  the honest copy publishes one row (binding check does not reject it).

**Controls kept green:** unchanged positive control
(`test_reviewed_products_round_trip`), rejected-first/approved-later and
approved-first/unapproved-later (both EAN orders), conflicting-strata
same-identity (`same_ean_conflict` recorded), post-approval-rebind void,
original-gate-failed-stratum void.

**Green:** `.venv/bin/pytest tests/ai0/test_publish.py -q` → **31
passed** (26 previous + 5 new); full `tests/ai0/` **252 passed, 23
skipped**; `ruff check` + `ruff format --check` + `ty check` clean on
all three touched files. Evidence
`evidence/ai0-publish-333/green-round5.txt`,
`evidence/ai0-publish-333/lint-ty-round5.txt`.

## Luna FIX round 6 (PR #558, FIX finding at head a29dc6b4 — unit binding)

Luna overnight review (VERDICT: FIX sha=a29dc6b4): `scripts/ai0/publish.py:322`
— `unit` is written to `products.csv` (and the DB pack) but is absent from
`_SOURCE_ONLY_FIELDS`, so a revised entry can change the displayed unit while
passing the review binding.

**RED-first at a29dc6b4** (round-5 pattern ported): approved entry, ONLY the
unit changed on a validated copy (`l` → `kg`), untouched original decisions +
evidence — `test_revised_copy_unit_voids_batch` published=1 with the changed
unit (`evidence/ai0-publish-333/red-first-round6.txt`).

**Fix:**
- `scripts/ai0/sample_review.py` — `_parse_entry` carries `unit`; the packet
  record's `review_context` binds `unit` alongside raw_name/brand/ean/quantity.
- `scripts/ai0/publish.py` — `_SOURCE_ONLY_FIELDS` now includes `unit`; the
  pre-dedup binding check compares it against the approved artifact record, so
  a changed unit voids the batch with zero writes.

**Green:** `.venv/bin/pytest tests/ai0/test_publish.py -q` → **32 passed**
(31 round-5 + 1 new); full `tests/ai0/` **253 passed, 23 skipped**; `ruff
check` + `ruff format --check` + `ty check` clean on all three touched files.
Round-5 controls all green: raw_name/barcode/quantity voids, combined void,
unchanged positive control, both EAN orders, conflicting-strata
`same_ean_conflict`, post-gate rebind void. Evidence
`evidence/ai0-publish-333/green-round6.txt`.

## Luna FIX round 7 (PR #558, FIX finding at head a5e73ff6 — conflict-row batch provenance)

Luna overnight review (VERDICT: FIX sha=a5e73ff6): `scripts/ai0/publish.py:625`
— `rc3_report` conflict rows take `batch_id` from ENTRY PROVENANCE, but the
verified evidence batch ID is used only for projected DB rows. If provenance
is empty or disagrees with evidence, the conflict is written under the wrong
batch and cannot be reliably rolled back.

**RED-first at a5e73ff6** (evidence
`evidence/ai0-publish-333/red-first-round7.txt`):

- `test_conflict_rows_carry_verified_batch_id_with_empty_provenance` —
  entries with EMPTY provenance `batch_id` + a valid verified evidence
  batch: the `same_ean_conflict` row and the `rc3_report` `pack_conflict`
  row were both written under `""` (`assert '' ==
  'verified-empty-prov-7'`).
- `test_inconsistent_conflict_provenance_rejected_before_write` —
  entry provenance DISAGREES with the evidence on conflict paths the
  round-4 DB-row check never saw (an `rc3_report` entry, and a same-EAN
  loser whose winner-side provenance was consistent): the conflict rows
  were written under the wrong batch with `wrote=True`.

**Fix:**
- `scripts/ai0/publish.py` — the provenance of every conflict-row emitting
  entry (same-EAN losers in the dedup collapse AND `rc3_report` entries)
  is collected in `conflict_entry_ids` and joined into the round-4 batch
  verification: with an evidence `batch_id`, any non-empty row OR conflict
  provenance differing from it voids the batch BEFORE any write (zero
  rows); without one, the combined non-empty set must agree and becomes
  the batch id. After resolution, EVERY emitted conflict row
  (`same_ean_conflict` AND `pack_conflict`) is stamped with the VERIFIED
  batch id — an empty provenance no longer writes the conflict under `""`.

**Controls kept green:** round-5 source-field voids (raw_name, barcode,
quantity, unit, combined), unchanged-copy positive control, both EAN
orders (approved-first / unapproved-first), conflicting-strata
`same_ean_conflict` recording, post-approval-rebind void, round-4
store-only / synonym-only verified batch_id rows, original-gate-failed-
stratum void.

**Green:** `.venv/bin/pytest tests/ai0/test_publish.py -q` → **34 passed**
(32 round-6 + 2 new); full `tests/ai0/` **255 passed, 23 skipped**; `ruff
check` + `ruff format --check` + `ty check` clean on both touched files.
Evidence `evidence/ai0-publish-333/green-round7.txt`,
`evidence/ai0-publish-333/lint-ty-round7.txt`.

## Luna FIX round 8 (binding, 2026-12-13) — store binding

**Finding (Luna, head ea6b4132):** `scripts/ai0/sample_review.py:389` and
`scripts/ai0/publish.py:319` — a revised entry can change `store` while
keeping the approved identity and proposal; the publisher then writes the
branch name under a DIFFERENT `store_key` because `store` is absent from
the packet's `review_context` and from `_SOURCE_ONLY_FIELDS`.

**Red-first at ea6b4132:** `test_revised_copy_store_voids_batch` — change
ONLY the store on a validated copy (untouched original evidence, same
identity/proposal), publish against the scratch pg: the branch row landed
under `konzum:ilica-99` with `store_names=1, wrote=True` (evidence
`evidence/ai0-publish-333/red-first-round8.txt`); the unchanged-store
control passed (`konzum:ilica-77`).

**Fix:**
- `scripts/ai0/sample_review.py` — `_parse_entry` carries `store` and the
  packet record's `review_context` binds it (round-8 comment).
- `scripts/ai0/publish.py` — `store` joins `_SOURCE_ONLY_FIELDS`: the
  pre-dedup binding comparison voids the batch with zero writes when a
  validated copy's store differs from the approved artifact's record.

**Controls kept green:** round-5 source-field voids (raw_name, barcode,
quantity, unit, combined), unchanged-copy positive control, both EAN
orders (approved-first / unapproved-first), conflicting-strata
`same_ean_conflict` recording with verified batch ids, empty/disagreeing
provenance paths, post-approval-rebind void, round-4 store-only /
synonym-only verified batch_id rows.

**Green:** `.venv/bin/pytest tests/ai0/test_publish.py -q` → **36 passed**
(34 + 2 new round-8 tests); full `tests/ai0/` **257 passed, 23 skipped**;
`ruff check` + `ruff format --check` + `ty check` clean
(`evidence/ai0-publish-333/green-round8.txt`,
`lint-ty-round8.txt`).

## Luna FIX round 9 (binding, 2026-12-13) — output-file scope + malformed packet

**Finding (Luna, head 489cb619):**
1. `scripts/ai0/publish.py:503` — `_write_files` ALWAYS atomic-replaced BOTH
   destinations: an `rc3_report`-only or quarantined batch (zero product
   rows) rewrote `products.csv` despite the stated "ONLY
   `pack_conflicts.csv`" / "writes nothing" behavior — a conflict-only batch
   could replace existing fallback data (the merge of the untouched file was
   rewritten, clobbering any prior bytes).
2. `scripts/ai0/publish.py:540` — a digest-VALID but MALFORMED packet raised
   `JSONDecodeError` (truncated body) / `KeyError` (record missing required
   `stratum`/`identity` keys) / `TypeError` (non-object record line) out of
   `_packet_items()`/`_packet_records()` instead of failing closed.

**Red-first at 489cb619:** 3 new tests red —
`test_rc3_only_batch_leaves_products_csv_bytes_untouched` (rc3-only batch
rewrote products.csv; prior bytes clobbered),
`test_quarantined_only_batch_writes_nothing` (both files created with
zero rows, `wrote=True`),
`test_digest_valid_malformed_packet_voids_before_write` (JSONDecodeError
escaped; evidence
`evidence/ai0-publish-333/red-first-round9.txt`).

**Fix:**
- `scripts/ai0/publish.py` — `_write_files` writes each output file ONLY
  when that batch has rows for it: a destination with no rows keeps its
  EXACT prior bytes (or stays absent). `_packet_items`/`_packet_records`
  parse the approved artifact BEFORE the gate inside a try/except
  (`ValueError`/`KeyError`/`TypeError` → void result, zero writes, no
  exception escaping); the gate call's catch widened to the same set;
  `PublishResult.wrote` now reports whether ANY row landed (a zero-row
  batch reports `wrote=False`).
- `tests/ai0/test_publish.py` — round-9 tests (rc3-only bytes untouched,
  quarantined-only writes nothing, three malformed-packet variants void);
  `test_quarantined_and_rc3_routing`, `test_ambiguous_product_kind_never_publishes`
  and `test_second_gate_rebind_publishes_stratum_that_failed_original_gate`
  updated to the zero-row-batch-writes-nothing spec.

**Controls kept green:** round-5 source-field voids (raw_name, barcode,
quantity, unit, combined), unchanged-copy positive controls, both EAN
orders (approved-first / unapproved-first), conflicting-strata
`same_ean_conflict` recording with verified batch ids, empty/disagreeing
provenance paths, post-approval-rebind void, round-4 store-only /
synonym-only verified batch_id rows, round-8 store binding + unchanged-store
control.

**Green:** `.venv/bin/pytest tests/ai0/test_publish.py -q` → **39 passed**
(36 + 3 new round-9 tests); full `tests/ai0/` **260 passed, 23 skipped**;
`ruff check` + `ruff format --check` + `ty check` clean
(`evidence/ai0-publish-333/green-round9.txt`, `lint-ty-round9.txt`).

## Luna FIX round 10 (binding, 2026-12-13) — manual CSV precedence + full row-identity comparison (head 2ab12bcb → aae9151c)

**Findings (Luna, head 2ab12bcb):**
1. `publish.py` — a MANUALLY curated `products.csv` row for an EAN with
   NO human DB row: the AI DB insert still published the AI name, and
   readers prefer DB rows over the CSV fallback, so the preserved manual
   row was shadowed (the DB upsert only consulted `human`/`reviewed` DB
   rows, never the fallback).
2. `publish.py:347` (`_row_identity`) — same-EAN entries conflicted ONLY
   when `raw_name` or `brand` differed; entries differing only in
   `unit`, `quantity` or reviewed pack data were SILENTLY collapsed to
   the first, so the surviving row could show the wrong product size.

**RED-first at 2ab12bcb** (`evidence/ai0-publish-333/red-first-round10.txt`):
3 failed — manual-CSV EAN inserted an AI DB row (`published=1`, AI row in
`ai_product_enrichment`); unit-only and pack-only same-EAN pairs collapsed
with `pack_conflicts=0`.

**Fix:**
- `scripts/ai0/publish.py` — (1) the existing `products.csv` barcodes are
  collected BEFORE the DB boundary and skip the enrichment insert in
  `_write_db` (`manual_csv_eans`, both `conn` and `dsn` paths): the manual
  CSV row keeps precedence, no AI DB row shadows it; the CSV merge already
  preserved the row. (2) `_row_identity` now compares the PROJECTED
  publish-visible fields — `display_name` (raw name), `brand`, `unit`,
  `quantity` and the reviewed `pack` (qty/unit/multipack) — so any
  user-visible difference on a same-EAN pair is a recorded
  `same_ean_conflict` (loser recorded with the verified batch id, as for
  raw_name/brand), never a silent size collapse.
- `tests/ai0/test_publish.py` — 3 round-10 tests: manual-CSV precedence
  without a human DB row (hermetic against leaked module-scoped rows),
  unit/quantity-only same-EAN conflict, pack-data-only same-EAN conflict.

**Controls kept green:** all round-5..9 controls — source-field bindings
(raw_name/brand/ean/quantity/unit/store), verified batch ids on conflict
rows, row-scoped output writes, malformed packet fails closed, positive
unchanged-copy controls, both EAN orders, conflicting-strata recording,
post-approval-rebind void, round-4 store-only/synonym-only verified
batch_id rows.

**Green:** `.venv/bin/pytest tests/ai0/test_publish.py -q` → **42 passed**
(39 + 3 new round-10 tests); `ruff check` + `ruff format --check` +
`ty check` clean (`evidence/ai0-publish-333/green-round10.txt`,
`lint-ty-round10.txt`). Synthetic fixtures only; scratch pg only.
