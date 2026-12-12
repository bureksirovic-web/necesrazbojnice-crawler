-- AI0-ENRICH#8 (cjena-crawler#336, epic #305): additive migration for the
-- reviewed AI enrichment tables. ADDITIVE ONLY: creates schema cjena (if
-- absent) and three NEW tables; no ALTER of any existing table. Nothing
-- reads these tables until the RC7/RC2 loaders opt in.
--
-- Apply (idempotent, transactional):
--   psql scratch -f service/db/migrations/2026-12-11_ai_enrichment.sql
--   psql scratch -f ops/provision-enrich-role.sql
-- Rollback (nothing depends on them until loaders opt in):
--   DROP TABLE cjena.ai_product_enrichment, cjena.ai_synonyms, cjena.ai_store_names;
--
-- Provenance contract (owner final review 2026-12-10): every published
-- attribute carries source, batch_id, model_id, prompt_version,
-- validator_version, review_status, reviewed_by, reviewed_at. Product-kind
-- class is a closed vocabulary (staple word maps to its default sense, e.g.
-- "naranča" = fresh fruit, distinct from juice/flavoured/scented);
-- ambiguous items get review_status='quarantined', not a class guess.
-- Per-group search exclusions live in search_exclusions (data only; live
-- search stays pure DB and reads it). Batch rollback is by batch_id.

BEGIN;

CREATE SCHEMA IF NOT EXISTS cjena;

CREATE TABLE IF NOT EXISTS cjena.ai_product_enrichment (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch_id text NOT NULL,
    ean text NOT NULL,
    display_name text,
    brand text,
    category text,
    pack text,
    bucket_tag text,
    confidence real,
    product_kind_class text NOT NULL DEFAULT 'other'
        CONSTRAINT ai_product_enrichment_kind_check CHECK (product_kind_class IN (
            'fresh_fruit', 'juice', 'flavoured', 'scented', 'other'
        )),
    search_exclusions jsonb NOT NULL DEFAULT '[]'::jsonb,
    source text NOT NULL
        CONSTRAINT ai_product_enrichment_source_check CHECK (source IN (
            'retailer_raw', 'rule', 'ai_proposal', 'human'
        )),
    model_id text,
    prompt_version text,
    validator_version text,
    review_status text NOT NULL DEFAULT 'proposed'
        CONSTRAINT ai_product_enrichment_status_check CHECK (review_status IN (
            'proposed', 'auto_validated', 'reviewed',
            'quarantined', 'rejected', 'rolled_back'
        )),
    reviewed_by text,
    reviewed_at timestamptz
);

-- Guard: CREATE TABLE IF NOT EXISTS silently accepts ANY existing table with
-- this name. Fail loudly when a pre-existing table is missing required
-- columns, instead of half-applying the indexes/constraints against it.
DO $$
DECLARE
    required text[] := ARRAY[
        'id', 'batch_id', 'ean', 'display_name', 'brand', 'category',
        'pack', 'bucket_tag', 'confidence', 'product_kind_class',
        'search_exclusions', 'source', 'model_id', 'prompt_version',
        'validator_version', 'review_status', 'reviewed_by', 'reviewed_at'
    ];
    missing text;
BEGIN
    SELECT string_agg(col, ', ' ORDER BY col) INTO missing
    FROM unnest(required) AS col
    WHERE NOT EXISTS (
        SELECT 1 FROM information_schema.columns ic
        WHERE ic.table_schema = 'cjena'
          AND ic.table_name = 'ai_product_enrichment'
          AND ic.column_name = col
    );
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION
            'cjena.ai_product_enrichment exists with an incompatible schema; '
            'missing columns: %', missing;
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS ai_product_enrichment_ean_idx
    ON cjena.ai_product_enrichment (ean);
CREATE INDEX IF NOT EXISTS ai_product_enrichment_batch_idx
    ON cjena.ai_product_enrichment (batch_id, review_status);

CREATE TABLE IF NOT EXISTS cjena.ai_synonyms (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch_id text NOT NULL,
    term text NOT NULL,
    kind text NOT NULL DEFAULT 'other',
    target text NOT NULL,
    source text NOT NULL
        CONSTRAINT ai_synonyms_source_check CHECK (source IN (
            'retailer_raw', 'rule', 'ai_proposal', 'human'
        )),
    model_id text,
    prompt_version text,
    validator_version text,
    review_status text NOT NULL DEFAULT 'proposed'
        CONSTRAINT ai_synonyms_status_check CHECK (review_status IN (
            'proposed', 'auto_validated', 'reviewed',
            'quarantined', 'rejected', 'rolled_back'
        )),
    reviewed_by text,
    reviewed_at timestamptz
);

-- Guard: fail loudly on a pre-existing wrong-shaped cjena.ai_synonyms.
DO $$
DECLARE
    required text[] := ARRAY[
        'id', 'batch_id', 'term', 'kind', 'target', 'source',
        'model_id', 'prompt_version', 'validator_version', 'review_status',
        'reviewed_by', 'reviewed_at'
    ];
    missing text;
BEGIN
    SELECT string_agg(col, ', ' ORDER BY col) INTO missing
    FROM unnest(required) AS col
    WHERE NOT EXISTS (
        SELECT 1 FROM information_schema.columns ic
        WHERE ic.table_schema = 'cjena'
          AND ic.table_name = 'ai_synonyms'
          AND ic.column_name = col
    );
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION
            'cjena.ai_synonyms exists with an incompatible schema; '
            'missing columns: %', missing;
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS ai_synonyms_term_idx ON cjena.ai_synonyms (term);
CREATE INDEX IF NOT EXISTS ai_synonyms_batch_idx
    ON cjena.ai_synonyms (batch_id, review_status);

CREATE TABLE IF NOT EXISTS cjena.ai_store_names (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch_id text NOT NULL,
    store_key text NOT NULL,
    clean_name text NOT NULL,
    source text NOT NULL
        CONSTRAINT ai_store_names_source_check CHECK (source IN (
            'retailer_raw', 'rule', 'ai_proposal', 'human'
        )),
    model_id text,
    prompt_version text,
    validator_version text,
    review_status text NOT NULL DEFAULT 'proposed'
        CONSTRAINT ai_store_names_status_check CHECK (review_status IN (
            'proposed', 'auto_validated', 'reviewed',
            'quarantined', 'rejected', 'rolled_back'
        )),
    reviewed_by text,
    reviewed_at timestamptz
);

-- Guard: fail loudly on a pre-existing wrong-shaped cjena.ai_store_names.
DO $$
DECLARE
    required text[] := ARRAY[
        'id', 'batch_id', 'store_key', 'clean_name', 'source',
        'model_id', 'prompt_version', 'validator_version', 'review_status',
        'reviewed_by', 'reviewed_at'
    ];
    missing text;
BEGIN
    SELECT string_agg(col, ', ' ORDER BY col) INTO missing
    FROM unnest(required) AS col
    WHERE NOT EXISTS (
        SELECT 1 FROM information_schema.columns ic
        WHERE ic.table_schema = 'cjena'
          AND ic.table_name = 'ai_store_names'
          AND ic.column_name = col
    );
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION
            'cjena.ai_store_names exists with an incompatible schema; '
            'missing columns: %', missing;
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS ai_store_names_key_idx ON cjena.ai_store_names (store_key);
CREATE INDEX IF NOT EXISTS ai_store_names_batch_idx
    ON cjena.ai_store_names (batch_id, review_status);

COMMIT;