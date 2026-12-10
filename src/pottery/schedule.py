"""Schedule evaluation: *state*, not edge triggers.

Rules (documented in docs/feasibility.md and exercised by ``test_schedule``):

* Desired recording is a pure function of ``(now, config, overrides)``, so a
  restart inside a window reconciles to *recording* and a restart after the
  window does not replay it.
* A window ``[start, end)`` is anchored on its start day (``end <= start``
  means it ends the next day).  Start is inclusive, end exclusive.
* Membership is decided on **local wall-clock time** in the studio timezone.
  - A window whose start wall time does not exist on that date (spring-forward
    gap) is *skipped for that day*: it never fires late.
  - In a repeated fall-back hour a window is one continuous membership, so the
    session keyed by the window start is not duplicated.
* Manual start/stop overrides last until the next scheduled boundary (a window
  start or end), or until explicitly reset.  They work with automatic
  recording disabled.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .clock import parse_iso
from .config import WEEKDAYS, Config, Window

UTC = timezone.utc
FAR_FUTURE = timedelta(days=3650)


@dataclass(frozen=True)
class WindowInstance:
    key: str  # "<local start date>T<HH:MM>" - stable id of one occurrence of a window
    local_date: str
    start_local: datetime  # naive wall time
    end_local: datetime
    window: Window


@dataclass(frozen=True)
class Desired:
    state: str  # "recording" | "idle"
    reason: str  # "schedule" | "manual" | "no_window" | "automatic_disabled"
    window_key: str | None = None
    override_expires: datetime | None = None


def _exists(naive: datetime, tz: ZoneInfo) -> bool:
    """False for wall times skipped by a spring-forward transition."""
    back = naive.replace(tzinfo=tz).astimezone(UTC).astimezone(tz).replace(tzinfo=None)
    return back == naive


def _to_utc(naive: datetime, tz: ZoneInfo) -> datetime:
    return naive.replace(tzinfo=tz).astimezone(UTC)


def _instances_on(config: Config, day: date) -> list[WindowInstance]:
    out = []
    for w in config.schedule.get(WEEKDAYS[day.weekday()], ()):
        start = datetime.combine(day, w.start_time())
        end = datetime.combine(day, w.end_time())
        if end <= start:
            end += timedelta(days=1)
        out.append(WindowInstance(f"{day.isoformat()}T{w.start}", day.isoformat(), start, end, w))
    return out


def active_window(config: Config, now: datetime) -> WindowInstance | None:
    tz = config.tz
    local_now = now.astimezone(tz).replace(tzinfo=None)
    today = local_now.date()
    for day in (today - timedelta(days=1), today):
        for inst in _instances_on(config, day):
            if not _exists(inst.start_local, tz):
                continue  # start falls in a DST gap: skipped, never fires late
            if inst.start_local <= local_now < inst.end_local:
                return inst
    return None


def next_boundary_after(config: Config, now: datetime) -> datetime | None:
    """Next window start or end (UTC instant) strictly after ``now``."""
    tz = config.tz
    today = now.astimezone(tz).date()
    best: datetime | None = None
    for offset in range(-1, 9):
        for inst in _instances_on(config, today + timedelta(days=offset)):
            cands = [_to_utc(inst.end_local, tz)]
            if _exists(inst.start_local, tz):
                cands.append(_to_utc(inst.start_local, tz))
            for c in cands:
                if c > now and (best is None or c < best):
                    best = c
    return best


def override_expiry(config: Config, now: datetime) -> datetime:
    return next_boundary_after(config, now) or (now + FAR_FUTURE)


def desired_state(config: Config, overrides: list[dict[str, Any]], camera_id: str,
                  now: datetime) -> Desired:
    live = [o for o in overrides if o["scope"] in (camera_id, "*") and parse_iso(o["expires_at"]) > now]
    if live:
        o = max(live, key=lambda r: r["set_at"])
        return Desired(o["state"], "manual", None, parse_iso(o["expires_at"]))
    if not config.automatic_recording:
        return Desired("idle", "automatic_disabled")
    inst = active_window(config, now)
    if inst:
        return Desired("recording", "schedule", inst.key)
    return Desired("idle", "no_window")
