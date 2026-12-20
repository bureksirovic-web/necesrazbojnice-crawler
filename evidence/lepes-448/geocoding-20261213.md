# Ljekarne LEPEŠ (#448/#571/#464) — branch geocoding evidence, 2026-12-13

Addresses (authoritative, register-verified): HZZO register
(`~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/registers/hzzo.csv`)
and the 2026-12-11 pharmacy census agree:

- Ljekarne LEPEŠ, Trg S.Tuđmana 4, 49214 Veliko Trgovišće (sjedište + ljekarnička jedinica)
- Ljekarne LEPEŠ, Gajeva 4, 49215 Tuhelj (ljekarnička jedinica)

## Veliko Trgovišće — Trg S.Tuđmana 4 → 46.0024981 / 15.8447028

- OSM street name for the square: "Trg Stjepana i Franje Tuđmana" (HZZO's
  "Trg S.Tuđmana" is the abbreviation). Public Nominatim reverse at the
  village point returns exactly this road.
- Public Nominatim, query "Trg Stjepana i Franje Tuđmana 4, Veliko Trgovišće"
  → highway/secondary point 46.0024981 / 15.8447028.
- Self-hosted Nominatim (127.0.0.1:8220, repo geocoder_client) → identical
  point for the same query.
- Quality: street-level (geo quality "street"), not an exact house-number
  pin. Not a town centroid: the point sits on the named square itself.
- stores.csv row 10699 carries it.

## Tuhelj — Gajeva 4 → lat/lon BLANK (measured, not assumed)

- Self-hosted Nominatim: "Gajeva 4 Tuhelj", "Gajeva, Tuhelj", "Gajeva
  Tuheljske Toplice", structured street=Gajeva city=Tuhelj → all empty.
- Public Nominatim: same queries → all empty. OSM publishes no "Gajeva"
  street in Tuhelj/Tuheljske Toplice (the village itself exists: boundary
  46.0792154/15.7443727).
- Issue #93: a coordinate is never invented; town centroids banned. The
  address is register-verified, so the row ships with address/city/zipcode
  and blank lat/lon; the backfill can fill it when OSM gains the street.
- stores.csv row 10700.

## Store ids

The adapter keys stores by `<branch-id>-<location token>` (PR #467 S2-1);
the census/HZZO location mapping:

- `70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101`
  → Gajeva 4, Tuhelj (the file token names the Tuhelj/Toplice dispensing unit)
- `70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-TRG-S-I-F-TUĐMANA-4_100`
  → Trg S.Tuđmana 4, Veliko Trgovišće (file token spells the square name)

## robots.txt fail-closed fix (#571)

RED (`evidence/lepes-448/red-round2.log`, adapter+stores.csv at merged main
gh/main): 4 failed — `test_robots_401_as_httpstatuserror_fails_closed`,
`test_robots_403_as_httpstatuserror_fails_closed`,
`test_stores_csv_maps_both_verified_locations`,
`test_iter_stores_yields_one_store_per_location_with_provenance`.
GREEN after a2cfccd1: `uv run --frozen pytest tests/test_lepes.py
tests/test_pharmacy_barcodes_416.py -q` → 36 passed (guide's proving
command).