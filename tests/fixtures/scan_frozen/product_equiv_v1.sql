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
