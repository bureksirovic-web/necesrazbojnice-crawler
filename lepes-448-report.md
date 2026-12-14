# #448 — Ljekarne LEPEŠ adapter: report

Issue: bureksirovic-web/necesrazbojnice-crawler#448 (new store adapter for
ljekarne-lepes.hr; chain "Ljekarne LEPEŠ", 3 pharmacy rows in the census).

Lane: `lane/lepes-448` in worktree `/home/tomi/worktrees/necesrazbojnice-crawler/lepes-448`,
base main @ 5127d8f. No `git worktree add`; no other worktrees touched.

## What was built

- `crawler/store/lepes.py` — `LepesCrawler(BaseCrawler)`, `CHAIN = "lepes"`:
  - **Discovery through the Cjenik index** `https://ljekarne-lepes.hr/web/cjenik/34141/`
    (never the hardcoded dated sample URL). File names are parsed for the
    branch identifier, `ROBA`/`USLUGE` type token, publication date and
    time (`<branch>_<...>_ROBA_<seq>_<YYYYMMDD>_<HHMM>.CSV`, matched
    case-insensitively). Services files excluded; per branch the newest
    file published on or before the wanted date wins.
  - **Schema**: the NN schema shared with Ljekarne Srce / Ljekarna Čakovec /
    Istarske ljekarne (`naziv;sifra;marka;neto_kolicina;jedinica_mjere;
    maloprodajna_cijena;poseban_oblik_prodaje;cijena_za_jedinicu_mjere;
    barkod;ean_barkod;bazna_cijena`), `;`-delimited. `bazna_cijena` is the
    NN 132/2026 anchor price; `ANCHOR_PRICE_DATE` stays None (no reference
    date published). No availability column.
  - **Barcode preference** (#448 guide): `ean_barkod` when a valid GTIN,
    else `barkod` when valid, else empty → base synthesizes `lepes:<sifra>`
    via `USE_CHAIN_ID_FOR_INVALID_GTIN` (#416 mechanism). Unlike Istarske
    ljekarne, an invalid `ean_barkod` falls through to `barkod`.
  - **Robots.txt** (RFC 9309): checked per host before any fetch
    (`fetch_polite`); disallowed → `CrawlerBlocked`; 404 robots.txt =
    "no rules" (allow all); 403/429/5xx/network errors fail closed;
    fetched once per host. `REQUEST_DELAY = 2.0` (base throttle).
  - **Incomplete chain** (cakovec pattern): index failure, missing
    branch file, or malformed branch file → `self.blocked = True` +
    `CrawlerBlocked`.
  - **Stores**: one per physical location found, keyed by
    `<branch-id>-<location token>` (the branch id plus the location token,
    so two locations sharing one branch id stay distinct — PR #467 review
    S2-1, see `evidence/lepes-448/fix-report.md`); addresses/coordinates
    deferred to `enrichment/stores.csv`
    via `get_mapped_store` (append deferred, see below); `lat`/`lon` stay
    None — census coordinates are blank and town centroids are never
    fabricated (issue #93). Per-price provenance (#581): `source_file`,
    `source_url`, `published_date` from the file name, never guessed.
- Registration (additive, one entry each): `crawler/crawl.py` (import +
  `CRAWLERS`), `crawler/cli/daily.py` (`EXPECTED["lepes"] = (2, 2, 2)`,
  lower bounds — see below), `service/chain_names.py`
  (`"Ljekarne LEPEŠ"`), `service/chain_categories.py` (`pharmacy`).

## Census facts used (binding, from the #448 ENRICHED guide)

- Census 2026-12-11 records 3 Ljekarne LEPEŠ rows at 2 addresses:
  Trg S. Tuđmana 4, 49214 Veliko Trgovišće (HQ row + dispensing-unit row at
  the same address) and Gajeva 4, 49215 Tuhelj. Only **2 verified
  dispensing locations**; the duplicate HQ record is excluded. The census
  count of 3 is not a download target.
- Census coordinates are blank — never fabricate.

## Fixture (real data, never invented)

- `evidence/lepes/sample.csv` — byte-exact copy of the census sample
  (`~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/verify/samples/
  ljekarne-lepes.hr.txt`) minus the census tool's two `#` provenance lines:
  header + 2 complete rows + the truncated partial row the 2 KB range
  fetch left, CRLF endings preserved. The rig cannot resolve
  ljekarne-lepes.hr (no DNS), so the census sample is the only real
  artifact; the truncated row carries no price and is rejected during
  parsing (test asserts it never becomes a product). No prices, EANs or
  dates were invented anywhere.
- Tests mock at the adapter's `fetch_text` boundary (test_cakovec /
  test_istarske pattern); no test touches the network.

## Red → green evidence

- RED: `evidence/lepes-448/red.log` — HEAD 5127d8f (adapter did not
  exist): `ModuleNotFoundError: No module named 'crawler.store.lepes'`,
  1 collection error.
- GREEN: `evidence/lepes-448/green.log` — HEAD 5127d8f (pre-commit; the
  commit SHA follows below):
  - `uv run pytest tests/test_lepes.py -v` → **27 passed**
  - `uv run ruff check` → All checks passed
  - `uv run ruff format --check` → 406 files already formatted
  - `uv run ty check` → All checks passed
  - `uv run pytest -q` (full suite) → **1 failed, 2904 passed, 470 skipped**
    — the single failure is the pre-existing
    `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
    (#413/#427), the expected baseline profile. No other failure.

## Expected counts honesty (`daily.py`)

`EXPECTED["lepes"] = (2, 2, 2)` — 2 stores = the verified dispensing
locations; product/price counts are lower bounds from the census sample
(2 rows × the truncated fetch) because the rig cannot reach the live site.
Hand-update after the first full run establishes a baseline (#23, #643
pattern), exactly as the cakovec/istarske entries document.

## Shared-file collision note

`crawler/crawl.py`, `crawler/cli/daily.py`, `service/chain_names.py` and
`service/chain_categories.py` are edited concurrently by parallel lanes
(#429/#445/#449). All four edits here are strictly additive single-line
insertions next to existing entries (no reordering, no reformat), so
merge conflicts should be trivial; the orchestrator resolves them.

## Deferred (not owned this lane)

- ~~`enrichment/stores.csv` append (guide's :2665) + geocoding of the two
  dispensing locations~~ — **done 2026-12-13** (see continuation below);
  the first staging load with measured EXPECTED counts remains deferred to
  #464. The adapter reads the map via `get_mapped_store` and warns (never
  crashes) on unknown branch ids, so the chain works without the append.
- Census download target (census count 3 is not a download target).

## Blockers

None. The rig cannot resolve ljekarne-lepes.hr (no DNS), so all network
paths are mocked and the live-site validation is deferred to the first
real run; that is a rig limitation, not an adapter blocker.

## PR status

**Held.** `gh pr list --state open` at finish time shows 7 open PRs
(#462 lane/vzz-431, #461 lane/skupnjak-445, #426 cat8-410, #422, #414,
#412, #394) — none of them this lane's. The team cap is 2 open PRs, so
`lane/lepes-448` is pushed to `gh` (de8339b) and the PR is held for a
team slot; `~/bin/lane-done` was not run (cap ≥ 2 non-mine PRs open).

## Continuation 2026-12-13 (lane re-admitted; PR #467 merged as c0a70e60)

Issue #448's design-question thread left two confirmed findings open after
the #467 merge; the lane was re-admitted (LANE-CLAIM 2026-12-13 09:21) to
close them plus the guide's stores.csv append:

1. **robots.txt fail-open on 401/403** (filed as **#571**): `_load_robots`
   treated every 4xx except 429 as "no rules", so a 401/403 delivered as
   `httpx.HTTPStatusError` slipped through as allow-all. Fixed: only a 404
   robots.txt is RFC 9309 "no rules"; every other status raises
   `CrawlerBlocked`. RED pins `test_robots_401_as_httpstatuserror_fails_closed`
   / `test_robots_403_as_httpstatuserror_fails_closed` (commit 0f6b2871,
   3 failed against merged main), fix in commit a2cfccd1.
2. **`enrichment/stores.csv` append** (#464 deferred AC, LEPEŠ item): rows
   10699–10700, one per verified physical location under branch id
   70300524887:
   - `70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-TRG-S-I-F-TUĐMANA-4_100`
     — Trg S.Tuđmana 4, 49214 Veliko Trgovišće (HZZO register + census),
     street-level point 46.0024981 / 15.8447028: the square is OSM
     "Trg Stjepana i Franje Tuđmana" (the HZZO name "Trg S.Tuđmana" spelled
     out); self-hosted Nominatim (127.0.0.1:8220) and public Nominatim
     return the identical point. Geo quality "street", not an exact
     house-number pin.
   - `70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101`
     — Gajeva 4, 49215 Tuhelj (HZZO register). OSM publishes no "Gajeva"
     street in Tuhelj (measured 2026-12-13: self-hosted and public
     Nominatim both empty for the street and the house point), so lat/lon
     stay blank per issue #93 — a coordinate is never invented, and no town
     centroid is used.
   Pin: `test_stores_csv_maps_both_verified_locations`; the iter_stores
   provenance test's blank-coordinate assertion updated accordingly.
3. **green.log regenerated** from a real green full-suite run on the new
   head (the previous recording carried the stale/flaky
   `test_towns_117_fix` failure; that test passes on the current main —
   re-measured 2026-12-13).

Proving command (guide's, run in this repo):
`uv run --frozen pytest tests/test_lepes.py tests/test_pharmacy_barcodes_416.py -q`
→ **36 passed**. Full suite → see `evidence/lepes-448/green.log`.

PR: standalone `Fixes #571`, Refs #464 and #448.