-- #637. Applied inside the offline publisher's transaction.
DO $$
BEGIN
    IF current_database() !~ '^cjena_stage_[a-z0-9_]+$' THEN
        RAISE EXCEPTION 'EAN alias publication requires a staging database';
    END IF;

    CREATE TABLE IF NOT EXISTS cjena.ean_alias (
        chain text NOT NULL CHECK (chain <> ''),
        chain_ean text NOT NULL CHECK (chain_ean ~ '^[0-9]{8,14}$'),
        canonical_ean text NOT NULL CHECK (canonical_ean ~ '^[0-9]{8,14}$'),
        method text NOT NULL CHECK (method <> ''),
        confidence numeric NOT NULL CHECK (confidence BETWEEN 0 AND 1),
        PRIMARY KEY (canonical_ean, chain),
        UNIQUE (chain, chain_ean),
        CHECK (chain_ean <> canonical_ean)
    );
    -- Older staging rows lack review bindings and cannot join either listing.
    ALTER TABLE cjena.ean_alias
        ADD COLUMN IF NOT EXISTS retailer_code text,
        ADD COLUMN IF NOT EXISTS retailer_pack jsonb,
        ADD COLUMN IF NOT EXISTS canonical_chain text,
        ADD COLUMN IF NOT EXISTS canonical_code text,
        ADD COLUMN IF NOT EXISTS canonical_pack jsonb,
        ADD COLUMN IF NOT EXISTS snapshot_day date,
        ADD COLUMN IF NOT EXISTS batch_hash text;
    GRANT SELECT ON cjena.ean_alias TO cjena_ro;
END;
$$;
