# #465 Zadar branch geocoding decisions (lane qwen-crawler-465)

Query: `crawler.store.geocoder_client.GeocoderClient().geocode(street, city)`
against loopback Nominatim `http://127.0.0.1:8220` (`/search`, `format=jsonv2`,
`limit=5`, UA `cjena-crawler/geocoder-177`), 2026-12-20, worktree
qwen-crawler-465 at revision 5c47f0befcaaf72295a530e43f84926fec4ad146.

Acceptance rule (issue #465 brief): accept ONLY `quality == "exact"` AND street
AND locality match AND house number matches as a token. Street/town/place
quality results, town centroids and census/OSM coordinates are cross-checks
only, never accepted coordinates. Raw Nominatim answers per code:
`evidence/zadar-465/nominatim-<code>.json`.

| code | query (street, city) | client result | quality | accepted | reason |
|------|----------------------|---------------|---------|----------|--------|
| 011 | Jurja Barakovića 2, Zadar | None | — | no | 5 raw candidates, all wrong locality (Rab building, Zagreb shop, Vrsi/Šibenik roads): none matches the Zadar locality, none exact; intentional mobile-list blank (#93) |
| 019 | Jurja Barakovića 2, Zadar | None | — | no | 5 raw candidates, all wrong locality (Rab building, Zagreb shop, Vrsi/Šibenik roads): none matches the Zadar locality, none exact |
| 021 | Jurja Barakovića 2, Zadar | None | — | no | 5 raw candidates, all wrong locality (Rab building, Zagreb shop, Vrsi/Šibenik roads): none matches the Zadar locality, none exact; intentional mobile-list blank (#93) |
| 027 | Braće Vranjanina 14, Zadar | None | — | no | raw answer empty: 0 candidates returned |
| 035 | Put Murvice 2, Zadar | 44.1088216, 15.2388337 "Ljekarna Zadar, 2, Put Murvice, ... Zadar" | street | no | street quality, not exact; census OSM n11265527822 (44.108822, 15.238834) cross-checks the same point but is not an accepted coordinate |
| 051 | Borelli 1, Zadar | 44.1135752, 15.2266697 "1, Ulica Plemića Borelli, ... Zadar" | street | no | street quality (addresstype place/rank 30), not exact; census OSM "Varos" n1406337356 (44.113535, 15.226690) cross-checks the same street, not accepted |
| 060 | Ive Mašine 4, Preko | None | — | no | 2 raw candidates, both "Ive Mašine" road hits in Zadar (Crvene kuće), not Preko: no Preko-locality candidate, none exact |
| 078 | Put vrela 2, Zadar | 44.1445454, 15.2439453 "Put Vrela 2, Put Vrela, ... Bokanjac, Zadar" | street | no | street quality, not exact |
| 094 | Put Petrića 34, Zadar | 44.1288062, 15.2309211 "34 B, Put Petrića, Petrići, ... Zadar" | street | no | street quality, not exact |

Outcome: all nine rows carry blank lat/lon (#93: never invented). The lead's
probe at this revision found None or street results; this run reproduces that
exactly — no genuinely exact (house-level, addresstype=house) hit was obtained
for any of the nine addresses. 011 and 021 never copy Centar/019's point
(019 itself has no point either).
