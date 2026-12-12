import re
from pathlib import Path


def test_marusic_measurements_match_recorded_pass_count(tmp_path):
    evidence_dir = tmp_path / "evidence" / "marusic-498"
    evidence_dir.mkdir(parents=True)
    # A later valid full-suite run with a different (consistent) count.
    (evidence_dir / "full-suite.txt").write_text(
        "4181 passed, 473 skipped, 0 failed in 350.00s (0:05:50)\n"
        "# full suite on a later head\n"
    )
    (evidence_dir / "measurements.txt").write_text(
        "Suite count at this head: 4181 passed, 473 skipped, "
        "0 failed (full-suite.txt).\n"
    )
    evidence = (evidence_dir / "measurements.txt").read_text()
    unexpected = set(re.findall(r"(\d+) passed", evidence)) - {"4180"}
    assert unexpected == set(), unexpected
