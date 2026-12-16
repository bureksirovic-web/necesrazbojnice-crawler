# Frozen scan lookups for #629

Run `pytest tests/test_scan_frozen.py` from the repository root as an ordinary
user with PostgreSQL 16+ server binaries, `pg_config` and contrib installed.
Each run creates a private temporary cluster using `initdb`. PostgreSQL runs
over pipes in single-user mode. No existing database, API listener, credentials
or network connection are needed.

The scratch snapshot contains selected listings and prices from the public
2026-12-15 retailer crawl, with six chains and 15 stores. The three requested
slugs match the town register. Additional towns supply nearby and national
offers. The snapshot omits optional OSM adjacency and reviewed pack batches.
The date comes from the newest price row. The schema digest covers the SQL
files in `scripts/scan_frozen.py`'s `SCHEMA` tuple, concatenated in load order.

`inputs.json` lists 60 numeric scans and 13 chain-qualified lookups, including
the same kiwi code at Spar and Boso. Weighed labels with embedded weights
and unknowns are deliberate probes. The crawler receives digits or qualified
keys. UPC-E expansion and case-code rejection live in the web resolver, so these
fixtures exercise the API directly, including inputs the web resolver can reject.

Each town file has one GET per line. A successful product lookup also has its
one-item basket request. Replay compares the HTTP status and the entire JSON
body, serialized as compact UTF-8 with sorted object keys and a final LF.
Array order, dates, prices, nulls and error messages all count.

Only refresh the baseline deliberately, after reviewing the expected changes.

```sh
python scripts/scan_frozen.py --regenerate --db cjena_stage_scan
```

`--db` names the newly created scratch database. Only `cjena_stage_*` names
are accepted. The default is `cjena_stage_scan`. Tests never write the corpus.
