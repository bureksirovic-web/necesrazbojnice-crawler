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

## Staging rollout

Keep `SCAN_ALIAS=0` until the staging schema owner has run
`python scripts/rollout_scan_alias.py --db cjena_stage_scan`. This defaults
to the same staging database and rejects names outside `cjena_stage_*`.
It requires the base schema, product facts migration, and permission to
switch to the existing reader role. It installs the migration, checks
existing pairs, grants SELECT and probes both columns as `cjena_ro` in
one transaction. Only then enable `SCAN_ALIAS=1`. The API checks the
publication trigger and reader privilege on startup. Roll back by setting
the flag to zero and restarting the staging API.

Pairs require individual review and matching catalogue and listing names,
brands and packs. Missing listing quantities and disagreements in active
facts, label ingredients, nutrition, allergens or reviewed packs block
publication. The reader repeats those checks before using a link. Rerun
the staging rollout after upgrading to install the shared validation function.

## Supplemental tests

The frozen schema digest includes the original #652 table definition in
`product_equiv_v1.sql` at crawler revision `97a6cf75`. The replay applies
the real rollout to that baseline before switching to the reader. A second
private snapshot adds `positive.sql` for all 13 qualified scans and the two
Boso promotions, a third Boso with no low and a nearby Lidl offer.
Pytest compares its alias responses with `web/alias.jsonl`,
the same input Vitest reads. These additions never enter regeneration.

## Offline PR replay

The web source is pinned to `bureksirovic-web/necesrazbojnice` revision
`1e32f663990f4743c891f84315beab09df99c20e`. `web.patch` applies from that
repository's root. The local `web/` contains the unpatched resolver, relevant
mapper and type excerpts, GTIN helpers, and the original Vitest config.
CI applies the patch before Vitest. Use a disposable copy for local runs.
The offline adapter uses the standard JSON response factory and limits
transport and product metadata to the recorded requests. The price and
promotion paths run through the patched mapper and route.

Run from the crawler root with Node 22.18+ and npm. The workflow needs only
the PR checkout and public packages pinned by the lockfile.

```sh
(
  set -eu
  export TMPDIR="$(mktemp -d /tmp/scan-replay.XXXXXXXX)"
  cp -R tests/fixtures/scan_frozen/. "$TMPDIR/"
  cd "$TMPDIR"
  git apply web.patch
  npm ci --prefix web --ignore-scripts --no-audit --no-fund
  web/node_modules/.bin/vitest run --config web/vitest.config.ts \
    --configLoader native --no-cache --no-fsModuleCache resolve.test.ts
)
```

For a pin update, apply the patch to an isolated web checkout. Copy
`resolve.test.ts`, `inputs.json`, `djakovo.jsonl` and `web/alias.jsonl` there
at the same relative paths and repeat the Vitest command from its root.
Refresh the unpatched excerpts and lockfile together.

## Regeneration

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
