"""Real HERO11 adapter over the official Open GoPro Python SDK (wired / USB).

Pinned to ``open-gopro==0.22.0``; ``tests/test_acceptance.py`` verifies the
SDK signatures used here against the installed package.

Design notes
------------
* Every SDK coroutine is run on a private asyncio loop thread with a hard
  timeout (``op_timeout``); on timeout the coroutine is cancelled and
  :class:`CameraTimeout` is raised.  Nothing here can block forever.
* ``WiredGoPro.open()`` waits *without a timeout* for the camera to stop
  encoding, which would hang a restart that happens mid-recording.  The
  adapter therefore performs the same handshake steps itself (USB control,
  third-party client info, API version check) and never calls ``open()``.
  Readiness gating (encoding/busy) is done explicitly in this adapter.
* ``set_shutter`` success is only an acknowledgement.  Whether the camera is
  recording is established by :meth:`status`, polled by the caller.
* Deletion uses ``delete_file`` only.  ``delete_all_media`` / ``delete_group``
  and any format command are never referenced by this package.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, BinaryIO, Callable, Coroutine
from urllib.parse import quote

from .camera import (AbortCheck, CameraIdentity, CameraStatus, DiscoveredCamera, ProgressCb, RemoteFile,
                     parse_chapter, resolve_serial)
from .errors import (AmbiguousIdentity, CameraDisconnected, CameraError, CameraNotReady, CameraTimeout,
                     CommandRejected, TransferPaused, UnsupportedCapability, WakeRequired)
from .pathsafe import validate_remote_path

log = logging.getLogger("pottery.gopro")

MDNS_SERVICE = "_gopro-web._tcp.local."
VIDEO_SUFFIXES = (".mp4", ".mov")
CHUNK = 1024 * 1024

#: Capability matrix: documented support vs. what this adapter implements vs.
#: what only a physical test can establish.  Rendered into docs/feasibility.md.
CAPABILITY_MATRIX: list[dict[str, str]] = [
    {"capability": "discovery",
     "documented": "Open GoPro: USB cameras advertise _gopro-web._tcp over mDNS; IP is 172.2X.1YZ.51 from serial digits",
     "adapter": "mdns_discover() + resolve_serial(); explicit serial/interface; ambiguity refused",
     "physical": "mDNS on the chosen OS/USB-ethernet interface; two cameras with equal last-3 serial digits clash",
     "failure": "no match -> WakeRequired (not 'asleep' proof); several matches -> AmbiguousIdentity, no commands sent"},
    {"capability": "wired control",
     "documented": "wired_usb_control + HTTP over USB-ethernet (SDK WiredGoPro)",
     "adapter": "handshake without WiredGoPro.open() (which can block forever while encoding)",
     "physical": "splitter + 30 ft cable keep data and power working together",
     "failure": "timeouts -> CameraTimeout / CameraDisconnected with bounded retries"},
    {"capability": "readiness/status",
     "documented": "camera state statuses ENCODING(10), BUSY(8), OVERHEATING(6), SD_CARD_REMAINING(54), PRIMARY_STORAGE(33)",
     "adapter": "status(); absent statuses stay None (unknown)",
     "physical": "which statuses this HERO11 firmware actually reports",
     "failure": "unknown telemetry is shown as unknown; a timeout is never diagnosed as overheating"},
    {"capability": "shutter start/stop",
     "documented": "gopro/camera/shutter?mode=start|stop",
     "adapter": "ack + caller confirms ENCODING via status polling",
     "physical": "recording really lands on the SD card while wired",
     "failure": "ack without ENCODING -> start_unconfirmed, retried with backoff, escalated after bound"},
    {"capability": "keep-ready / keep-alive",
     "documented": "gopro/camera/keep_alive; USB control keeps a powered camera awake; USB cannot wake a sleeping camera",
     "adapter": "keep_ready() = keep_alive + wired_usb_control(ENABLE) while connected and idle",
     "physical": "whether the camera stays awake for a full day on external power; behaviour after power loss",
     "failure": "unreachable camera -> wake_required alert; no pretence that reconnecting wakes it"},
    {"capability": "clock",
     "documented": "gopro/camera/get_date_time and set_date_time",
     "adapter": "camera_time()/sync_clock(); offset + uncertainty stored per session",
     "physical": "clock domain/timezone semantics of file creation times",
     "failure": "unknown offset -> capture_time_uncertain flag in manifests"},
    {"capability": "media list / metadata",
     "documented": "gopro/media/list and gopro/media/info (size, gumi, creation time)",
     "adapter": "list_media(); size from media info, otherwise None",
     "physical": "chapter naming and sizes on HERO11 firmware in use",
     "failure": "missing size -> media is never certified or deleted"},
    {"capability": "download",
     "documented": "GET videos/DCIM/<path> (no Range support assumed)",
     "adapter": "chunked stream, abortable, restart from zero",
     "physical": "sustained USB throughput; behaviour while another client is connected",
     "failure": "busy/encoding -> CameraNotReady; interruption -> .part discarded, retried"},
    {"capability": "delete (single file)",
     "documented": "gopro/media/delete/file?path=",
     "adapter": "delete() calls delete_file only; delete_scope() assumes the whole chapter set may be affected",
     "physical": "whether deleting one chapter removes siblings; response behaviour; reuse of names",
     "failure": "unknown scope -> deletion refused; lost response -> exact-identity reconciliation"},
    {"capability": "delete all / format",
     "documented": "exists in the API",
     "adapter": "deliberately not implemented",
     "physical": "n/a",
     "failure": "no code path"},
    {"capability": "GoPro Labs (power trigger, QR timed start, motion)",
     "documented": "optional firmware; not default",
     "adapter": "not implemented; researched alternative only",
     "physical": "firmware install and power-topology tests (not performed by this software)",
     "failure": "n/a - laptop-based scheduling and motion analysis stay primary"},
]


class _LoopThread:
    """A private asyncio loop so sync callers can run SDK coroutines with timeouts."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="gopro-loop", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def call(self, coro: Coroutine[Any, Any, Any], timeout: float) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return fut.result(timeout)
        except TimeoutError as exc:  # concurrent.futures.TimeoutError is TimeoutError on 3.11
            fut.cancel()
            raise CameraTimeout(f"operation exceeded {timeout:.0f}s") from exc

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)


