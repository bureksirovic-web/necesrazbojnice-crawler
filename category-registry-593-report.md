# Lane report — category-registry-593 (GROCERY R0·B)

Issue: bureksirovic-web/necesrazbojnice-crawler#593. Branch `lane/category-registry-593`.
Binding guide: ENRICHED comment + parent DECISION on cr#593 (gorivo stays a
search-only fuel selector restricted to ina/petrol; export includes gorivo in
web_codes flagged search_only_fuel; search-category parameter surface unaffected
by the grocery scope YAML exclusion #577). Serves GOAL F2.

## What shipped (crawler side)

- `service/chain_categories.py` — single shared registry:
  - `SEARCH_CATEGORY_PARAMS`: 13 hr web slugs + legacy aliases (`grocery`,
    `hrana`, `ljekarna`, `odjeca`, `beba`).
  - `WEB_CATEGORY_CODES`: frozenset of exactly the 13 hr `CHAIN_CATEGORIES`
    slugs (namirnice, drogerija, ljekarne, gradevinski-materijal, namjestaj,
    elektronika, sport, odjeca-obuca, bebe, ljubimci, auto, knjige, gorivo).
  - `FUEL_SEARCH_CHAINS = ("ina", "petrol")` — the parent DECISION's fuel
    restriction; `gorivo` resolves to pseudo-category `fuel` with no
    chain-registry membership.
  - `registry_export()` + `python -m service.chain_categories` → deterministic
    sorted JSON: `aliases`, `search_only_fuel` (`{chains, codes}`), `web_codes`.
    Legacy aliases excluded from `web_codes`; repeated runs byte-identical
    (verified `cmp`).
- `service/routers/v2.py`:
  - duplicate `_SEARCH_CATEGORY_PARAMS` dict replaced by the shared registry
    (`_SEARCH_CATEGORY_PARAMS = SEARCH_CATEGORY_PARAMS`); `_resolve_search_category`
    preserved (422 unknown; diacritics/whitespace/case-insensitive).
  - new `_chain_matches_search_category(code, mapped)`: `fuel` → code in
    FUEL_SEARCH_CHAINS; otherwise `get_chain_category(code) == mapped`. Used in
    both the candidate eligibility filter and the national-fallback filter
    (ina/petrol are grocery chains, so the national pass excludes them exactly
    as before — the fuel selector works off the chain registry, per DECISION).
  - `search_products` `category` param docs updated to the 13 slugs + aliases
    + the fuel-selector note.
- `tests/test_category_registry.py` — 24 tests: `test_every_web_category_resolves`
  parameterized over the exact 13 web→resolver pairs; web_codes = exactly 13
  keys; legacy aliases valid; `" NAMJEŠTAJ "` → electronics_home; unknown
  `banana` → 422; fuel selector pins; export determinism + alias exclusion +
  search_only_fuel flag.
- RED evidence: `evidence/category-registry-593/red.log` (proven red at main:
  `ImportError: cannot import name 'FUEL_SEARCH_CHAINS'` — the registry did not
  exist; the six 422 pairs then fail at resolve).

## Proving

- `uv run pytest tests/test_category_registry.py -q` → **24 passed**.
- `uv run pytest -q -o addopts=` → see counts below (full suite).
- `python -m service.chain_categories` → sorted JSON with `web_codes` +
  `aliases`; legacy aliases excluded from web codes; byte-identical across runs.
- `ruff check` / `ruff format --check` / `ty check` clean on touched files.

## HR companion (next step — hr repo; this worktree has no web/ tree)

Guide fallback applied: crawler side + generator contract shipped here; the hr
files land in the hr repo as the next step.

1. **`web/scripts/generate-category-codes.mjs`** (new, deterministic generator
   consuming the crawler JSON):

```js
// GENERATED-FILE SOURCE: run from the hr repo root.
// #593: web/lib/category-codes.generated.ts is generated from the crawler's
// single category registry. Source of truth: `python -m
// service.chain_categories` in bureksirovic-web/necesrazbojnice-crawler.
// Deterministic: sorted keys, fixed header; repeated runs byte-identical.
import { execFileSync } from "node:child_process";
import { writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const webRoot = dirname(dirname(fileURLToPath(import.meta.url)));
const crawlerDir =
  process.env.CRAWLER_DIR ?? join(webRoot, "..", "necesrazbojnice-crawler");

const json = JSON.parse(
  execFileSync("python3", ["-m", "service.chain_categories"], {
    cwd: crawlerDir,
    encoding: "utf8",
  }),
);

const slugs = Object.keys(json.web_codes).sort();
const out = [];
out.push(
  "// GENERATED FILE — do not edit.",
  "// Source: bureksirovic-web/necesrazbojnice-crawler service/chain_categories.py",
  "// via `python -m service.chain_categories` (#593).",
  "// Regenerate: node web/scripts/generate-category-codes.mjs",
  "",
  "export const CATEGORY_CODES = {",
);
for (const slug of slugs) {
  out.push(`  ${JSON.stringify(slug)}: ${JSON.stringify(json.web_codes[slug])},`);
}
out.push("} as const;", "");
out.push("export type CategoryCode = keyof typeof CATEGORY_CODES;");
out.push(
  "export type ChainCategoryKind = (typeof CATEGORY_CODES)[CategoryCode];",
  "",
  "export const SEARCH_ONLY_FUEL_CODES = [",
);
for (const code of json.search_only_fuel.codes.sort()) {
  out.push(`  ${JSON.stringify(code)},`);
}
out.push("] as const;", "");
out.push("export const FUEL_SEARCH_CHAINS = [");
for (const chain of [...json.search_only_fuel.chains].sort()) {
  out.push(`  ${JSON.stringify(chain)},`);
}
out.push("] as const;", "");
writeFileSync(join(webRoot, "lib", "category-codes.generated.ts"), out.join("\n") + "\n");
```

2. **`web/lib/category-codes.generated.ts`** (generated): `CATEGORY_CODES`
   (13 slug→registry-category), `CategoryCode` union, `ChainCategoryKind`,
   `SEARCH_ONLY_FUEL_CODES = ["gorivo"]`, `FUEL_SEARCH_CHAINS = ["ina","petrol"]`.

3. **`web/lib/categories.ts`** (68–70, 109–143, 303–327): type
   `ChainCategory.slug` as the generated `CategoryCode` union (import from
   `./category-codes.generated`); keep the `searchInChains` request shape
   byte-identical. No Croatian labels, tile visibility or `category-registry.ts`
   changes (do-not-touch list).

4. **`web/lib/category-codes.test.ts`** (new parity test): sorted generated
   codes equal sorted `CHAIN_CATEGORIES.map(c => c.slug)` with 13 unique
   entries.

## Do-not-touch compliance

Retailer adapters, DB schema, persisted CATEGORIES, CHAIN_CATEGORIES
assignments, Croatian labels, tile visibility, `web/lib/category-registry.ts`,
ranking, product facts, grocery scope YAML (F3): untouched.

## Rollback

`git revert` of the lane commit — the six slugs 422 again; no data migration.