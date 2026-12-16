-- cr#631 (ENRICH-WEB 4): row-bound photo assets.
--
-- WHAT
--     Additive columns on public.product_photo so the /v2 photo route can
--     authorise and serve ONE indexed row's bytes with integrity checks:
--       original_rel  — row-bound original relative path (<source>/<ean>.<ext>)
--       thumb_rel     — row-bound thumbnail relative path (thumb/<source>/<ean>.webp)
--       thumb_sha256  — SHA-256 of the stored thumbnail bytes (a resized WebP
--                       does NOT carry the original's hash; never overwrite
--                       sha256 to make thumbnail checks pass)
--     The existing original sha256 is preserved unchanged.
--
-- WHO APPLIES IT
--     ADDITIVE migration for the LIVE cjena database — lanes never apply
--     prod DDL. Apply as a superuser via the normal release:
--
--     sudo -u postgres psql -v ON_ERROR_STOP=1 -d cjena \
--         -f service/db/migrations/2026-12-16_product_photo_assets.sql
--
-- IDEMPOTENCY
--     ADD COLUMN IF NOT EXISTS: re-running is a no-op.
--
-- ROLLBACK (additive; dropping is safe once nothing reads the columns):
--     ALTER TABLE public.product_photo
--         DROP COLUMN IF EXISTS original_rel,
--         DROP COLUMN IF EXISTS thumb_rel,
--         DROP COLUMN IF EXISTS thumb_sha256;
ALTER TABLE public.product_photo
    ADD COLUMN IF NOT EXISTS original_rel TEXT,
    ADD COLUMN IF NOT EXISTS thumb_rel    TEXT,
    ADD COLUMN IF NOT EXISTS thumb_sha256 TEXT;
