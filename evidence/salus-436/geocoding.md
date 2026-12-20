# Ljekarna Salus #436 — geocoding evidence for the stores.csv branch rows

Date: 2026-12-13 (lane salus-436). Sources: census
`pharmacies-20261211/pharmacies.csv` (hzzo2023;osm), the chain's own
index `https://ljekarnaonline.hr/cjenici-poslovnica/` (captured
2026-12-13, `index.html` in this directory), self-hosted Nominatim
(127.0.0.1:8220, crawler/store/geocoder_client.py) and public Nominatim
(polite cross-check, ≥1 s apart, descriptive UA — queries logged in
`geocoding-queries.txt`).

## Census ↔ branch mapping

The census recorded nine pharmacy rows on ljekarnaonline.hr. Two of them
are the same physical location (Miroslava Krleže 48, Varaždin appears as
both "sjedište/ustanova" and "ljekarnička jedinica/ustanova"), so the
eight unique physical branches map 1:1 to the adapter store tokens; one
row per physical branch, prices never duplicated. The chain's index
publishes nine goods files: the eight pharmacies plus the central
warehouse (token 999, "CENTRALNO SKLADIŠTE", Kolodvorska 1, Turčin),
which has no census row and therefore no stores.csv row (the krizevci
HQ pattern); it keeps the published file-name address and no coordinates
(#93).

## Rows appended to enrichment/stores.csv (ids 10704–10711)

gh/main max id was 10703 (krizevci, PR #601 merged 2026-12-13); this lane
takes 10704–10711 — no collisions.

| id | chain | code | address | town | postcode | lat | lon | source |
|---|---|---|---|---|---|---|---|---|
| 10704 | salus | 001 | Kolodvorska bb | Turčin | 42204 | (none) | (none) | census; OSM has no building |
| 10705 | salus | 002 | Trg hrvatskih branitelja 1 | Beretinec | 42201 | (none) | (none) | census; OSM publishes nothing |
| 10706 | salus | 003 | Miroslava Krleže 48 | Varaždin | 42000 | 46.296918 | 16.328197 | census (hzzo2023;osm;qwen-match) |
| 10707 | salus | 004 | Varaždinska 87 | Sračinec | 42209 | 46.327845 | 16.283556 | census, OSM node a1048914530 |
| 10708 | salus | 005 | Hrvatskih branitelja 11 | Varaždin | 42000 | 46.2983249 | 16.3283449 | Nominatim node 2701157458 |
| 10709 | salus | 006 | Mate Vlašića 26/47 | Poreč | 52440 | 45.230280 | 13.612349 | census, OSM node n9678049388 |
| 10710 | salus | 007 | Varaždinska 118 | Gornji Kućan | 42000 | 46.2800256 | 16.3754915 | Nominatim way 295988648 |
| 10711 | salus | 100 | Ulica grada Lipika | Gornji Kneginec | 42204 | 46.264146 | 16.379185 | census, OSM node n12565836045 |

## Per-store evidence

### 001 — Kolodvorska bb, 42204 Turčin
- Census: "Kolodvorska  bb", 42204 Turčin (hzzo2023, no coords).
- Publisher file name: KOLODVORSKA-1-42204-TURCIN (house number 1 vs
  census "bb"); census is the authority on the address, the publisher
  variant is recorded here only.
- Nominatim (self-hosted + public, 2026-12-13): "Kolodvorska ulica,
  Turčin" returns only road ways (453330736, 1353182404) — no building,
  no pharmacy node. Per the #464 exact-only branch-coord convention
  (round 8; the lepes Tuhelj precedent), lat/lon stay blank.

### 002 — Trg hrvatskih branitelja 1, 42201 Beretinec
- Census: "Trg hrvatskih branitelja 1", 42201 Beretinec (hzzo2023, no
  coords). Publisher file name agrees (TRG-HRVATSKIH-BRANITELJA-1).
- Nominatim (self-hosted + public): no result for the address, the town
  or "ljekarna Beretinec". OSM publishes nothing; lat/lon stay blank.

### 003 — Miroslava Krleže 48, 42000 Varaždin
- Census: 46.296918 / 16.328197 (hzzo2023;osm;qwen-match), OSM element
  n14315485038. Census coords used as published.

### 004 — Varaždinska 87, 42209 Sračinec
- Census: 46.327845 / 16.283556 (hzzo2023;osm), OSM node a1048914530.
  Census coords used as published.

### 005 — Hrvatskih branitelja 11, 42000 Varaždin (POS Varaždin)
- Census: no coords. Nominatim (self-hosted, 2026-12-13): node 2701157458,
  house-number level — "Aura, 11, Ulica hrvatskih branitelja, Jalkovečka,
  Grabanice, Centar, Varaždin, Grad Varaždin, Varaždinska županija",
  lat 46.2983249, lon 16.3283449. Exact (building-level) → used.

### 006 — Mate Vlašića 26/47, 52440 Poreč
- Census: 45.230280 / 13.612349 (hzzo2023;osm), OSM node n9678049388.
  Census coords used as published. Publisher file name: MATE-VLASICA-26-47.

### 007 — Varaždinska 118, 42000 Gornji Kućan
- Census: street "Gornji Kućan, Varaždinska  118", town Varaždin,
  settlement Gornji Kućan, no coords. Publisher file name:
  VARAZDINSKA-118-42000-KUCAN-GORNJI (settlement Gornji Kućan, postcode
  42000).
- Nominatim (self-hosted, 2026-12-13): way 295988648, building level —
  "118, Varaždinska ulica, Gornji Kućan, Grad Varaždin, Varaždinska
  županija, 42020", lat 46.2800256, lon 16.3754915. Exact → used. OSM
  postcode 42020 vs census/publisher 42000: census kept.

### 100 — Ulica grada Lipika, 42204 Gornji Kneginec (Salus pharma / SPECIJALIZIRANA TRG GREEN PARK)
- Census: "Ulica grada Lipika" (no house number), town Gornji Kneginec,
  coords 46.264146 / 16.379185 (osm, node n12565836045). Publisher file
  name: ULICA-GRADA-LIPIKA-10-42204-DONJI-KNEGINEC (house number 10,
  settlement Donji Kneginec).
- Luna PR #602 finding (round 2): the house number 10 was taken from the
  publisher while the census carries none, and the coords are the census
  location. Re-verified 2026-12-13 on public Nominatim: node n12565836045
  is the pharmacy itself — `amenity=pharmacy`, name "Salus pharma",
  display_name "Salus pharma, Ulica grada Lipika, Poduzetnička zona
  Kneginec-Jug, Donji Kneginec, Općina Gornji Kneginec, Varaždinska
  županija, 42204", lat 46.2641459, lon 16.3791847 — matching the census
  coords to 7 decimals. OSM carries NO house number on the node, and the
  existing "Ulica grada Lipika 10" point in stores.csv (zoocity 28,
  46.2642352/16.3761859) is ~250 m west of the pharmacy node, so the
  publisher's house number is not corroborated by OSM.
- Resolution: census address kept verbatim ("Ulica grada Lipika", no
  house number); census coords kept (they are the pharmacy node's own
  coords, verified live). The publisher variant (house 10, Donji
  Kneginec) is recorded here only.

## Verification after append

`get_mapped_store` (base.py:1080) resolves all eight tokens from the
appended rows with the coordinates above (ran in the repo venv,
2026-12-13); token 999 (warehouse) has no row and stays unmapped by
design.

No id collisions: 10704–10711 continue after gh/main max 10703
(krizevci, PR #601).