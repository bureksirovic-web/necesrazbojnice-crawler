"""crawler#562: a synthesized ``chain:product_id`` whose product_id is a long
product NAME must fit products.ean VARCHAR(50) (MAX_BARCODE_LENGTH), or the
importer skips the product row and every price row for it — dropping the chain
day on import_row_count_mismatch (measured 2026-12-12: zoocity 60 chars,
europa92 54). synthesize_chain_code truncates the tail (prefix kept) with a
hash suffix so distinct long ids never collide (Luna round 1 on PR #567).
"""

import hashlib

from common.barcodes import (
    MAX_BARCODE_LENGTH,
    _TRUNCATION_HASH_LEN,
    synthesize_chain_code,
)


def _expected(chain: str, product_id: str) -> str:
    keep = MAX_BARCODE_LENGTH - len(chain) - 1 - _TRUNCATION_HASH_LEN
    digest = hashlib.blake2b(product_id.encode(), digest_size=4).hexdigest()
    return f"{chain}:{product_id[:keep]}{digest}"


def test_long_product_name_is_truncated_to_fit():
    name = "Hunter oprsnica za pse Aalborg Mixed tamnosmeđa/siva"
    code = synthesize_chain_code("zoocity", name)
    assert len(code) <= MAX_BARCODE_LENGTH
    assert code.startswith("zoocity:")
    assert code == _expected("zoocity", name)


def test_europa92_measured_case_fits():
    pid = "MU-W241-127 white line/peach parfait/offwh-XS"
    code = synthesize_chain_code("europa92", pid)
    assert len(code) <= MAX_BARCODE_LENGTH
    assert code.startswith("europa92:")


def test_short_product_id_untouched():
    code = synthesize_chain_code("spar", "12345")
    assert code == "spar:12345"
    assert len(code) <= MAX_BARCODE_LENGTH


def test_exactly_50_untouched():
    # len("spar") + 1 + 45 = 50 exactly — no truncation needed.
    name = "x" * (MAX_BARCODE_LENGTH - len("spar") - 1)
    code = synthesize_chain_code("spar", name)
    assert code == f"spar:{name}"
    assert len(code) == MAX_BARCODE_LENGTH


def test_empty_product_id_still_raises():
    import pytest

    with pytest.raises(ValueError):
        synthesize_chain_code("zoocity", "   ")


def test_distinct_long_ids_stay_distinct():
    """Luna round 1 on PR #567: two product ids that share the first ``keep``
    chars (so a plain truncation would collide) must get distinct synthetic
    codes — the hash suffix keeps them apart, and both still fit VARCHAR(50)."""
    keep = MAX_BARCODE_LENGTH - len("zoocity") - 1 - _TRUNCATION_HASH_LEN
    shared = "Aalborg Mixed tamnosmeđa/siva crna"[:keep]
    a = shared + "XS koža"
    b = shared + "S najlon"
    assert a[:keep] == b[:keep]  # the collision a plain truncation would create
    code_a = synthesize_chain_code("zoocity", a)
    code_b = synthesize_chain_code("zoocity", b)
    assert code_a != code_b
    assert len(code_a) <= MAX_BARCODE_LENGTH
    assert len(code_b) <= MAX_BARCODE_LENGTH
