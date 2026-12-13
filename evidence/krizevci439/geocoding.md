# Krizevci #439 — geocoding evidence for the stores.csv branch rows

Date: 2026-12-13. Sources: census `pharmacies-20261211/pharmacies.csv`
(hzzo2023;osm), OSM Nominatim. The seven census records for OIB 50560357007
include HQ + ŠAMUGA at the same 001 address; the three physical branches map
1:1 to the adapter store tokens 001/002/003 (never duplicate prices).

## Rows appended to enrichment/stores.csv (ids 10701–10703; gh/main max was 10700, open PR #570 holds 10694–10698)

| id | chain | code | address | town | postcode | lat | lon | source |
|---|---|---|---|---|---|---|---|---|
| 10701 | krizevci | 001 | P. Zrinskog 1 | Križevci | 48260 | 46.0220970 | 16.5466360 | Nominatim, re-verified 2026-12-13 |
| 10702 | krizevci | 002 | I. Z. Dijankovečkog 2 | Križevci | 48260 | 46.025795 | 16.545684 | census, OSM node n448144527 |
| 10703 | krizevci | 003 | Trg K. Lukaša 3 | Sveti Ivan Žabno | 48214 | 45.945362 | 16.605370 | census, OSM node n12863473544 |

## Per-store evidence

### 001 — P. Zrinskog 1, 48260 Križevci
- Census has NO coords for this address. Nominatim search
  "Ulica Petra Zrinskog 1, 48260 Križevci" returns the pharmacy node itself:
  osm node 448144525, `amenity=pharmacy`, name "Ljekarna Križevci",
  display_name "Ljekarna Križevci, 1, Ulica Petra Zrinskog, Trstenik,
  Gradska četvrt Donji grad, Križevci, ..., 48260, Hrvatska".
- Re-queried live 2026-12-13 (lane run): same node, lat 46.0220970,
  lon 16.5466360. Matches the guide's verified value (guide: verified
  2026-12-13 via Nominatim, node name "Ljekarna Križevci, 1, Ulica Petra
  Zrinskog").

### 002 — I. Z. Dijankovečkog 2, 48260 Križevci
- Census record: "I. Z. Dijankovečkog 2, 48260 Križevci",
  46.025795 / 16.545684, OSM node n448144527 (hzzo2023;osm).

### 003 — Trg K. Lukaša 3, 48214 Sveti Ivan Žabno
- Census record: "Trg K. Lukaša 3, 48214 Sveti Ivan Žabno",
  45.945362 / 16.605370, OSM node n12863473544 (hzzo2023;osm).

## Verification after append

`get_mapped_store` (base.py:1080) resolves all three tokens from the
appended rows with the coordinates above (ran in the proving venv,
2026-12-13):

```
001 P. Zrinskog 1 Križevci 48260 46.022097 16.546636 pharmacy
002 I. Z. Dijankovečkog 2 Križevci 48260 46.025795 16.545684 pharmacy
003 Trg K. Lukaša 3 Sveti Ivan Žabno 48214 45.945362 16.60537 pharmacy
```

No id collisions: 10701–10703 continue after gh/main max 10700; open PR
#570's 10694–10698 range untouched.
