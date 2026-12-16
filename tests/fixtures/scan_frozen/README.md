# Frozen scan lookups for #629

Run `pytest tests/test_scan_frozen.py` from the repository root as an ordinary
user with PostgreSQL 16+ server binaries, `pg_config` and contrib installed.
Each run creates a private temporary cluster using `initdb`. PostgreSQL runs
over pipes in single-user mode. No existing database, API listener, credentials
or network connection are needed.

The scratch snapshot contains selected listings and prices from the public
2026-12-15 retailer crawl, with six chains and 15 stores. The three requested
slugs match the town register. Additional towns supply nearby and national
offers. Synthetic rows add two UPC-A targets. One has a cheaper prior price,
a promotion in Đakovo and an unavailable offer in Zagreb. Its approved
alternate barcode has a Kaufland offer. Replay checks that only
`SCAN_ALIAS=1` adds it to product detail and the one-item basket.
The frozen files always use `SCAN_ALIAS=0`. Other rows add a
reviewed 500 g pack for a 250 g listing and two priced stores beyond the
200 nearest unpriced stores so Zagreb exercises `nearby_offer`. Optional
OSM adjacency is omitted.
The date comes from the newest price row. The schema digest covers the SQL
files in `scripts/scan_frozen.py`'s `SCHEMA` tuple, concatenated in load order.

`inputs.json` lists 60 numeric scans and 13 chain-qualified lookups, including
the same kiwi code at Spar and Boso. Weighed labels with embedded weights
and unknowns are deliberate probes. The crawler receives digits or qualified
keys. Raw UPC-E scans deliberately miss the API. The web resolver expands
them when the scanner sends `format=upc_e`.

CI pins the web commit in the `scan-resolver` job in `.github/workflows/ci.yml`.
Run the resolver test from this repository with `WEB` set to the absolute
path of a local web checkout's `web` directory with dependencies installed.
It feeds the Đakovo responses to the real route and API mapper offline.
`03810806` covers the double-zero prefix. `11234511` checks each store's
price and date, including two Boso branches with different prices and dates.
The merge check requires success from both the job and its Vitest step.

```sh
"$WEB/node_modules/.bin/vitest" run --config "$WEB/vitest.config.ts" \
  --configLoader native --no-cache --no-fsModuleCache tests/fixtures/scan_frozen/resolve.test.ts
```

Each town file has one GET per line. Every product lookup, including a miss,
has a one-item basket request. Replay compares the HTTP status and the entire JSON
body, serialized as compact UTF-8 with sorted object keys and a final LF.
Array order, dates, prices, nulls and error messages all count.

Only refresh the baseline deliberately, after reviewing the expected changes.

```sh
python scripts/scan_frozen.py --regenerate --db cjena_stage_scan
```

`--db` names the newly created scratch database. Only `cjena_stage_*` names
are accepted. The default is `cjena_stage_scan`. Tests never write the corpus.
