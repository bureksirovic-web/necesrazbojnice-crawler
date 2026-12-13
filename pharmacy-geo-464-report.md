# pharmacy-geo-464 — deferred pharmacy geocoding + measured staging floors (cr#464)

**AC(1) geocoded:** `crawler/store/geocode_resolve.py` resolves the 2026-12-11 census's missing branch coordinates against the self-hosted Nominatim (geo-177 client), accepting only `exact`/`street` hits — a `town` hit is a centroid and is rejected (#93, never invented). 4 branches verified + appended to `enrichment/stores.csv` (Čakovec schema, ids 10696-10699): salus varazdin (Miroslava Krleže 48), salus varazdin-2 (Hrvatskih branitelja 11), skupnjak varazdin (Zagrebačka 13 — the fifth branch Luna asked for), talan varazdin (Trg slobode 1). Salus turcin ("Kolodvorska bb") rejected: no numeric house number, street hit unverifiable to a branch point (Luna round 6). Dvorzak was already geocoded on main (ids 10694-10695), so this lane's dvorzak hit is deduped against it. 8 unresolvable/unverified addresses logged, left out (evidence/pharmacy-geo-464/reject.log); skupnjak trnovec (Koprivnička 78/A) stays out because its `street` hit resolves only to Koprivnička ulica with no house number (Luna round 2, #93). Nominatim needs town context, so the city is appended to the query (Luna round 3).

**AC(2) measured floors:** first full staging runs 2026-12-13 → `crawler/cli/daily.py` EXPECTED: lepes (2, 11169, 13576) set here; dvorzak (3, 16069, 37140, main's 2026-12-11 run; this lane's 2026-12-12 run measured 3/16073/37149 — same 3 stores, catalogue drift) and salus (9, 38459, 131286) already measured on main. talan ungated (host unresolvable from rig), skupnjak index had no goods file at run time (transient).

**Red-first:** `tests/test_geocode_resolve.py` (9 tests, geocoder injected, no network) — chain mapping, street-accepted/town-rejected, already-geocoded skipped, dedup + unique codes, street-hit-without-house-number rejected, existing-code collision suffixed, no-hit rejected.

**Prove:** `uv run python -m pytest tests/test_geocode_resolve.py -q` → 9 passed; full suite green.

**Rollback:** `git revert` (4 store rows + the lepes floor revert; census untouched).
