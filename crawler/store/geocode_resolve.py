"""cr#464: resolve the missing pharmacy-branch coordinates for the five census
chains whose adapters merged with geocoding deferred (#445 Skupnjak, #449 Talan,
#448 LEPEŠ, #443 DVORŽAK, #436 Salus).

The 2026-12-11 census (pharmacies-20261211/pharmacies.csv) carries lat/lon for
only some records. Issue #93: a coordinate is never invented and a town centroid
is never used as a branch coordinate. So each branch is resolved against the
self-hosted Nominatim (crawler.store.geocoder_client, geo-177) by its published
address; only an ``exact`` or ``street`` hit is accepted — a ``town``-quality hit
is a centroid and is rejected (logged, left out). Every accepted row records its
geocode source and quality in the sidecar the lane writes next to stores.csv.

The resolver is pure given a geocoder: ``resolve_branches`` takes census rows and
a ``geocode(address, city) -> GeoResult | None`` callable, so tests inject a
fake and never touch the network (the geo-177 mock pattern).
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Iterable

if TYPE_CHECKING:
    from crawler.store.geocoder_client import GeoResult

# owner/name substring -> chain_code, in the census's own vocabulary.
CHAIN_BY_CENSUS_NAME = {
    "salus": "salus",
    "talan": "talan",
    "lepeš": "lepes",
    "lepes": "lepes",
    "dvoržak": "dvorzak",
    "dvorzak": "dvorzak",
    "skupnjak": "skupnjak",
}

# Only these Nominatim qualities are branch coordinates, not town centroids (#93).
ACCEPTED_QUALITIES = ("exact", "street")


@dataclass(frozen=True)
class ResolvedBranch:
    chain_code: str
    code: str
    address: str
    city: str
    zipcode: str
    lat: float
    lon: float
    source: str  # geocoder quality that produced the hit: exact|street
    display_name: str


def _slug(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[ž]", "z", value)
    value = re.sub(r"[šćč]", lambda m: {"š": "s", "ć": "c", "č": "c"}[m.group()], value)
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-")


def _house_number(address: str) -> str | None:
    """The house-number token of an address ("Koprivnička 78/A" -> "78/A",
    "Gandhijeva 1-3" -> "1-3")."""
    m = re.search(r"\b(\d+(?:[./-]\d+)?[A-Z]?)\b", address)
    return m.group(1) if m else None


def _leading_house_number(display: str) -> str | None:
    """The house-number token a Nominatim display_name leads with ("13,
    Zagrebačka ulica, ..." -> "13")."""
    m = re.match(r"\s*(\d+(?:[./-]\d+)?[A-Z]?)\b", display)
    return m.group(1) if m else None


def _fold(value: str) -> str:
    return (
        value.casefold()
        .replace("ž", "z")
        .replace("š", "s")
        .replace("ć", "c")
        .replace("č", "c")
    )


def _street_token(address: str) -> str | None:
    """The street name of an address: the part after the last comma, minus the
    house number ("Gornji Kućan, Varaždinska 118" -> "Varaždinska")."""
    tail = address.rsplit(",", 1)[-1]
    tokens = [t for t in tail.split() if not re.fullmatch(r"[\d/]+[A-Za-z]?", t)]
    return tokens[0] if tokens else None


def chain_code_for(name: str, owner: str) -> str | None:
    """Map a census row's name/owner onto a chain_code, or None if not one of
    the five deferred chains."""
    blob = f"{name} {owner}".lower()
    for needle, code in CHAIN_BY_CENSUS_NAME.items():
        if needle in blob:
            return code
    return None


def resolve_branches(
    census_rows: Iterable[dict],
    geocode: Callable[[str, str | None], GeoResult | None],
    used_pairs: set[tuple[str, str]] | None = None,
) -> tuple[list[ResolvedBranch], list[dict]]:
    """Resolve census rows to geocoded branches.

    Returns (accepted, rejected). ``geocode(address, city)`` returns a GeoResult
    (``.lat``, ``.lon``, ``.quality``, ``.display_name``) or None. A row is
    accepted only when it has no coordinates yet, geocodes to an exact/street
    hit, and is not a duplicate of an already-accepted (chain, address). Codes
    are town slugs, de-duplicated with a -2/-3 suffix inside a chain (the
    Čakovec precedent), so (chain_code, code) stays unique.
    """
    accepted: list[ResolvedBranch] = []
    rejected: list[dict] = []
    seen_addresses: set[tuple[str, str]] = set()
    code_counters: dict[tuple[str, str], int] = {}

    for row in census_rows:
        chain = chain_code_for(row.get("name", ""), row.get("owner", ""))
        if chain is None:
            continue
        if (row.get("lat") or "").strip() and (row.get("lon") or "").strip():
            continue  # already has coordinates
        address = (row.get("address") or "").strip().strip('"')
        # collapse runs of whitespace (the census has "Gornji Kućan, Varaždinska  118")
        address = re.sub(r"\s+", " ", address).strip()
        city = (row.get("town") or row.get("place") or "").strip()
        if not address:
            rejected.append(
                {"chain": chain, "address": address, "reason": "no-address"}
            )
            continue
        key = (chain, address.lower())
        if key in seen_addresses:
            continue  # the census repeats sjedište/jedinica rows for one branch
        # Nominatim cannot place a bare street+number without town context
        # ("Zagrebačka 13" alone -> no candidate); append the city to the query.
        query = f"{address}, {city}" if city else address
        result = geocode(query, None)
        if result is None:
            rejected.append({"chain": chain, "address": address, "reason": "no-hit"})
            continue
        quality = getattr(result, "quality", None)
        if quality not in ACCEPTED_QUALITIES:
            rejected.append(
                {
                    "chain": chain,
                    "address": address,
                    "reason": f"centroid-quality:{quality}",
                }
            )
            continue
        house = _house_number(address)
        display = getattr(result, "display_name", "") or ""
        street = _street_token(address)
        display_folded = _fold(display)
        street_ok = (not street) or (_fold(street) in display_folded)
        city_ok = (not city) or (_fold(city) in display_folded)
        if quality == "street":
            # Luna round 6: a "bb" address (no numeric house number) geocodes to
            # the street with no way to verify WHICH branch point.
            if not house:
                rejected.append(
                    {
                        "chain": chain,
                        "address": address,
                        "reason": "street-hit-no-house-number-address",
                    }
                )
                continue
            # Luna round 7: compare house-number TOKENS, not substrings — "1-3"
            # must not validate a hit whose leading number is "1". Nominatim
            # leads street hits with the house number; accept the token when the
            # leading number equals the requested one or the requested number is
            # a component of the leading range.
            lead = _leading_house_number(display)
            if not (
                lead is not None
                and (
                    lead == house or house in [p for p in re.split(r"[./-]", lead) if p]
                )
            ):
                rejected.append(
                    {
                        "chain": chain,
                        "address": address,
                        "reason": f"street-hit-housenumber-mismatch:{house}:{lead}",
                    }
                )
                continue
            # Luna round 5: the number can belong to a different street/locality.
            if not street_ok:
                rejected.append(
                    {
                        "chain": chain,
                        "address": address,
                        "reason": f"street-mismatch:{street}",
                    }
                )
                continue
            if not city_ok:
                rejected.append(
                    {
                        "chain": chain,
                        "address": address,
                        "reason": f"city-mismatch:{city}",
                    }
                )
                continue
            # Luna round 8: a street-level hit does not establish the branch's
            # exact position; only a house/building-level (exact) hit does.
            rejected.append(
                {
                    "chain": chain,
                    "address": address,
                    "reason": "street-quality-not-branch-exact",
                }
            )
            continue
        # quality == "exact" (Nominatim house/building): verify street + city.
        if not street_ok:
            rejected.append(
                {
                    "chain": chain,
                    "address": address,
                    "reason": f"street-mismatch:{street}",
                }
            )
            continue
        if not city_ok:
            rejected.append(
                {"chain": chain, "address": address, "reason": f"city-mismatch:{city}"}
            )
            continue
        seen_addresses.add(key)
        base = _slug(city) or _slug(address) or chain
        # Pick a code that is unique within the chain AND does not collide with
        # an existing (chain_code, code) pair in stores.csv (Luna round 1 on
        # PR #570: the old ``used_codes`` was dead code). Suffix -2/-3/... until
        # free; the counter only moves for this chain+base.
        n = code_counters.get((chain, base), 0)
        while True:
            n += 1
            code = base if n == 1 else f"{base}-{n}"
            if used_pairs is None or (chain, code) not in used_pairs:
                break
        code_counters[(chain, base)] = n
        if used_pairs is not None:
            used_pairs.add((chain, code))
        accepted.append(
            ResolvedBranch(
                chain_code=chain,
                code=code,
                address=address,
                city=city,
                zipcode=(row.get("postcode") or "").strip(),
                lat=float(result.lat),
                lon=float(result.lon),
                source=quality,
                display_name=getattr(result, "display_name", ""),
            )
        )
    return accepted, rejected


def load_census(path: str) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def main(argv: list[str]) -> int:
    import json
    import sys

    from crawler.store.geocoder_client import geocode

    census_path = (
        argv[1]
        if len(argv) > 1
        else (
            "/home/tomi/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/pharmacies.csv"
        )
    )
    sidecar = argv[2] if len(argv) > 2 else "/tmp/geocode-464-sidecar.json"
    stores_path = (
        argv[3]
        if len(argv) > 3
        else (
            "/home/tomi/worktrees/necesrazbojnice-crawler/pharmacy-geo-464/enrichment/stores.csv"
        )
    )
    used_pairs: set[tuple[str, str]] = set()
    try:
        with open(stores_path, newline="", encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                used_pairs.add((r.get("chain_code", ""), r.get("code", "")))
    except FileNotFoundError:
        pass
    accepted, rejected = resolve_branches(load_census(census_path), geocode, used_pairs)
    # stores.csv columns: id,chain_code,code,type,address,city,zipcode,lat,lon,phone
    # (id assigned by the caller; phone empty — the census carries no branch phone).
    for b in accepted:
        print(
            f",{b.chain_code},{b.code},pharmacy,{b.address},{b.city},{b.zipcode},"
            f"{b.lat},{b.lon},"
        )
    with open(sidecar, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "accepted": [b.__dict__ for b in accepted],
                "rejected": rejected,
            },
            fh,
            ensure_ascii=False,
            indent=1,
        )
    print(
        f"# {len(accepted)} accepted, {len(rejected)} rejected -> {sidecar}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(main(sys.argv))
