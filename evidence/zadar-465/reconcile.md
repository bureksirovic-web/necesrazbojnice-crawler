# #465 Ljekarna Zadar — reconciliation of issue AC (lane qwen-crawler-465)

Inputs: captured index page `evidence/zadar-433/cjenik-live.html` (capture of
https://ljekarna-zadar.hr/cjenik/, 2026-12-12, per evidence/zadar-433), census
`/home/tomi/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/pharmacies.csv`
rows 844–851 and 1449–1450, geocoding evidence in this directory.

## Page publishes nine feeds — nine store rows, no tenth

The captured index page's table (`table.lj-cjenik-tablica`) carries exactly
nine branch rows, each with a CSV feed link `/cjenik/feed/proizvodi-<code>-latest.csv`
(the same nine files are captured in evidence/zadar-433/):

| code | branch (page name) | address as published | feeds captured |
|------|--------------------|----------------------|----------------|
| 019 | Ljekarna Centar | Jurja Barakovića 2, Zadar | proizvodi-019-latest.csv |
| 027 | Ljekarna Donat | Braće Vranjanina 14, Zadar | proizvodi-027-latest.csv |
| 035 | Ljekarna Jadran | Put Murvice 2, Zadar | proizvodi-035-latest.csv |
| 051 | Ljekarna Varoš | Borelli 1, Zadar | proizvodi-051-latest.csv |
| 060 | Ljekarna Preko | Ive Mašine 4, Preko | proizvodi-060-latest.csv |
| 078 | Ljekarna Bokanjac | Put vrela 2, Zadar | proizvodi-078-latest.csv |
| 094 | Ljekarna Dr. E. Andrović | Put Petrića 34, Zadar | proizvodi-094-latest.csv |
| 011 | Brodska ljekarna 1 | Jurja Barakovića 2, Zadar | proizvodi-011-latest.csv |
| 021 | Brodska ljekarna 2 | Jurja Barakovića 2, Zadar | proizvodi-021-latest.csv |

enrichment/stores.csv carries exactly these nine rows (ids 10718–10726,
chain_code=zadar, type=pharmacy, codes as published strings with leading
zeros, phone blank). No tenth store is added.

## 011 and 021 are the two Brodska mobile-pharmacy lists

The page publishes "Brodska ljekarna 1" (011) and "Brodska ljekarna 2" (021)
as feed-only mobile-pharmacy lists at the Centar address Jurja Barakovića 2,
Zadar — the same street address as Ljekarna Centar (019). They are page-side
feed identities, not separate census branches: the census address block
(rows 844–851) carries no Brodska rows, and the census OSM "Varos" point
(n1406337356, row 1449) belongs to branch 051/Borelli 1 (see next section),
not to 011. Census-vs-page mismatch, stated as such: raw census row 1449
does carry `price_list_url` =
`https://ljekarna-zadar.hr/cjenik/feed/proizvodi-011-latest.csv`, i.e. the
census tagged the 011 feed URL onto the "Varos"/051 row; that URL binding
does not make row 1449 a Brodska branch, and the page's 011/021 remain
distinct feed-only lists sharing the Centar address. Because the mobile
lists share the Centar address and no house-level Nominatim hit exists for
"Jurja Barakovića 2" (client returned None — see geocode-decisions.md),
011 and 021 carry blank lat/lon by design (#93: never invented); they must
not copy Centar/019's point, and 019 itself is blank too.

## Census OSM "Varos" n1406337356 is 051 (Borelli 1), not Centar and not 011

Census row 1449: name "Varos", OSM node n1406337356, 44.113535, 15.226690,
carrying the 011 feed's price_list_url (the census-vs-page mismatch above).
The page's Ljekarna Varoš is 051 at Borelli 1, Zadar;
the census address block (rows 844–851) lists "Borelli 1" (row 848) under the
chain, and the live Nominatim hit for "Borelli 1" is "1, Ulica Plemića
Borelli, ... Zadar" (44.1135752, 15.2266697) — the same street as the census
"Varos" point. So the census "Varos" OSM point belongs to branch 051
(Borelli 1) — not to Centar and not to the 011 Brodska list. Centar's own
census OSM point is row 1450:
"Centar", n1406364007, 44.114257, 15.228068, linked to ljekarna-zadar.hr.
Both census points are cross-checks only; neither is written into the CSV
(the Nominatim hits for Borelli 1 and Put Murvice 2 are street-quality, not
exact — acceptance rule in geocode-decisions.md).

## Census-only sjedište Don Ive Prodana 3 gets no store row

Census row 844: "Ljekarna Zadar", role "sjedište" (registered seat),
"Don Ive Prodana 3", 23000 Zadar, source hzzo2023, no coordinates, no OSM
node. The captured index page publishes no feed and no branch row for this
address (the nine rows above are the complete table), so per the AC — one
store row per published branch feed — the sjedište gets no store row. It is
a registry address, not a price-list branch.

## Cross-checks recorded, not accepted

- 027 Donat: census OSM n4988235733, 44.114835, 15.225973 (row 846,
  "Braće Vranjanina bb" — census street has no house number; the page says
  14). Nominatim returned None for "Braće Vranjanina 14". Blank stands.
- 035 Jadran: census OSM n11265527822, 44.108822, 15.238834 (row 849)
  matches the street-quality Nominatim hit 44.1088216, 15.2388337. Blank
  stands (not exact).
- 060 Preko: census OSM n11212819792, 44.079597, 15.187480, "Preko bb"
  (row 850) — town-level; page address Ive Mašine 4, zipcode 23273 per the
  census row. Nominatim returned None. Blank stands.
- 078 Bokanjac, 094 Andrović: street-quality Nominatim hits only
  (geocode-decisions.md). Blank stands.

Zipcodes: 23000 for all Zadar branches; 23273 for 060 Preko (census row 850
carries 23273 for Preko; the page publishes no postcode).
