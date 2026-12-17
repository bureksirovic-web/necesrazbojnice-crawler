"""cr#669 (Luna FIX): the 15 s CI statement_timeout override must be scoped to
the identified slow test groups (stage2 exact carts + search_trgm issue
queries), NOT the whole suite — a regression that exceeds the production 2 s
timeout outside those groups must still fail CI."""

from pathlib import Path

import yaml

CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _steps():
    doc = yaml.safe_load(CI.read_text())
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            yield step


def test_the_bulk_pytest_step_has_no_timeout_override():
    # The unscoped bulk run (the --ignore step covering the rest of the suite)
    # must keep the production 2 s default.
    bulk = [
        s
        for s in _steps()
        if "--ignore" in s.get("run", "")
        and "uv run pytest" in s.get("run", "")
        and not s.get("env", {}).get("CJENA_V2_TEST_TIMEOUT_MS")
    ]
    assert bulk, "no bulk pytest step without the override found"


def test_the_slow_groups_run_with_the_relaxed_timeout():
    slow = [
        s
        for s in _steps()
        if s.get("env", {}).get("CJENA_V2_TEST_TIMEOUT_MS") == "15000"
        and "test_stage2_exact_carts.py" in s.get("run", "")
        and "test_search_trgm.py" in s.get("run", "")
    ]
    assert slow, "no scoped slow-group step with the 15 s override found"


def test_no_step_runs_the_bulk_suite_with_the_override():
    # A step carrying the override must name the slow-group files explicitly —
    # the whole suite must never run under it.
    for s in _steps():
        run = s.get("run", "")
        if (
            "uv run pytest" in run
            and ".py" not in run
            and s.get("env", {}).get("CJENA_V2_TEST_TIMEOUT_MS")
        ):
            raise AssertionError(f"bulk suite runs with the override: {run!r}")
