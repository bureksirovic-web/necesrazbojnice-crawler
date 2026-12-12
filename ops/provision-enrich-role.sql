-- AI0-ENRICH#8 (cjena-crawler#336): provision role cjena_enrich for the AI
-- enrichment loaders. INSERT/UPDATE/DELETE on exactly the three reviewed
-- enrichment tables; nothing else. Run after
-- service/db/migrations/2026-12-11_ai_enrichment.sql. Idempotent.
--
-- Rollback:
--   REVOKE INSERT, UPDATE, DELETE ON cjena.ai_product_enrichment,
--       cjena.ai_synonyms, cjena.ai_store_names FROM cjena_enrich;
--   DROP ROLE cjena_enrich;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cjena_enrich') THEN
        CREATE ROLE cjena_enrich NOLOGIN;
    END IF;
END
$$;

GRANT INSERT, UPDATE, DELETE
    ON cjena.ai_product_enrichment, cjena.ai_synonyms, cjena.ai_store_names
    TO cjena_enrich;