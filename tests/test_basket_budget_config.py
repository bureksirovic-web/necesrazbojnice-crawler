"""PR #742 round 3 (reviewer ruling 21.12): the basket-lines per-request
read budget is ONE setting next to the other read limits.

Production default stays 5000 ms (``V2_BASKET_LINES_READ_BUDGET_MS``);
the test session raises it in tests/conftest.py's client fixture so the
heavy cart oracles measure correctness, not machine speed. The dedicated
tiny-budget 503 + Retry-After proof stays in
tests/test_basket_lines_timeout.py::test_stalled_second_read_returns_503_with_retry_after.
"""

from __future__ import annotations

import importlib

import service.basket_lines as bl
from service.config import Settings


def test_budget_setting_defaults_to_5000ms():
    """Production default unchanged: 5000 ms (RC4-T0, hr#1338)."""
    s = Settings()
    assert s.v2_basket_lines_read_budget_ms == 5000


def test_budget_is_configurable_and_derives_the_module_budget(monkeypatch):
    """The setting drives the module constant basket_lines_response uses."""
    monkeypatch.setenv("V2_BASKET_LINES_READ_BUDGET_MS", "9000")
    s = Settings()
    assert s.v2_basket_lines_read_budget_ms == 9000
    # The service runs on the settings SINGLETON (as conftest's client
    # fixture patches it); reload basket_lines against the patched value.
    from service.config import settings

    monkeypatch.setattr(settings, "v2_basket_lines_read_budget_ms", 9000)
    importlib.reload(bl)
    assert bl._BASKET_LINES_BUDGET_S == 9.0
    # Restore the default for the rest of the session.
    monkeypatch.setattr(settings, "v2_basket_lines_read_budget_ms", 5000)
    monkeypatch.delenv("V2_BASKET_LINES_READ_BUDGET_MS")
    importlib.reload(bl)
    assert bl._BASKET_LINES_BUDGET_S == 5.0
