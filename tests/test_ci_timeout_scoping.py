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


def test_the_bulk_pytest_step_is_the_full_suite_without_override():
    # Luna FIX (cr#669 r-final): the bulk run is RESTORED to the full suite
    # (`uv run pytest`, no --ignore, no named files) and keeps the production
    # 2 s default; the slow groups get 15 s via the conftest ``slow`` marker.
    bulk = [
        s
        for s in _steps()
        if "uv run pytest" in s.get("run", "")
        and ".py" not in s.get("run", "")
        and not s.get("env", {}).get("CJENA_V2_TEST_TIMEOUT_MS")
    ]
    assert bulk, "no full-suite bulk pytest step without the override found"


def test_conftest_raises_timeout_for_slow_marked_tests():
    # The full-suite run only works because conftest raises statement_timeout
    # to 15 s for ``slow``-marked tests (the slow CI modules).
    conftest = (
        Path(__file__).resolve().parents[1] / "tests" / "conftest.py"
    ).read_text()
    assert "slow" in conftest and "15000" in conftest
    assert "SLOW_MODULES" in conftest


def test_the_slow_groups_run_with_the_relaxed_timeout():
    # Luna FIX (cr#669 r3): the slow-group gate names the slow modules
    # explicitly and carries NO process-wide CJENA_V2_TEST_TIMEOUT_MS — the
    # conftest ``slow`` marker raises their statement_timeout to 15 s inside the
    # run, so a global override here would leak 15 s into the shared pool for
    # every other test in the step.
    slow = [
        s
        for s in _steps()
        if "test_stage2_exact_carts.py" in s.get("run", "")
        and "test_search_trgm.py" in s.get("run", "")
        and not s.get("env", {}).get("CJENA_V2_TEST_TIMEOUT_MS")
    ]
    assert slow, "no scoped slow-group step found"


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
