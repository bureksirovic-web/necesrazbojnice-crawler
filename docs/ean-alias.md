# Reviewed chain barcodes (#637)

The input is one extracted crawl day with a `products.csv` per chain. Run
from the repository root with the project Python environment. The default
command reads the archive and prints counts. It opens no database connection.

```sh
day=crawl-root/data/2026-12-15
python -m scripts.ai0.ean_alias "$day"
python -m scripts.ai0.ean_alias "$day" --propose .tmp/aliases-20261215
```

Kaufland is the default target. Only its 385888, 385889 and 385989 prefixes
enter candidate selection. Other targets can be selected with `--chain`.
A prefix alone gives no confidence. The target must lack the canonical
barcode. The two valid global codes must have a unique match on brand,
folded name tokens including variant numbers, measured quantity in base
units and explicit packaging. The job treats TB as tetrapak. Unknown
packaging, conflicts and multipacks are excluded.

The local AI0 off-peak and engine-load gates apply to proposal generation.
Qwen supplies a numeric identity score only. The batch directory must be
new. Keep `votes.json` unchanged. Give the human reviewer only `review.json`
to compare the two source listings for each sampled pair. Set each
`approved` value to JSON `true` for the same retail pack or `false` for a
mismatch or uncertainty. Scores below 0.98 are excluded. The sample is
selected in hash order from eligible pairs and covers 10% rounded up,
at least 50 or all if fewer. Every sampled pair must pass. Any rejection,
missing review, mismatched digest or empty sample stops publication.
The digest binds the reviewed packet to the inputs and scores. Keep the
batch directory under trusted operator control.

```sh
python -m scripts.ai0.ean_alias "$day" --publish .tmp/aliases-20261215
```

Publication uses the local PostgreSQL socket and defaults to
`cjena_stage_grocery`. Only `--database cjena_stage_*` names are accepted.
The staging writer needs table creation rights in the existing `cjena`
schema. The migration grants SELECT to `cjena_ro`. Each transaction
replaces this method's rows for the selected chain. Conflicts roll back
the entire transaction.

Enable `V2_EAN_ALIASES=true` on the staging API and restart its workers.
Rollback by setting it to `false` and restarting. The default is off.
The scanner consumes GET `/v2/products/{ean}/` and GET `/v2/basket/`.
Exact prices take priority per chain on product detail and per store in
the basket. Only fallback offers add `alias_of` (the normalized scanned
EAN) and `chain_ean` (the actual retailer barcode). The product identity
and label facts stay keyed to the scan. The web label belongs to hr#1837.
