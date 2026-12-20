# Reviewed chain barcodes (#637)

The input is one extracted crawl day with a `products.csv` per chain. Run
from the repository root with the project Python environment. The default
command reads the archive and prints counts. It opens no database connection.

```sh
day=crawl-root/data/2026-12-15
python -m scripts.ai0.ean_alias "$day" --samples 20
python -m scripts.ai0.ean_alias "$day" --propose .tmp/aliases-20261215
```

Kaufland is the default target. Pass `--chain` to select another.
The preview can use an incomplete day. `no_exact_ean` counts target rows
whose normalized barcode appears in no other chain. Prefixes are counted
only for diagnostics. A target barcode seen elsewhere can still need an
alias for a different scan that the target lacks.

Both codes must be valid global barcodes. One-to-one pairs match folded
brand and name tokens, variant numbers, a single measured pack in base
units and packaging. `high_pairs` have matching explicit packaging (for
example TB and tetrapak). `medium_pairs` lack a packaging label on both
sides. A missing label never matches an explicit one. These bands describe
evidence in two listings, not model scores. Every occurrence of either
code must agree. `blocked` counts pairs that fail this check. Only `high`
and `medium` survivors go to proposal. The sample shows survivors first
and flags any excluded pairs with `blocked: true`.

Both proposal and publication require a YYYY-MM-DD directory containing
the crawler's full expected chain roster and passing its daily completeness
checks for products, stores and prices. The review binds the date, hashes
of all product files, listing IDs and votes.

The local AI0 off-peak and engine-load gates apply to proposal generation.
Qwen supplies a numeric identity score only. The batch directory must be
new. Keep `votes.json` unchanged. Give the human reviewer only `review.json`
to compare the two source listings for every eligible pair. Set each
`approved` value to JSON `true` for the same retail pack or `false` for a
mismatch or uncertainty. Scores below 0.98 are excluded. Every eligible
pair must pass, including confirmation of packaging. If no pair qualifies,
the review contains a single `revoke_all` entry naming the chain. Approving
it removes this method's aliases for that chain. Any rejection, missing
review or mismatched digest stops publication.
The digest binds the reviewed packet to the inputs and scores. Keep the
batch directory under trusted operator control.

```sh
python -m scripts.ai0.ean_alias "$day" --publish .tmp/aliases-20261215
```

Publication uses the local PostgreSQL socket and defaults to
`cjena_stage_grocery`. Only `--database cjena_stage_*` names are accepted.
The staging writer needs table creation rights in the existing `cjena`
schema. The migration grants SELECT to `cjena_ro`. Under the publication
lock, a newer day replaces this method's rows for the selected chain.
The snapshot date and digest survive removal in `cjena.ean_alias_snapshot`.
Identical replays do nothing. Older days and different same-day batches
are rejected. Both chain listing codes and the reviewed name, brand,
quantity and unit must still match at lookup time. Alias prices and
discount history start on the reviewed snapshot day.

Enable `V2_EAN_ALIASES=true` on the staging API and restart its workers.
Rollback by setting it to `false` and restarting. The default is off.
The scanner consumes GET `/v2/products/{ean}/` and GET `/v2/basket/`.
Exact prices take priority per chain on product detail and per store in
the basket. Only fallback offers add `alias_of` (the normalized scanned
EAN) and `chain_ean` (the actual retailer barcode). The product identity
and label facts stay keyed to the scan. The web label belongs to hr#1837.

## Safety rules (review round 2)

- Only strict GTINs (8, 12, 13 or 14 digits with a valid check digit) count as
  evidence, on every occurrence in the archive.
- Another chain's title of a candidate barcode blocks the pair only when it
  shows a different product (brand, measured pack, packaging, fat percentage);
  titles that cannot be parsed or name no brand prove nothing.
- A retailer code maps to one canonical barcode and no barcode is on both
  sides. The batch drops conflicting candidates, the table enforces it with a
  trigger, and the reader ignores any row that violates it.
- The scanned barcode keeps its identity: a retailer barcode answers as itself,
  an exact listing is never relabelled or date-floored by its own alias.
