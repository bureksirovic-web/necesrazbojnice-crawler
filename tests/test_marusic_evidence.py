import re
from pathlib import Path


def test_marusic_measurements_match_recorded_pass_count():
    evidence = Path("evidence/marusic-498/measurements.txt").read_text()
    unexpected = set(re.findall(r"(\d+) passed", evidence)) - {"4173"}
    assert unexpected == set(), unexpected
