"""cr#464: geocode_resolve turns census rows into verified branch coordinates.
The geocoder is injected (geo-177 mock pattern), so no network here.
"""

from crawler.store.geocode_resolve import (
    chain_code_for,
    resolve_branches,
)


class FakeGeo:
    """Stands in for geocoder_client.geocode; keyed by (address, city)."""

    def __init__(self, hits):
        self.hits = hits
        self.calls = []

    def __call__(self, address, city):
        self.calls.append((address, city))
        return self.hits.get((address, city))


class Hit:
    def __init__(self, lat, lon, quality, display_name="x"):
        self.lat = lat
        self.lon = lon
        self.quality = quality
        self.display_name = display_name


def _row(name="", owner="", address="", town="", postcode="", lat="", lon=""):
    return {
        "name": name,
        "owner": owner,
        "address": address,
        "town": town,
        "place": town,
        "postcode": postcode,
        "lat": lat,
        "lon": lon,
    }


def test_chain_code_mapping():
    assert chain_code_for("Ljekarna Salus", "Salus") == "salus"
    assert chain_code_for("", "Ljekarne Talan") == "talan"
    assert chain_code_for("", "Ljekarne LEPEŠ") == "lepes"
    assert chain_code_for("", 'Ljekarne "DVORŽAK"') == "dvorzak"
    assert chain_code_for("Ljekarna Avicenna", "Ljekarne Skupnjak") == "skupnjak"
    assert chain_code_for("Konzum", "Konzum") is None


def test_street_hit_rejected_town_centroid_rejected():
    hits = {
        ("Trg slobode 1, Varaždin", None): Hit(
            46.30, 16.33, "street", "1, Trg slobode, Varaždin"
        ),
        ("Gajeva 4, Tuhelj", None): Hit(46.05, 15.90, "town"),  # centroid -> reject
    }
    geo = FakeGeo(hits)
    rows = [
        _row(
            owner="Ljekarne Talan",
            address="Trg slobode 1",
            town="Varaždin",
            postcode="42000",
        ),
        _row(
            owner="Ljekarne LEPEŠ", address="Gajeva 4", town="Tuhelj", postcode="49215"
        ),
    ]
    accepted, rejected = resolve_branches(rows, geo)
    assert accepted == []
    reasons = {r["reason"].split(":")[0] for r in rejected}
    assert reasons == {"street-quality-not-branch-exact", "centroid-quality"}


def test_already_geocoded_rows_skipped():
    geo = FakeGeo({("X 1, Zagreb", None): Hit(45.8, 16.0, "exact")})
    rows = [
        _row(
            owner="Ljekarne Talan",
            address="X 1",
            town="Zagreb",
            lat="45.79",
            lon="16.01",
        )
    ]
    accepted, rejected = resolve_branches(rows, geo)
    assert accepted == [] and rejected == [] and geo.calls == []


def test_duplicate_address_deduped_and_codes_unique():
    hits = {
        ("Zagrebačka 13, Varaždin", None): Hit(
            46.29, 16.34, "exact", "13, Zagrebačka ulica, Varaždin"
        )
    }
    geo = FakeGeo(hits)
    rows = [
        _row(
            name="Ljekarna Avicenna",
            owner="Ljekarne Skupnjak",
            address="Zagrebačka 13",
            town="Varaždin",
        ),
        _row(
            owner="Ljekarne Skupnjak", address="Zagrebačka 13", town="Varaždin"
        ),  # repeat -> dedup
        _row(owner="Ljekarne Skupnjak", address="Frana Supila 50", town="Varaždin"),
    ]
    hits[("Frana Supila 50, Varaždin", None)] = Hit(
        46.30, 16.33, "exact", "50, Frana Supila, Varaždin"
    )
    accepted, _ = resolve_branches(rows, geo)
    codes = [b.code for b in accepted]
    assert len(codes) == len(set(codes)), codes
    assert len(accepted) == 2


def test_street_hit_without_house_number_rejected():
    """Luna round 2 on PR #570: a street hit whose display_name lacks the house
    number is an unverified point on the street — rejected, not accepted."""
    hits = {
        ("Koprivnička 78/A, Trnovec", None): Hit(
            46.30, 16.47, "street", "Koprivnička ulica, Šemovec, Trnovec"
        ),
        ("Trg slobode 1, Varaždin", None): Hit(
            46.30, 16.33, "exact", "1, Trg slobode, Varaždin"
        ),
    }
    geo = FakeGeo(hits)
    rows = [
        _row(owner="Ljekarne Skupnjak", address="Koprivnička 78/A", town="Trnovec"),
        _row(owner="Ljekarne Talan", address="Trg slobode 1", town="Varaždin"),
    ]
    accepted, rejected = resolve_branches(rows, geo)
    assert [b.chain_code for b in accepted] == ["talan"]
    assert len(rejected) == 1 and rejected[0]["reason"].startswith(
        "street-hit-housenumber-mismatch"
    )


