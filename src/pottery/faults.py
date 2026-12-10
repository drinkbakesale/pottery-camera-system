"""Fault injection hooks that run inside *production* code paths.

Production code calls ``faults.check("point.name")`` at crash-relevant moments.
The default injector does nothing.  Tests arm points with exceptions (including
:class:`pottery.errors.SimulatedCrash`) to prove restart behaviour.
"""

from __future__ import annotations

import threading
from collections import defaultdict


class FaultInjector:
    def __init__(self) -> None:
        self._armed: dict[str, list[BaseException]] = defaultdict(list)
        self.hits: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def arm(self, point: str, exc: BaseException, *, times: int = 1) -> None:
        with self._lock:
            self._armed[point].extend([exc] * times)

    def disarm(self, point: str | None = None) -> None:
        with self._lock:
            if point is None:
                self._armed.clear()
            else:
                self._armed.pop(point, None)

    def check(self, point: str) -> None:
        with self._lock:
            self.hits[point] += 1
            queue = self._armed.get(point)
            exc = queue.pop(0) if queue else None
        if exc is not None:
            raise exc


class _NoFaults(FaultInjector):
    def check(self, point: str) -> None:  # pragma: no cover - trivial
        return None


NO_FAULTS = _NoFaults()
