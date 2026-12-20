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

    -- Retain the last reviewed day even when a replacement removes all rows.
    CREATE TABLE IF NOT EXISTS cjena.ean_alias_snapshot (
        chain text NOT NULL,
        method text NOT NULL,
        snapshot_day date NOT NULL,
        batch_hash text NOT NULL,
        PRIMARY KEY (chain, method)
    );
    INSERT INTO cjena.ean_alias_snapshot (chain, method, snapshot_day, batch_hash)
    SELECT DISTINCT ON (chain, method) chain, method, snapshot_day, batch_hash
    FROM cjena.ean_alias
    WHERE snapshot_day IS NOT NULL AND batch_hash IS NOT NULL
    ORDER BY chain, method, snapshot_day DESC
    ON CONFLICT (chain, method) DO NOTHING;
    -- A retailer code is a GLOBAL barcode: one canonical barcode for it
    -- whatever the chain, and no barcode is both a retailer code and a
    -- canonical one (no chains, no conflicting mappings).
    CREATE OR REPLACE FUNCTION cjena.ean_alias_consistent() RETURNS trigger
    LANGUAGE plpgsql AS $guard$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM cjena.ean_alias a
            WHERE a.chain_ean = NEW.canonical_ean
               OR a.canonical_ean = NEW.chain_ean
               OR (a.chain_ean = NEW.chain_ean
                   AND a.canonical_ean <> NEW.canonical_ean)
        ) THEN
            RAISE EXCEPTION 'conflicting or chained EAN alias % -> %',
                NEW.chain_ean, NEW.canonical_ean;
        END IF;
        RETURN NEW;
    END;
    $guard$;
    DROP TRIGGER IF EXISTS ean_alias_consistent ON cjena.ean_alias;
    CREATE TRIGGER ean_alias_consistent BEFORE INSERT OR UPDATE ON cjena.ean_alias
        FOR EACH ROW EXECUTE FUNCTION cjena.ean_alias_consistent();
    GRANT SELECT ON cjena.ean_alias TO cjena_ro;
END;
$$;
