"""Shared bootstrap for the lightweight unit-test environment."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from types import ModuleType

import pytest

from .clocks import VirtualClock, steady_wall_clock

try:
    import turbojpeg  # noqa: F401
except ModuleNotFoundError:
    turbojpeg_stub = ModuleType("turbojpeg")

    class _UnavailableTurboJPEG:
        def __init__(self) -> None:
            raise RuntimeError("TurboJPEG is unavailable in the lightweight test job")

    turbojpeg_stub.TurboJPEG = _UnavailableTurboJPEG
    sys.modules["turbojpeg"] = turbojpeg_stub


@pytest.fixture(scope="session", autouse=True)
def _steady_wall_clock() -> Iterator[None]:
    """Keep host clock corrections from reordering observations in a test."""
    if "pytest_homeassistant_custom_component.plugins" in sys.modules:
        # Home Assistant's own harness controls time in the component tests.
        yield
        return
    with steady_wall_clock():
        yield


@pytest.fixture
def virtual_clock(monkeypatch: pytest.MonkeyPatch) -> VirtualClock:
    """Let a synchronous poll loop reach its deadline without real waiting."""
    clock = VirtualClock()
    monkeypatch.setattr("time.monotonic", clock.monotonic)
    monkeypatch.setattr("time.sleep", clock.sleep)
    return clock