def test_house_number_compared_as_tokens():
    """Luna round 7 on PR #570: '1-3' must not validate a hit whose leading
    number is '1' (substring match); a matching range component does."""
    hits = {
        ("Gandhijeva 1-3, Zagreb", None): Hit(
            45.80, 15.98, "street", "1, Gandhijeva ulica, Zagreb"
        ),
        ("Slavenskog 6, Zagreb", None): Hit(
            45.79, 15.90, "exact", "6, Slavenskoga ulica, Zagreb"
        ),
    }
    geo = FakeGeo(hits)
    rows = [
        _row(owner='Ljekarne "DVORŽAK"', address="Gandhijeva 1-3", town="Zagreb"),
        _row(owner='Ljekarne "DVORŽAK"', address="Slavenskog 6", town="Zagreb"),
    ]
    accepted, rejected = resolve_branches(rows, geo)
    assert [b.address for b in accepted] == ["Slavenskog 6"]
    assert any("housenumber-mismatch" in r["reason"] for r in rejected)


def test_bb_address_street_hit_rejected():
    """Luna round 6 on PR #570: a 'bb' address has no numeric house number, so
    a street hit cannot be verified to a specific branch point — rejected."""
    hits = {
        ("Kolodvorska bb, Turčin", None): Hit(
            46.25, 16.36, "street", "Kolodvorska ulica, Turčin"
        ),
    }
    geo = FakeGeo(hits)
    rows = [_row(owner="Ljekarna Salus", address="Kolodvorska bb", town="Turčin")]
    accepted, rejected = resolve_branches(rows, geo)
    assert accepted == []
    assert rejected and rejected[0]["reason"] == "street-hit-no-house-number-address"


def test_street_or_locality_mismatch_rejected():
    """Luna round 5 on PR #570: a hit carrying the house number but for a
    different street or locality must be rejected."""
    hits = {
        # right number, wrong street (Zagrekačka vs requested Trg slobode)
        ("Trg slobode 1, Varaždin", None): Hit(
            46.30, 16.33, "exact", "1, Zagrebačka ulica, Varaždin"
        ),
        # right street, wrong city
        ("Slavenskog 6, Zagreb", None): Hit(
            45.80, 15.90, "street", "6, Slavenskoga ulica, Osijek"
        ),
        # right street AND city, street quality only (round 8)
        ("Zagrebačka 13, Varaždin", None): Hit(
            46.29, 16.34, "street", "13, Zagrebačka ulica, Varaždin"
        ),
    }
    geo = FakeGeo(hits)
    rows = [
        _row(owner="Ljekarne Talan", address="Trg slobode 1", town="Varaždin"),
        _row(owner='Ljekarne "DVORŽAK"', address="Slavenskog 6", town="Zagreb"),
        _row(
            name="Ljekarna Avicenna",
            owner="Ljekarne Skupnjak",
            address="Zagrebačka 13",
            town="Varaždin",
        ),
    ]
    accepted, rejected = resolve_branches(rows, geo)
    assert accepted == []
    reasons = {r["reason"].split(":")[0] for r in rejected}
    assert reasons == {
        "street-mismatch",
        "city-mismatch",
        "street-quality-not-branch-exact",
    }


def test_existing_code_collision_suffixed():
    """Luna round 1 on PR #570: a generated code that collides with an existing
    (chain_code, code) pair in stores.csv must be suffixed, not reused."""
    hits = {
        ("Trg slobode 1, Varaždin", None): Hit(
            46.30, 16.33, "exact", "1, Trg slobode, Varaždin"
        )
    }
    geo = FakeGeo(hits)
    rows = [_row(owner="Ljekarne Talan", address="Trg slobode 1", town="Varaždin")]
    # stores.csv already has ("talan", "varazdin")
    used = {("talan", "varazdin")}
    accepted, _ = resolve_branches(rows, geo, used)
    assert len(accepted) == 1
    assert accepted[0].code == "varazdin-2"
    assert ("talan", "varazdin-2") in used  # the set grows as codes are claimed


def test_no_hit_rejected():
    geo = FakeGeo({})
    rows = [_row(owner="Ljekarne Talan", address="Nepostojeca 99", town="Varaždin")]
    accepted, rejected = resolve_branches(rows, geo)
    assert accepted == [] and len(rejected) == 1 and rejected[0]["reason"] == "no-hit"
