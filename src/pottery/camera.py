"""Camera abstraction shared by the real wired adapter and the simulator.

Anything the camera did not tell us stays ``None`` ("unknown") -- it is never
coerced to ``False``/``0``.  A transport acknowledgement is never evidence of
recording; callers must confirm via :class:`CameraStatus`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import BinaryIO, Callable, Protocol, runtime_checkable

from .errors import AmbiguousIdentity, WakeRequired


@dataclass(frozen=True)
class RemoteFile:
    """One file as listed by the camera.

    ``size``/``created``/``gumi`` are the *generation evidence*: GoPro file
    names are reused after the counter rolls over or the card is formatted, so
    the path alone never identifies footage.
    """

    path: str  # e.g. "100GOPRO/GX010001.MP4"
    size: int | None = None
    created: int | None = None  # epoch seconds in the camera clock domain
    modified: int | None = None
    gumi: str | None = None
    group_id: str | None = None

    def generation(self) -> dict[str, object]:
        return {"path": self.path, "size": self.size, "created": self.created, "gumi": self.gumi}


def compare_generation(old: RemoteFile, new: RemoteFile) -> str:
    """Decide whether two listings of the same path are the same footage.

    ``"same"``: no evidence differs and at least one field positively agrees.
    ``"new"``: some field known on both sides differs (filename reuse).
    ``"ambiguous"``: nothing differs but evidence is missing on one side or
    there is nothing to compare -> must be quarantined, never merged.
    """
    pairs = [(old.size, new.size), (old.created, new.created), (old.gumi, new.gumi)]
    if any(a is not None and b is not None and a != b for a, b in pairs):
        return "new"
    if any((a is None) != (b is None) for a, b in pairs):
        return "ambiguous"
    if any(a is not None and a == b for a, b in pairs):
        return "same"
    return "ambiguous"


_CHAPTER_RE = re.compile(r"^(?P<dir>.*/)?G[XH](?P<chapter>\d{2})(?P<number>\d{4})\.(?:MP4|mp4)$")


def parse_chapter(path: str) -> tuple[str | None, int | None]:
    """``100GOPRO/GX020007.MP4`` -> (``100GOPRO/0007``, 2).

    HERO11 naming is ``G[XH]`` + 2-digit *chapter* + 4-digit *recording
    number*; lexicographic order of full names interleaves recordings and is
    therefore wrong for chapter order.
    """
    m = _CHAPTER_RE.match(path)
    if not m:
        return None, None
    return f"{m.group('dir') or ''}{m.group('number')}", int(m.group("chapter"))


@dataclass(frozen=True)
class CameraIdentity:
    serial: str
    model: str | None = None
    firmware: str | None = None
    interface: str | None = None  # USB-ethernet address, e.g. 172.2X.1YZ.51
    name: str | None = None


@dataclass
class CameraStatus:
    """Observed state.  ``None`` means *unknown or unsupported*."""

    observed_at: datetime
    reachable: bool = True
    encoding: bool | None = None
    busy: bool | None = None
    overheating: bool | None = None
    sd_remaining_kb: int | None = None
    sd_capacity_kb: int | None = None
    sd_status: str | None = None  # "ok" | "full" | "removed" | "format_error" | "busy" | ...
    battery_percent: int | None = None
    usb_controlled: bool | None = None
    unknown: tuple[str, ...] = ()
    error: str | None = None

    @property
    def label(self) -> str:
        if not self.reachable:
            return "offline"
        if self.encoding is True:
            return "recording"
        if self.encoding is False:
            return "idle"
        return "unknown"

    def to_json(self) -> dict[str, object]:
        return {
            "observed_at": self.observed_at.isoformat(), "reachable": self.reachable,
            "label": self.label, "encoding": self.encoding, "busy": self.busy,
            "overheating": self.overheating, "sd_remaining_kb": self.sd_remaining_kb,
            "sd_capacity_kb": self.sd_capacity_kb, "sd_status": self.sd_status,
            "battery_percent": self.battery_percent, "usb_controlled": self.usb_controlled,
            "unknown": list(self.unknown), "error": self.error,
        }


@dataclass(frozen=True)
class DiscoveredCamera:
    serial: str
    interface: str | None = None  # IP address
    source: str = "mdns"


ProgressCb = Callable[[int], None]
AbortCheck = Callable[[], bool]


@runtime_checkable
class CameraAdapter(Protocol):
    """Everything the service needs from a camera.  Deliberately has *no*
    delete-all, format or bulk operation."""

    camera_id: str

    def connect(self) -> CameraIdentity: ...
    def close(self) -> None: ...
    def identity(self) -> CameraIdentity | None: ...
    def status(self) -> CameraStatus: ...
    def keep_ready(self) -> None: ...
    def camera_time(self) -> datetime | None: ...
    def sync_clock(self, when: datetime) -> bool: ...
    def start_recording(self) -> None: ...
    def stop_recording(self) -> None: ...
    def list_media(self) -> list[RemoteFile]: ...
    def download(self, remote: RemoteFile, out: BinaryIO, *, progress: ProgressCb | None = None,
                 should_abort: AbortCheck | None = None) -> int: ...
    def delete_scope(self, remote: RemoteFile) -> list[str] | None: ...
    def delete(self, remote: RemoteFile) -> None: ...


def resolve_serial(configured: str | None, interface: str | None, discovered: list[DiscoveredCamera],
                   camera_id: str = "?") -> DiscoveredCamera:
    """Pick the one discovered camera matching explicit configuration.

    Never relies on enumeration order.  Ambiguity (several matches, or an
    unconfigured selector with several cameras attached) raises
    :class:`AmbiguousIdentity`; no match raises :class:`WakeRequired`.
    """
    if configured:
        want = configured.lower()
        exact = [d for d in discovered if d.serial.lower() == want]
        matches = exact or [d for d in discovered if d.serial.lower().endswith(want)]
    elif interface:
        matches = [d for d in discovered if d.interface == interface]
    else:
        if len(discovered) > 1:
            raise AmbiguousIdentity(
                f"{camera_id}: no serial/interface configured and {len(discovered)} cameras are attached")
        matches = list(discovered)
    if len(matches) > 1:
        raise AmbiguousIdentity(
            f"{camera_id}: selector {configured or interface!r} matches {len(matches)} cameras "
            f"({', '.join(m.serial for m in matches)}); configure the full serial")
    if not matches:
        raise WakeRequired(f"{camera_id}: no attached camera matches {configured or interface or 'any'}; "
                           "USB cannot wake a sleeping camera - check power/cable or wake it manually")
    return matches[0]
