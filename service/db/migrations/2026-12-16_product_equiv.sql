-- Only reviewed pairs belong here. Store each undirected link once.
CREATE TABLE IF NOT EXISTS cjena.product_equiv (
    product_id_a integer NOT NULL REFERENCES public.products (id),
    product_id_b integer NOT NULL REFERENCES public.products (id),
    evidence_class text NOT NULL CHECK (evidence_class IN ('E1', 'E2', 'E3')),
    evidence_ref text NOT NULL CHECK (btrim(evidence_ref) <> ''),
    approved_by text NOT NULL CHECK (btrim(approved_by) <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (product_id_a, product_id_b),
    CHECK (product_id_a < product_id_b)
);

CREATE INDEX IF NOT EXISTS product_equiv_reverse ON cjena.product_equiv (product_id_b);

GRANT USAGE ON SCHEMA cjena TO cjena_ro;
-- The validator runs with the reader's privileges, including on an empty table.
GRANT SELECT ON cjena.product_equiv, public.products, public.chain_products,
    public.product_info, cjena.product_facts_active, cjena.offer_pack_active TO cjena_ro;

-- Human approval is necessary but cannot override contradictory catalogue,
-- listing or reviewed data. Be conservative: require one identical product
-- description and one explicit pack across both sets of listings. A missing
-- or ambiguous listing must be resolved before publishing the pair.
-- Use this same predicate at read time: imports can change either side
-- without ever writing the approval row.
CREATE OR REPLACE FUNCTION cjena.product_equiv_valid(integer, integer)
RETURNS boolean LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
    SELECT count(DISTINCT p.id) = 2
       AND bool_and(p.ean ~ '^[1-9][0-9]{7,12}$'
           -- Restore stripped UPC zeros before checking the GS1 digit.
           AND cjena.gtin_is_valid(lpad(p.ean, 13, '0'))
           AND p.ean <> '8999999999971'  -- common.barcodes.KNOWN_SAMPLE_EANS
           AND NOT (length(p.ean) = 8 AND left(p.ean, 1) = '2')
           AND lpad(p.ean, 13, '0') !~ '^(02|04|2)'
           AND coalesce(btrim(p.name), '') <> ''
           AND btrim(cp.name) <> ''
           AND coalesce(btrim(cp.unit), '') <> ''
           AND coalesce(cp.quantity, '') ~ '^[0-9]+([.,][0-9]+)?$'
           AND cp.quantity ~ '[1-9]')
       AND count(DISTINCT (lower(btrim(p.name)), lower(btrim(p.brand)), p.quantity, p.unit)) = 1
       AND count(DISTINCT (lower(btrim(cp.name)), lower(btrim(cp.brand)),
                           lower(btrim(cp.unit)), CASE
                               WHEN cp.quantity ~ '^[0-9]+([.,][0-9]+)?$'
                               THEN replace(cp.quantity, ',', '.')::numeric
                           END)) = 1
       AND count(DISTINCT (info.brand, info.net_qty, info.ingredients,
                           info.allergens, info.nutrition)) = 1
       AND count(DISTINCT (f.leaf_id, f.commodity, f.variant, f.brand, f.clean_name)) = 1
       AND bool_and(f.review_status IS NULL OR f.review_status = 'published')
       AND count(DISTINCT (pack.family, pack.size, pack.inner_qty,
                           pack.pack_count, pack.wholesale_case)) = 1
    FROM public.products p
    JOIN public.chain_products cp ON cp.product_id = p.id
    LEFT JOIN public.product_info info ON info.ean = p.ean
    LEFT JOIN cjena.product_facts_active f ON f.product_id = p.id
    LEFT JOIN cjena.offer_pack_active pack ON pack.chain_product_id = cp.id
    WHERE p.id IN ($1, $2);
$$;

GRANT EXECUTE ON FUNCTION cjena.product_equiv_valid(integer, integer) TO cjena_ro;

CREATE OR REPLACE FUNCTION cjena.validate_product_equiv()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF cjena.product_equiv_valid(NEW.product_id_a, NEW.product_id_b) IS NOT TRUE THEN
        RAISE EXCEPTION 'incompatible or unverified barcode pair (%, %)',
            NEW.product_id_a, NEW.product_id_b USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER product_equiv_publication
BEFORE INSERT OR UPDATE ON cjena.product_equiv
FOR EACH ROW EXECUTE FUNCTION cjena.validate_product_equiv();

-- Validate any existing #652 rows before rollout can commit.
UPDATE cjena.product_equiv SET evidence_ref = evidence_ref;
