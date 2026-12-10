"""Pure safety/interval policies.

These two functions are deliberately free of I/O.  ``deletion_allowed`` can
only judge the *evidence it is handed*; the cleanup executor
(:mod:`pottery.cleanup`) is responsible for deriving that evidence freshly from
the filesystem and the camera immediately before every remote delete.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

#: Boolean observations that must each be exactly ``True`` before a camera
#: file may be deleted.  Anything else (missing, ``None``, ``1``, ``"true"``)
#: fails closed.
DELETION_BOOLEAN_KEYS: tuple[str, ...] = (
    "enabled",
    "download_verified",
    "backup_verified",
    "clips_verified",
    "identity_matches",
    "camera_idle",
    "group_safe",
    "retention_protected",
)

#: Timestamp quantisation allowance (seconds) for the ``minimum`` check: a
#: detection that is within this much of ``minimum`` counts as meeting it, so a
#: 0.99 s detection is not discarded by a 1 s minimum because of rounding in
#: sample/frame timestamps.  Half-length flashes are still removed.
MINIMUM_TOLERANCE_S = 0.05

#: Minimum number of independently verified local copies of the original.
MIN_VERIFIED_ORIGINAL_COPIES = 2


def _finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return value


def merge_activity(
    intervals: Iterable[tuple[float, float]],
    *,
    duration: float,
    pre: float = 10,
    post: float = 20,
    gap: float = 5,
    minimum: float = 1,
) -> list[tuple[float, float]]:
    """Turn raw activity intervals into padded, merged clip ranges.

    Order of operations (it matters):

    1. union overlapping/touching raw intervals,
    2. drop unions shorter than ``minimum`` less :data:`MINIMUM_TOLERANCE_S`
       (so padding cannot rescue a flash),
    3. pad by ``pre``/``post`` and clamp to ``[0, duration]``,
    4. merge padded ranges whose separation is ``<= gap``.

    Raises ``ValueError`` for non-finite values, ``duration <= 0``, negative
    parameters or intervals not satisfying ``0 <= start < end <= duration``.
    """
    duration = _finite_number(duration, "duration")
    if duration <= 0:
        raise ValueError("duration must be > 0")
    params = {
        "pre": _finite_number(pre, "pre"),
        "post": _finite_number(post, "post"),
        "gap": _finite_number(gap, "gap"),
        "minimum": _finite_number(minimum, "minimum"),
    }
    for name, value in params.items():
        if value < 0:
            raise ValueError(f"{name} must be >= 0")
    pre, post, gap, minimum = params["pre"], params["post"], params["gap"], params["minimum"]

    raw: list[tuple[float, float]] = []
    for item in intervals:
        try:
            start, end = item
        except (TypeError, ValueError) as exc:
            raise ValueError(f"interval must be a (start, end) pair: {item!r}") from exc
        start = _finite_number(start, "interval start")
        end = _finite_number(end, "interval end")
        if not (0 <= start < end <= duration):
            raise ValueError(f"interval ({start}, {end}) violates 0 <= start < end <= {duration}")
        raw.append((start, end))
    raw.sort()

    unions: list[list[float]] = []
    for start, end in raw:
        if unions and start <= unions[-1][1]:
            unions[-1][1] = max(unions[-1][1], end)
        else:
            unions.append([start, end])

    padded = [
        (max(0.0, start - pre), min(duration, end + post))
        for start, end in unions
        if end - start >= minimum - MINIMUM_TOLERANCE_S
    ]

    merged: list[list[float]] = []
    for start, end in padded:
        if merged and start - merged[-1][1] <= gap:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def deletion_allowed(evidence: Mapping[str, Any] | None) -> bool:
    """Fail-closed decision on whether one camera file may be deleted.

    ``evidence`` must contain every key of :data:`DELETION_BOOLEAN_KEYS` with
    the value ``True`` and ``verified_original_copies`` as a real ``int`` >= 2
    (``bool`` is rejected).  The function establishes no filesystem truth.
    """
    if not isinstance(evidence, Mapping):
        return False
    for key in DELETION_BOOLEAN_KEYS:
        if evidence.get(key) is not True:
            return False
    copies = evidence.get("verified_original_copies")
    if type(copies) is not int or copies < MIN_VERIFIED_ORIGINAL_COPIES:
        return False
    return True
