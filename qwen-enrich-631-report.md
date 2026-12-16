# cr#631 ENRICH-WEB 4 — display rights, row-bound photos, label-text gating

Branch: `lane/qwen-enrich-631` (rebased onto `d78961ff` = cr#666 merge).

## What shipped

1. **Register + rights** (`data/enrich_sources.yaml`, `scripts/enrich/schema.py`):
   production register with `display_right` per source — off=public,
   konzum/tommy/zoocity=family (owner-ruling scope pending the public-display
   legal check). Schema validates the enum; missing display_right fails closed
   to `none` (never implies public). YAML 1.1 quirk: bare `off` parses as
   boolean False, so the id is quoted.

2. **Policy layer** (`service/content_display.py`): `DisplayPolicy` wraps
   `Gate.display_right` + `Gate.can_display` (right AND per-use clearance;
   family use requires an authenticated session; `none` never served).
   `FAMILY_HEADER = "x-cjena-family"`, accepted value exactly `"1"`.
   `cache_control()`: public OFF → `public, max-age=86400` (unchanged);
   anything gated or denied → `private, no-store`.

3. **Row-first photo route** (`service/routers/v2.py`): one product_photo row
   (ean, source) is the unit of authority. Selection: rows for the EAN,
   OFF first then canonical source order, size-independent. For the chosen
   row: display-right + show_image clearance decide the audience; anonymous
   callers get family-right content as 404. The row's OWN file
   (`resolve_original`/`resolve_thumb` in `crawler/store/photo_store.py`,
   no cross-source fallback) is read and verified against the row's indexed
   `sha256` (full) / `thumb_sha256` (thumb); mismatch/missing → 404. An
   indexed OFF row whose file is missing never serves shop bytes for the
   same EAN. Missing thumb metadata fails closed until the staging backfill
   populates `thumb_sha256`. `X-Photo-Licence` travels from the row.

4. **Schema** (additive): migration `2026-12-16_product_photo_assets.sql`
   adds `original_rel`, `thumb_rel`, `thumb_sha256` (nullable); original
   `sha256` preserved. `psql.sql`, `PRODUCT_PHOTO_DDL` and the 2026-12-11
   migration kept in column-set sync (test_photo_store DDL-sync test updated
   to the 11-column set). `PHOTO_UPSERT_SQL` carries the new columns; the two
   upsert callers (`scripts/tommy_photos.py`, `scripts/photo_store_dryrun.py`)
   pass relpaths + thumb sha. Thumbnails written atomically (temp + replace).

5. **Label text** (`service/product_info.py::filter_for_display` +
   `product_detail`): each label field and each nutrient is kept only when
   its ACTUAL provenance source's right + show_text clearance permit the
   audience; missing/ambiguous provenance withheld; all-denied nutrition key
   omitted. product_detail is the only /v2 endpoint returning enrichment
   label fields (inventory: search/cards carry no label text).

## Family-session contract (companion hr issue)

The hr proxy (`web/app/api/v2/[...path]/route.ts`) currently does NOT forward
`x-cjena-family`. Contract: forward the header with value exactly `1` only
when the validated `cjena_gate` cookie passes (`gateCookieValid` in
`web/lib/family-gate.ts`); otherwise omit. Release of family-gated display
content is blocked until the hr companion lands.

## Tests

- `tests/test_content_display_631.py` — rights matrix, fail-closed boundaries,
  header contract, cache-control boundaries (10 tests).
- `tests/test_photo_display_631.py` — 12-combination matrix (3 rights × 2
  sessions × 2 sizes), hash==indexed proof, corrupt-asset 404, OFF-row-no-
  shop-bytes regression, missing thumb metadata fail-closed, wildcard EAN.
- `tests/test_label_display_631.py` — per-field/per-nutrient gating through
  the real route with stubbed DB.
- `tests/test_photo_store.py` — stub DB reworked row-first; DDL-sync test
  extended to 11 columns.

Prove: `.venv/bin/python -B -m pytest --noconftest -q tests/test_content_display_631.py tests/test_photo_display_631.py tests/test_label_display_631.py tests/test_photo_store.py` → 101 passed.
`uv run ruff check` + `uv run ty check` clean.

## Rollback

`git revert` — the route reverts to glob+row-licence serving; the migration
is additive (drop columns if needed).
## Luna r1 fixes (VERDICT: FIX -> addressed)

1. **P1 fall-through**: selection now picks exactly ONE row (OFF first, then
   canonical order) and authorises only that row; a denied selection 404s
   without trying another source's bytes.
2. **P2 `per` provenance**: `per` is gated like any nutrient — included only
   when its OWN provenance entry is present and permitted; missing/ambiguous
   withholds it.
3. **P2 denial cache**: every photo-route denial (invalid EAN, no rows,
   denied right, missing asset, hash mismatch) now sends
   `Cache-Control: private, no-store`.

## Luna r2 fixes (VERDICT: FIX -> addressed)

1. **P1 row-exact asset**: the SELECT now carries `original_rel`/`thumb_rel`;
   when present the route resolves the row's indexed relpath directly
   (containment-checked under PHOTO_ROOT) — a rel pointing at a missing file
   is that row's missing asset (404), never a glob to another same-source
   file. Only legacy rows without rel fall back to the canonical glob.
2. **P2 read failures**: `read_bytes()` wrapped — a file vanishing/becoming
   unreadable after resolution is the contract's 404 with
   `private, no-store`, not a 500.
