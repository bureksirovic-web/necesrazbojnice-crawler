"""cr#582 (GROCERY-2c): kind/leaf/fresh-vs-processed by taxonomy rules + OFF.

Red-first per the ENRICHED guide: ``test_owner_cases_and_off_conflicts``
fails at import (``ModuleNotFoundError: scripts.ai0.kind_rules``) before the
module exists.
"""

from __future__ import annotations

from scripts.ai0.kind_rules import classify_offer, dedupe_by_product, ean_lookup_tags


def test_dedupe_by_product_conflict_to_unknown():
    """Luna PR #600 round 3: leaf.tsv is product_id-keyed but _produce emits
    one row per chain product. Dedupe keeps one row per product_id; a group
    with conflicting (leaf, fresh, kind) collapses to unknown."""
    rows = [
        {
            "product_id": 1,
            "chain_product_id": 10,
            "leaf": "mlijeko",
            "fresh": None,
            "kind": "hrana",
            "source": "rules",
        },
        {
            "product_id": 1,
            "chain_product_id": 11,
            "leaf": "mlijeko",
            "fresh": None,
            "kind": "hrana",
            "source": "rules",
        },
        {
            "product_id": 2,
            "chain_product_id": 20,
            "leaf": "kava",
            "fresh": None,
            "kind": "hrana",
            "source": "rules",
        },
        {
            "product_id": 2,
            "chain_product_id": 21,
            "leaf": "caj",
            "fresh": None,
            "kind": "hrana",
            "source": "off",
        },
    ]
    out = dedupe_by_product(rows)
    assert len(out) == 2
    by_pid = {r["product_id"]: r for r in out}
    # consistent group keeps its classification
    assert by_pid[1]["leaf"] == "mlijeko"
    assert by_pid[1]["source"] == "rules"
    # conflicting group collapses to unknown
    assert by_pid[2]["leaf"] is None
    assert by_pid[2]["kind"] is None
    assert by_pid[2]["source"] == "conflict-unknown"
    assert by_pid[2]["review_status"] == "unknown"
    assert by_pid[2]["confidence"] == 0


def test_owner_cases_and_off_conflicts():
    # Agreement rule (epic ruling 1): rule alone in a weak parent (voce_povrce)
    # with no OFF and no retailer category -> unknown, never guessed.
    got = classify_offer("Banane", category="", off_tags="", ean="4006381333931")
    assert got["leaf"] is None
    assert got["review_status"] == "unknown"
    assert got["confidence"] == 0

    # With a retailer category corroborating the rule -> published.
    got = classify_offer("Banane", category="voce", off_tags="", ean="4006381333931")
    assert got["leaf"] == "voce.banane"
    assert got["fresh"] is True
    assert got["source"] == "rule"
    assert got["confidence"] == 0.8
    assert got["review_status"] == "published"

    # Same product, contradictory OFF evidence -> unknown, confidence 0.
    got = classify_offer(
        "Banane", category="voce", off_tags="en:rices", ean="4006381333931"
    )
    assert got["leaf"] is None
    assert got["confidence"] == 0

    # Owner contrasts: chocolate bananas and banana chips are never the
    # fresh-fruit leaf.
    for name in ("Čokoladne banane", "Čips od banane"):
        got = classify_offer(name, category="voce", off_tags="")
        assert got["leaf"] != "voce.banane", name

    # Rajčica: fresh vs pasirana/pelat (canned/processed). Weak parent ->
    # needs a category to publish; the leaf/fresh contrast still holds.
    assert classify_offer("Rajčica", category="povrce")["leaf"] == "povrce.rajcica"
    assert classify_offer("Rajčica", category="povrce")["fresh"] is True
    assert classify_offer("Pelati rajčica", category="")["leaf"] == "kon.povrce"
    assert classify_offer("Pelati rajčica", category="")["fresh"] is False
    assert classify_offer("Pasirana rajčica", category="")["leaf"] == "kon.povrce"

    # Paprika: fresh vs ground vs chips.
    assert (
        classify_offer("Paprika babura", category="povrce")["leaf"]
        == "povrce.paprika_svj"
    )
    assert classify_offer("Mljevena paprika", category="")["leaf"] == "zac.zacini"
    assert classify_offer("Čips od paprike", category="")["leaf"] == "sl.cips"

    # Čokolino 1 KG (owner case) -> breakfast cereal leaf, not chocolate.
    got = classify_offer("Čokolino 1 KG", category="")
    assert got["leaf"] == "tj.zitarice"
    assert got["fresh"] is False


def test_ean_validation_and_off_lookup():
    # Valid EAN-13 with correct check digit.
    assert (
        ean_lookup_tags("4006381333931", tags_by_ean={"4006381333931": "en:rices"})
        == "en:rices"
    )
    # Invalid check digit -> no OFF lookup, empty tags.
    assert (
        ean_lookup_tags("4006381333932", tags_by_ean={"4006381333932": "en:rices"})
        == ""
    )
    # Missing OFF record -> empty string, not None.
    assert ean_lookup_tags("4006381333931", tags_by_ean={}) == ""
    # Internal chain codes are not EANs.
    assert ean_lookup_tags("studenac:000001", tags_by_ean={}) == ""


def test_off_tag_parsing_and_conflicts():
    # Mapped OFF tag alone -> OFF source, confidence 0.9.
    got = classify_offer("Riža", category="", off_tags="en:rices")
    assert got["leaf"] == "tj.riza"
    assert got["source"] == "off"
    assert got["confidence"] == 0.9

    # Contradictory OFF tags (two different leaves) -> ambiguous, unknown.
    got = classify_offer("Riža", category="", off_tags="en:rices,en:crisps")
    assert got["leaf"] is None
    assert got["confidence"] == 0

    # Unmapped, non-ancestor OFF tag -> unknown.
    got = classify_offer("Riža", category="", off_tags="en:unknown-thing")
    assert got["leaf"] is None


def test_fresh_meat_and_corn_regressions():
    """Luna PR #600 round 5.

    (1) meso is no longer a blanket fresh parent: only the verified raw
    meat/fish leaves are fresh; canned fish under meso is processed.
    (2) Fresh sweet corn (šećerac) must not be classified as canned
    vegetables; only the '... konzerva' wording lands in kon.povrce.
    """
    # Raw meat -> fresh.
    got = classify_offer("Svinjski vrat", category="meso")
    assert got["leaf"] == "meso.svinjetina"
    assert got["fresh"] is True
    # Canned fish under meso -> processed (FRESH_EXEMPT), needs corroboration.
    got = classify_offer("Tuna konzerva", category="riba")
    assert got["leaf"] == "riba.konzerva"
    assert got["fresh"] is False
    # Fresh sweet corn -> fresh povrće, never the canned leaf.
    got = classify_offer("Šećerac svježi", category="povrce")
    assert got["leaf"] == "povrce.ostalo"
    assert got["fresh"] is True
    assert got["leaf"] != "kon.povrce"
    # Canned corn wording -> kon.povrce, processed.
    got = classify_offer("Šećerac konzerva", category="")
    assert got["leaf"] == "kon.povrce"
    assert got["fresh"] is False


def test_unknown_stays_unknown():
    got = classify_offer("Xyzzy Q9", category="")
    assert got["leaf"] is None
    assert got["fresh"] is None
    assert got["kind"] is None
    assert got["confidence"] == 0