def mdns_discover(timeout: float = 5.0) -> list[DiscoveredCamera]:
    """Find USB-attached cameras via mDNS (the mechanism the SDK itself uses)."""
    import zeroconf

    found: dict[str, DiscoveredCamera] = {}

    class _Listener(zeroconf.ServiceListener):
        def add_service(self, zc: Any, type_: str, name: str) -> None:
            info = zc.get_service_info(type_, name, timeout=2000)
            addrs = info.parsed_addresses() if info else []
            serial = name.split(".")[0]
            found[serial] = DiscoveredCamera(serial=serial, interface=addrs[0] if addrs else None)

        def update_service(self, *_: Any) -> None: ...
        def remove_service(self, *_: Any) -> None: ...

    zc = zeroconf.Zeroconf(unicast=True)
    try:
        browser = zeroconf.ServiceBrowser(zc, MDNS_SERVICE, _Listener())
        time.sleep(timeout)
        browser.cancel()
    finally:
        zc.close()
    return sorted(found.values(), key=lambda d: d.serial)


def usb_ip_for_serial(serial: str) -> str:
    """The deterministic USB-ethernet address documented by Open GoPro."""
    from open_gopro import WiredGoPro

    return WiredGoPro._BASE_IP.format(*serial[-3:])


def map_status(state: dict[Any, Any], observed_at: datetime) -> CameraStatus:
    """Translate the SDK camera-state dict; absent keys remain unknown."""
    from open_gopro.models.constants import StatusId

    unknown: list[str] = []

    def get(sid: Any) -> Any:
        if sid in state:
            return state[sid]
        unknown.append(sid.name.lower())
        return None

    def as_bool(v: Any) -> bool | None:
        if v is None:
            return None
        try:
            return bool(int(v))
        except (TypeError, ValueError):
            return None

    def as_int(v: Any) -> int | None:
        try:
            return None if v is None else int(v)
        except (TypeError, ValueError):
            return None

    storage = as_int(get(StatusId.PRIMARY_STORAGE))
    storage_names = {-1: None, 0: "ok", 1: "full", 2: "removed", 3: "format_error", 4: "busy", 8: "swapped"}
    return CameraStatus(
        observed_at=observed_at,
        reachable=True,
        encoding=as_bool(get(StatusId.ENCODING)),
        busy=as_bool(get(StatusId.BUSY)),
        overheating=as_bool(get(StatusId.OVERHEATING)),
        sd_remaining_kb=as_int(get(StatusId.SD_CARD_REMAINING)),
        sd_capacity_kb=as_int(get(StatusId.SD_CARD_CAPACITY)),
        sd_status=storage_names.get(storage) if storage is not None else None,
        battery_percent=as_int(get(StatusId.INTERNAL_BATTERY_PERCENTAGE)),
        usb_controlled=as_bool(get(StatusId.USB_CONTROLLED)),
        unknown=tuple(unknown),
    )


