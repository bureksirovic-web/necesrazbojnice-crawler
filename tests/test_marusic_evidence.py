import re
from pathlib import Path

import pytest


def _recorded_pass_count(full_suite_text: str) -> int:
    """Authoritative count: the pytest summary line in full-suite.txt."""
    match = re.search(r"^(\d+) passed", full_suite_text, re.MULTILINE)
    assert match, f"no pytest summary line in full-suite.txt: {full_suite_text!r}"
    return int(match.group(1))


def _measurements_pass_counts(measurements_text: str) -> set[int]:
    return {int(n) for n in re.findall(r"(\d+) passed", measurements_text)}


def _write_evidence(tmp_path: Path, measured: int, recorded: int) -> Path:
    evidence_dir = tmp_path / "evidence" / "marusic-498"
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "full-suite.txt").write_text(
        f"{recorded} passed, 473 skipped, 0 failed in 350.00s (0:05:50)\n"
        "# full suite on the recorded head\n"
    )
    (evidence_dir / "measurements.txt").write_text(
        f"Suite count at this head: {measured} passed, 473 skipped, "
        "0 failed (full-suite.txt).\n"
    )
    return evidence_dir


def _assert_measurements_match_recorded(evidence_dir: Path) -> None:
    recorded = _recorded_pass_count((evidence_dir / "full-suite.txt").read_text())
    measured = _measurements_pass_counts(
        (evidence_dir / "measurements.txt").read_text()
    )
    assert measured == {recorded}, (
        f"measurements.txt counts {sorted(measured)} != recorded "
        f"full-suite.txt count {recorded}"
    )


def test_marusic_measurements_match_recorded_pass_count(tmp_path):
    # A later valid full-suite run whose count differs from the old pin
    # (4180): measurements and full-suite agree, so it must pass.
    evidence_dir = _write_evidence(tmp_path, measured=4181, recorded=4181)
    _assert_measurements_match_recorded(evidence_dir)


def test_marusic_measurements_mismatch_against_recorded_fails(tmp_path):
    evidence_dir = _write_evidence(tmp_path, measured=4181, recorded=4182)
    with pytest.raises(AssertionError):
        _assert_measurements_match_recorded(evidence_dir)
