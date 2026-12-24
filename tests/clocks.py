"""Clocks that keep timing out of tests that are not about real time."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, tzinfo
from threading import Lock
from typing import Any

import pytest

_PATCHED_PACKAGES = {
    "_dreame_lawn_mower_client_internal",
    "custom_components",
    "dreame_lawn_mower_client",
    "tests",
}


class _DatetimeType(type):
    def __instancecheck__(cls, instance: Any) -> bool:
        return isinstance(instance, datetime)


@contextmanager
def steady_wall_clock() -> Iterator[None]:
    """Make the wall clock strictly increase for the integration and its tests.

    A host may step its clock back by a fraction of a second at any time. The
    integration then rightly ignores an observation older than the last one,
    which fails tests that publish two of them in a row.
    """
    read_ns = time.time_ns
    lock = Lock()
    last = 0

    def microseconds() -> int:
        nonlocal last
        with lock:
            last = max(read_ns() // 1000, last + 1)
            return last

    class SteadyDatetime(datetime, metaclass=_DatetimeType):
        def __new__(cls, *args: Any, **kwargs: Any) -> datetime:  # type: ignore[misc]
            return datetime(*args, **kwargs)

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            seconds, micros = divmod(microseconds(), 1_000_000)
            return datetime.fromtimestamp(seconds, tz).replace(microsecond=micros)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(time, "time", lambda: microseconds() / 1_000_000)
        for name, module in tuple(sys.modules.items()):
            if (
                name.partition(".")[0] in _PATCHED_PACKAGES
                and name != __name__
                and getattr(module, "datetime", None) is datetime
            ):
                patch.setattr(module, "datetime", SteadyDatetime)
        yield


class VirtualClock:
    """Monotonic time that passes only when the code under test waits."""

    def __init__(self) -> None:
        self._now = 1_000.0

    def monotonic(self) -> float:
        # Reading the clock takes some time, so a loop without waits still ends.
        self._now += 1e-6
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += max(0.0, seconds)