class GoProWiredAdapter:
    """:class:`pottery.camera.CameraAdapter` for one HERO11 over USB."""

    def __init__(self, camera_id: str, serial: str | None = None, interface: str | None = None, *,
                 op_timeout: float = 45.0, discover: Callable[[float], list[DiscoveredCamera]] = mdns_discover,
                 gopro_factory: Callable[..., Any] | None = None,
                 now: Callable[[], datetime] | None = None) -> None:
        self.camera_id = camera_id
        self.serial = serial
        self.interface = interface
        self.op_timeout = op_timeout
        self._discover = discover
        self._factory = gopro_factory
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._loop: _LoopThread | None = None
        self._gopro: Any = None
        self._identity: CameraIdentity | None = None
        self._last_listing: list[RemoteFile] | None = None

    # -------------------------------------------------------------- plumbing
    def _call(self, coro: Coroutine[Any, Any, Any], timeout: float | None = None) -> Any:
        if self._loop is None:
            coro.close()
            raise CameraDisconnected(f"{self.camera_id}: not connected")
        try:
            return self._loop.call(coro, timeout or self.op_timeout)
        except CameraError:
            raise
        except Exception as exc:  # SDK exceptions -> typed errors
            raise self._translate(exc) from exc

    @staticmethod
    def _translate(exc: Exception) -> CameraError:
        from open_gopro.domain.exceptions import (FailedToFindDevice, GoProNotOpened, InvalidOpenGoProVersion,
                                                   ResponseTimeout)

        if isinstance(exc, FailedToFindDevice):
            return WakeRequired(str(exc) or "camera not found over USB")
        if isinstance(exc, ResponseTimeout):
            return CameraTimeout("camera did not answer HTTP request")
        if isinstance(exc, GoProNotOpened):
            return CameraDisconnected(str(exc))
        if isinstance(exc, InvalidOpenGoProVersion):
            return UnsupportedCapability(f"unsupported Open GoPro API version: {exc}")
        return CameraError(f"{type(exc).__name__}: {exc}", reason="sdk_error")

    def _check(self, resp: Any, what: str) -> Any:
        if resp is None or not getattr(resp, "ok", False):
            raise CommandRejected(f"{self.camera_id}: camera rejected {what} ({resp!r})")
        return resp

    # ----------------------------------------------------------- connection
    def connect(self) -> CameraIdentity:
        from open_gopro import WiredGoPro
        from open_gopro.models.constants import Toggle

        self.close()
        discovered = self._discover(5.0)
        if not discovered and self.serial and len(self.serial) >= 12:
            discovered = [DiscoveredCamera(self.serial, usb_ip_for_serial(self.serial), "configured")]
        match = resolve_serial(self.serial, self.interface, discovered, self.camera_id)
        self._loop = _LoopThread()
        factory = self._factory or WiredGoPro
        self._gopro = factory(match.serial, maintain_state=False)

        async def handshake() -> Any:
            g = self._gopro
            self._check(await g.http_command.wired_usb_control(control=Toggle.ENABLE), "USB control")
            await g.http_command.set_third_party_client_info()
            version = self._check(await g.http_command.get_open_gopro_api_version(), "version").data
            if version != g.version:
                raise UnsupportedCapability(f"camera speaks Open GoPro {version}, SDK expects {g.version}")
            return self._check(await g.http_command.get_camera_info(), "camera info").data

        try:
            info = self._call(handshake())
        except CameraError:
            self.close()
            raise
        reported = str(info.serial_number)
        wanted = (self.serial or "").lower()
        if wanted and not reported.lower().endswith(wanted) and reported.lower() != wanted:
            self.close()
            raise AmbiguousIdentity(
                f"{self.camera_id}: connected camera reports serial {reported}, configured {self.serial}; "
                "no commands were sent")
        self._identity = CameraIdentity(serial=reported, model=str(info.model_name),
                                        firmware=str(info.firmware_version), interface=match.interface)
        return self._identity

    def close(self) -> None:
        if self._loop is not None:
            self._loop.stop()
        self._loop = None
        self._gopro = None

    def identity(self) -> CameraIdentity | None:
        return self._identity

    # ------------------------------------------------------------- telemetry
    def status(self) -> CameraStatus:
        async def op() -> Any:
            return self._check(await self._gopro.http_command.get_camera_state(), "status").data

        return map_status(self._call(op()), self._now())

    def keep_ready(self) -> None:
        from open_gopro.models.constants import Toggle

        async def op() -> None:
            g = self._gopro
            self._check(await g.http_command.set_keep_alive(), "keep-alive")
            self._check(await g.http_command.wired_usb_control(control=Toggle.ENABLE), "USB control")

        self._call(op())

    def camera_time(self) -> datetime | None:
        """Camera wall clock as reported (naive local time read as UTC, the same
        clock domain as file creation times).  ``None`` if unparsable."""
        async def op() -> Any:
            return self._check(await self._gopro.http_command.get_date_time(), "get_date_time").data

        return parse_camera_datetime(self._call(op()))

    def sync_clock(self, when: datetime) -> bool:
        async def op() -> Any:
            return await self._gopro.http_command.set_date_time(date_time=when.replace(tzinfo=None))

        return bool(getattr(self._call(op()), "ok", False))

    # --------------------------------------------------------------- control
    def start_recording(self) -> None:
        from open_gopro.models.constants import Toggle

        async def op() -> Any:
            return await self._gopro.http_command.set_shutter(shutter=Toggle.ENABLE)

        self._check(self._call(op()), "shutter start")

    def stop_recording(self) -> None:
        from open_gopro.models.constants import Toggle

        async def op() -> Any:
            return await self._gopro.http_command.set_shutter(shutter=Toggle.DISABLE)

        self._check(self._call(op()), "shutter stop")

    # ----------------------------------------------------------------- media
    def list_media(self) -> list[RemoteFile]:
        async def op() -> list[RemoteFile]:
            http = self._gopro.http_command
            media = self._check(await http.get_media_list(), "media list").data
            out: list[RemoteFile] = []
            for item in media.files:
                path = validate_remote_path(item.filename)
                if not path.lower().endswith(VIDEO_SUFFIXES):
                    continue
                size: int | None = None
                gumi: str | None = None
                try:
                    meta = (await http.get_media_metadata(path=path))
                    if getattr(meta, "ok", False):
                        size = int(meta.data.file_size)
                        gumi = getattr(meta.data, "gumi", None)
                except Exception as exc:  # size stays unknown -> never certified
                    log.warning("metadata unavailable for %s: %s", path, exc)
                out.append(RemoteFile(path=path, size=size, created=_to_int(item.creation_timestamp),
                                      modified=_to_int(item.modified_time), gumi=gumi,
                                      group_id=getattr(item, "group_id", None)))
            return out

        listing = self._call(op(), timeout=self.op_timeout * 4)
        self._last_listing = listing
        return listing

    def download(self, remote: RemoteFile, out: BinaryIO, *, progress: ProgressCb | None = None,
                 should_abort: AbortCheck | None = None) -> int:
        """Stream one file; refuses while the camera is encoding/busy/unknown."""
        validate_remote_path(remote.path)
        st = self.status()
        if st.encoding is not False or st.busy is True:
            raise CameraNotReady(f"{self.camera_id}: not ready for download "
                                 f"(encoding={st.encoding}, busy={st.busy})")
        g = self._gopro
        url = f"{g._base_url}videos/DCIM/{quote(remote.path)}"
        total = 0
        try:
            with g._requests_session.get(url, stream=True, timeout=(10, 30)) as resp:
                resp.raise_for_status()
                for chunk in resp.iter_content(chunk_size=CHUNK):
                    if should_abort and should_abort():
                        raise TransferPaused("transfer paused so the camera can be controlled")
                    out.write(chunk)
                    total += len(chunk)
                    if progress:
                        progress(total)
        except CameraError:
            raise
        except OSError:
            raise
        except Exception as exc:
            raise CameraDisconnected(f"{self.camera_id}: download interrupted: {exc}") from exc
        return total

    def delete_scope(self, remote: RemoteFile) -> list[str] | None:
        """Paths a ``delete_file`` of ``remote`` may remove.

        Chapters of one recording are treated as a unit (conservative: the
        firmware's chapter-group semantics are *unverified*).  Grouped items
        (bursts/timelapses) and files absent from the latest listing give
        ``None`` (= unknown, deletion refused).
        """
        listing = self._last_listing
        if listing is None:
            return None
        current = next((f for f in listing if f.path == remote.path), None)
        if current is None or current.group_id:
            return None
        key, _ = parse_chapter(remote.path)
        if key is None:
            return [remote.path]
        return sorted(f.path for f in listing if parse_chapter(f.path)[0] == key)

    def delete(self, remote: RemoteFile) -> None:
        validate_remote_path(remote.path)

        async def op() -> Any:
            return await self._gopro.http_command.delete_file(path=remote.path)

        self._check(self._call(op()), "delete file")


def parse_camera_datetime(value: Any) -> datetime | None:
    """The installed SDK returns the raw JSON (``{"date": "2026_11_18", "time": "9_5_3", ...}``)."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    try:
        y, mo, d = (int(x) for x in str(value["date"]).split("_"))
        h, mi, sec = (int(x) for x in str(value["time"]).split("_"))
        return datetime(y, mo, d, h, mi, sec, tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
