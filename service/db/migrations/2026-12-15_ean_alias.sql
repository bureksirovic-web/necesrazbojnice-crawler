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
    GRANT SELECT ON cjena.ean_alias TO cjena_ro;
END;
$$;
