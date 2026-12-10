"""Camera simulator implementing the same :class:`CameraAdapter` protocol as
the real wired adapter.

It is a *test double for hardware*: every result obtained with it is labelled
``simulator`` and never counts as hardware validation.  The simulated device
serves real video files (generated with FFmpeg) so the production ingest,
verification, analysis and extraction code runs unmodified on real media.
Fault knobs are plain attributes tests can flip at any moment.
"""

from __future__ import annotations

import hashlib
import random
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Callable

from .camera import (AbortCheck, CameraIdentity, CameraStatus, DiscoveredCamera, ProgressCb, RemoteFile,
                     parse_chapter, resolve_serial)
from .clock import Clock
from .errors import (CameraDisconnected, CameraError, CameraNotReady, CameraTimeout, CommandRejected,
                     TransferPaused, WakeRequired)


@dataclass
class SimRecording:
    """What the next recording will leave on the card: chapter source files,
    their durations, and optional extra gap seconds before each chapter."""

    chapters: list[tuple[Path, float]]
    gaps_s: list[float] = field(default_factory=list)


@dataclass
class SimFile:
    path: str
    src: Path
    size: int
    created: int
    modified: int
    gumi: str
    serve: Path | None = None  # alternative bytes actually served (truncated/corrupt)
    announced_size: int | None = None  # size the listing claims (default: real size)


class SimBus:
    """The USB bus: which devices are attached, in what enumeration order."""

    def __init__(self) -> None:
        self.devices: dict[str, SimDevice] = {}
        self.order_seed = 0

    def attach(self, dev: "SimDevice") -> "SimDevice":
        self.devices[dev.serial] = dev
        return dev

    def shuffle(self, seed: int) -> None:
        self.order_seed = seed

    def discovered(self) -> list[DiscoveredCamera]:
        devs = [d for d in self.devices.values() if d.online]
        random.Random(self.order_seed).shuffle(devs)
        return [DiscoveredCamera(d.serial, d.ip) for d in devs]


class SimDevice:
    def __init__(self, serial: str, clock: Clock, *, plan: list[SimRecording] | None = None,
                 skew_s: float = 0.0, capacity_bytes: int = 64 * 10**9, directory: str = "100GOPRO",
                 first_number: int = 1) -> None:
        self.serial = serial
        self.clock = clock
        self.plan = list(plan or [])
        self.skew_s = skew_s
        self.capacity = capacity_bytes
        self.directory = directory
        self.next_number = first_number
        self.ip = f"172.2{serial[-3]}.1{serial[-2]}{serial[-1]}.51"
        self.lock = threading.RLock()
        self.files: dict[str, SimFile] = {}
        # state
        self.online = True
        self.recording = False
        self.rec_started: datetime | None = None
        self.stop_polls_left = 0
        self.list_calls_since_stop = 10**6
        self.unsettled_lists = 0  # next N listings after a stop show growing sizes
        # knobs
        self.stop_encoding_polls = 2
        self.settle_listings = 2
        self.wake_required = False
        self.timeout_next: dict[str, int] = {}  # op name -> number of upcoming calls that time out
        self.overheating: bool | None = False
        self.sd_status: str | None = "ok"
        self.report_overheating = True  # False => telemetry unsupported (None)
        self.reject_shutter = False  # camera answers "error" to shutter
        self.ignore_shutter = False  # camera acks shutter but does not record
        self.premature_stop_after_s: float | None = None
        self.busy = False
        self.unlist_size = False  # listing omits byte sizes
        self.delete_lose_response = False
        self.scope_mode = "single"  # single | recording | unknown | extra
        self.extra_scope: list[str] = []
        self.clock_offset_supported = True
        # observation counters
        self.calls: dict[str, int] = {}
        self.downloads: list[str] = []
        self.deleted: list[str] = []
        self.shutter_log: list[str] = []
        self.on_chunk: Callable[[str, int], None] | None = None
        self.interrupt_after: dict[str, int] = {}
        self.chunk_size = 64 * 1024
        self.events: list[str] = []

    # ---------------------------------------------------------------- helpers
    def _count(self, op: str) -> None:
        self.calls[op] = self.calls.get(op, 0) + 1
        left = self.timeout_next.get(op, 0)
        if left:
            self.timeout_next[op] = left - 1
            raise CameraTimeout(f"{self.serial}: simulated timeout on {op}")
        if not self.online:
            raise CameraDisconnected(f"{self.serial}: simulated disconnect")

    def _camera_epoch(self) -> int:
        return int((self.clock.now() + timedelta(seconds=self.skew_s)).timestamp())

    def _finalize_recording(self) -> None:
        if not self.recording:
            return
        self.recording = False
        if not self.plan:
            self.events.append("recording ended with no planned content")
            return
        rec = self.plan.pop(0)
        number = self.next_number
        self.next_number += 1
        base_epoch = int((self.rec_started or self.clock.now()).timestamp() + self.skew_s)
        t = base_epoch
        for ch, (src, dur) in enumerate(rec.chapters, start=1):
            if ch - 1 < len(rec.gaps_s):
                t += int(rec.gaps_s[ch - 1])
            name = f"{self.directory}/GX{ch:02d}{number:04d}.MP4"
            size = Path(src).stat().st_size
            gumi = hashlib.md5(f"{self.serial}{name}{size}{t}".encode()).hexdigest()
            self.files[name] = SimFile(name, Path(src), size, t, t + int(dur), gumi)
            t += int(dur)
        self.list_calls_since_stop = 0
        self.unsettled_lists = self.settle_listings

    def used_bytes(self) -> int:
        return sum(f.size for f in self.files.values())

    def add_existing(self, name: str, src: Path, created: int | None = None) -> SimFile:
        """Pre-existing card content (not recorded by us)."""
        size = Path(src).stat().st_size
        t = created if created is not None else int(self.clock.now().timestamp()) - 86400
        f = SimFile(name, Path(src), size, t, t, hashlib.md5(f"{name}{size}{t}".encode()).hexdigest())
        self.files[name] = f
        return f

    def replace_file(self, name: str, src: Path, created: int | None = None) -> SimFile:
        """Filename reuse: a *different* recording appears under an old name."""
        return self.add_existing(name, src, created if created is not None else self._camera_epoch())


