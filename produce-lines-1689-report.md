# produce-lines-1689 — S1 basket matcher picks wrong product for everyday produce

Issue: bureksirovic-web/necesrazbojnice#1689 (S1, owner test Đakovo).
Branch/lane: `lane/produce-lines-1689` @ worktree `/home/tomi/worktrees/necesrazbojnice-crawler/produce-lines-1689`.
Commits: `d43a6cc7` (RED test, committed alone), `27c12f6a` (fix + green test).

## Reproduction (owner's exact list)

`POST /v2/basket/lines` town `djakovo`, lines `mlijeko 5, čokolino, banane 2,
rajčica 2, tikvice 2, paprika 2, kruh, tortilje`. Before the fix, Kaufland
Đakovo (store 2459): `complete=false`, `missing=[tikvice]`, and wrong picks:

- rajčica → `Podravka pasirana istarska rajčica 200 g` (processed)
- paprika → `Kotanyi paprika s aromom dima 25 g` (spice)
- tikvice → missing although `Tikvica 212922 1 KG 2,49` is listed
- banane unitless → counted as packs, unit "pak"
- čokolino → cheapest-per-kg size (`Lino lješnjak` family tie broken by price),
  not the store's modal 200 g pack

## Changes

### service/listing_queries.py
- `_PRODUCE_STEMS`: folded query term → word-boundary name stem for bare
  produce nouns (rajčica, paprika, tikvice, krastavci, luk, krumpir, mrkva,
  banane, jabuke, kupus, salata, limun …). Inflected forms (`\w*` tail) match
  both directions — `TIKVICE` query matches a `Tikvica` listing and vice versa.
- `_PRODUCE_EXCLUDED_NAME`: pasiran|umak|koncentrat|sok|mlj|zacin|arom|susen|
  ajvar|konzerv|smrznut (word-boundaried). Processed forms qualify only when
  the LINE names them — a multi-word line never reaches the bare-produce branch.
  Loose rfz/rfs bags are NOT excluded (same fresh produce, bagged).
- New basket branch in `listing_rules()`: required name = produce stem,
  processed exclusion + non-food/composites category exclusion, `prefer_head`.
  **No anchor** — the basket route infers volume from the anchor for staples.
- Exports `PRODUCE_TERMS` for basket_lines.

### service/basket_lines.py
- `_is_produce_line()`: bare produce noun, no explicit unit.
- `_pack_count`: unitless produce counts its natural dimension (winner's
  canonical pack base) instead of retail packs — consistently for ranking,
  suggestions and totals.
- `_query_line_candidates`:
  - unitless produce infers family per store: MASS when weight-sold offers
    exist, else PIECE (prefer weight); explicit units/EAN pins untouched.
  - fuzzy fallback (#1689 rule 4): when the anchored exact scan comes up empty
    for a produce line with rules, relaxed+fuzzy scans still run and winners
    are promoted — fresh-name validation (`rules.accepts`) is applied to every
    candidate. This fixes tikvice: the indexed exact anchor (`\ytikvic\y`)
    missed `Tikvica` (truncation), and the previous code returned `{}`.
  - brand-only unsized lines (čokolino): winner rank is prefixed with modal
    normalized pack size per store — mode over distinct available listings
    (0.2 kg ×3 at Kaufland Đakovo vs 0.33/0.35/0.5/1/1.4 kg) — ties fall
    through to the existing head-rank/price ranking. Explicit size/count lines
    and staples with natural dimensions keep existing semantics.
- Serialization: unitless produce lines report the inferred unit (`kg`/`kom`),
  never `pak`.

## Result (Kaufland Đakovo, pilot DB, pub 2026-12-11)

complete=true, missing=[], 8/8 chosen:

| line | chosen | pack | count | price |
|---|---|---|---|---|
| mlijeko 5 | Mlijeko … 1 L | 1 l | 5 | 0.44 (control, unchanged) |
| čokolino | Lino lješnjak čokolino 200 g | 0,2 kg | 1 | 2.49 (modal size) |
| banane 2 | Banane | 1 kg | 2 | 0.69/kg |
| rajčica 2 | Rajčica grapolo | 1 kg | 2 | 2.49/kg |
| tikvice 2 | Tikvica | 1 kg | 2 | 2.49/kg |
| paprika 2 | Paprika babura | 1 kg | 2 | 2.49/kg |
| kruh | Bijeli kruh 400 g | 0,4 kg | 1 | 0.59 (control, unchanged) |
| tortilje | KLC.Tortilje pšenične 6/1 370 g | 2,22 kg | 1 | 1.39 (control, unchanged) |

Total 22.99 EUR; four produce lines at 2 kg with unit "kg". Kaufland Đakovo is
complete and in the ranking (Lidl/spa/NTL/Studenac also complete — allowed).

## Proving command

```
CJENA_V2_TEST_DSN=postgresql:///cjena_scratchdb_pilot_20261212 \
  uv run --frozen pytest tests/test_api_basket_lines_produce_realdb.py \
  tests/test_basket_lines.py tests/test_basket_lines_rc2.py -q
```
→ 94 passed, 9 skipped (pre-existing sudo-postgres conditions), evidence in
`evidence/produce-lines-1689/proving-run.txt`.

Full suite against the pilot DSN: 4217 passed, 17 failed — all 17 fail
identically on the unmodified tree (verified via `git stash` baseline run),
pre-existing pilot-DB data mismatches (search_trgm, staples grid, town filter,
history scope, EAN lookup), unrelated to this change.

## Rollback

`git revert 27c12f6a` (single commit, no DB migration, no config change).

## Blockers / notes

- None. `lane-done` PR title template references the crawler repo; hr reference
  written in the PR body per the brief.