class SimAdapter:
    """:class:`CameraAdapter` on top of a :class:`SimBus`."""

    def __init__(self, camera_id: str, bus: SimBus, serial: str | None = None, interface: str | None = None):
        self.camera_id = camera_id
        self.bus = bus
        self.serial = serial
        self.interface = interface
        self.dev: SimDevice | None = None
        self._identity: CameraIdentity | None = None

    # --------------------------------------------------------------- identity
    def connect(self) -> CameraIdentity:
        match = resolve_serial(self.serial, self.interface, self.bus.discovered(), self.camera_id)
        dev = self.bus.devices[match.serial]
        dev.calls["connect"] = dev.calls.get("connect", 0) + 1
        if dev.wake_required:
            raise WakeRequired(f"{self.camera_id}: camera is asleep or unpowered")
        dev._count("connect")
        self.dev = dev
        self._identity = CameraIdentity(serial=dev.serial, model="HERO11 Black (simulated)",
                                        firmware="sim", interface=dev.ip)
        return self._identity

    def close(self) -> None:
        self.dev = None

    def identity(self) -> CameraIdentity | None:
        return self._identity

    def _d(self) -> SimDevice:
        if self.dev is None:
            raise CameraDisconnected(f"{self.camera_id}: not connected")
        return self.dev

    # -------------------------------------------------------------- telemetry
    def status(self) -> CameraStatus:
        d = self._d()
        with d.lock:
            d._count("status")
            now = d.clock.now()
            if d.recording and d.premature_stop_after_s is not None and d.rec_started is not None:
                if (now - d.rec_started).total_seconds() >= d.premature_stop_after_s:
                    d._finalize_recording()
                    d.events.append("premature stop")
            encoding = d.recording
            if not d.recording and d.stop_polls_left > 0:
                d.stop_polls_left -= 1
                encoding = True
            remaining = max(0, (d.capacity - d.used_bytes()) // 1024)
            sd_status = d.sd_status
            return CameraStatus(
                observed_at=now, reachable=True, encoding=encoding, busy=d.busy,
                overheating=d.overheating if d.report_overheating else None,
                sd_remaining_kb=remaining, sd_capacity_kb=d.capacity // 1024, sd_status=sd_status,
                unknown=() if d.report_overheating else ("overheating",))

    def keep_ready(self) -> None:
        d = self._d()
        d._count("keep_ready")

    def camera_time(self) -> datetime | None:
        d = self._d()
        d._count("camera_time")
        if not d.clock_offset_supported:
            return None
        return datetime.fromtimestamp(d._camera_epoch(), tz=timezone.utc)

    def sync_clock(self, when: datetime) -> bool:
        d = self._d()
        d._count("sync_clock")
        d.skew_s = 0.0
        return True

    # ---------------------------------------------------------------- control
    def start_recording(self) -> None:
        d = self._d()
        with d.lock:
            d._count("shutter")
            d.shutter_log.append("start")
            if d.reject_shutter:
                raise CommandRejected(f"{self.camera_id}: shutter rejected")
            if d.ignore_shutter:
                return  # acknowledged, but nothing happens
            if not d.recording:
                d.recording = True
                d.rec_started = d.clock.now()

    def stop_recording(self) -> None:
        d = self._d()
        with d.lock:
            d._count("shutter")
            d.shutter_log.append("stop")
            if d.recording:
                d._finalize_recording()
                d.stop_polls_left = d.stop_encoding_polls

    # ------------------------------------------------------------------ media
    def list_media(self) -> list[RemoteFile]:
        d = self._d()
        with d.lock:
            d._count("list")
            out = []
            growing = d.unsettled_lists > 0
            if growing:
                d.unsettled_lists -= 1
            for f in d.files.values():
                size: int | None = f.announced_size if f.announced_size is not None else f.size
                if growing:
                    size = int(f.size * (1 - 0.2 * (d.unsettled_lists + 1)))
                if d.unlist_size:
                    size = None
                out.append(RemoteFile(f.path, size, f.created, f.modified, f.gumi))
            if d.recording:  # in-progress file: size grows on every listing
                n = d.calls.get("list", 0)
                out.append(RemoteFile(f"{d.directory}/GX01{d.next_number:04d}.MP4", 1000 * n, None, None, None))
            return out

    def download(self, remote: RemoteFile, out: BinaryIO, *, progress: ProgressCb | None = None,
                 should_abort: AbortCheck | None = None) -> int:
        d = self._d()
        d._count("download")
        st = self.status()
        if st.encoding is not False or st.busy:
            raise CameraNotReady(f"{self.camera_id}: busy/encoding; download refused")
        f = d.files.get(remote.path)
        if f is None:
            raise CameraError(f"{remote.path} not on card", reason="not_found", retryable=False)
        d.downloads.append(remote.path)
        src = f.serve or f.src
        sent = 0
        with open(src, "rb") as fh:
            while True:
                if should_abort and should_abort():
                    raise TransferPaused("paused")
                chunk = fh.read(d.chunk_size)
                if not chunk:
                    break
                limit = d.interrupt_after.get(remote.path)
                if limit is not None and sent + len(chunk) > limit:
                    del d.interrupt_after[remote.path]
                    out.write(chunk[: max(0, limit - sent)])
                    raise CameraDisconnected(f"{self.camera_id}: USB dropped during transfer")
                out.write(chunk)
                sent += len(chunk)
                if progress:
                    progress(sent)
                if d.on_chunk:
                    d.on_chunk(remote.path, sent)
        return sent

    def delete_scope(self, remote: RemoteFile) -> list[str] | None:
        d = self._d()
        d._count("delete_scope")
        mode = d.scope_mode
        if mode == "unknown":
            return None
        if mode == "recording":
            key, _ = parse_chapter(remote.path)
            return sorted(p for p in d.files if parse_chapter(p)[0] == key)
        if mode == "extra":
            return sorted({remote.path, *d.extra_scope})
        return [remote.path]

    def delete(self, remote: RemoteFile) -> None:
        d = self._d()
        with d.lock:
            d._count("delete")
            targets = [remote.path]
            if d.scope_mode == "recording":
                key, _ = parse_chapter(remote.path)
                targets = [p for p in d.files if parse_chapter(p)[0] == key]
            for p in targets:
                if d.files.pop(p, None) is not None:
                    d.deleted.append(p)
            if d.delete_lose_response:
                d.delete_lose_response = False
                raise CameraTimeout(f"{self.camera_id}: response to delete lost")
