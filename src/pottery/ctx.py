"""Shared runtime context: config, store, clock, fault hooks, camera pool."""

from __future__ import annotations

import errno
import shutil
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from .camera import CameraAdapter
from .clock import Clock
from .config import CameraConfig, Config, ConfigManager
from .errors import CameraDisconnected, CameraError, CameraTimeout, Deferred, ResourceExhausted
from .faults import NO_FAULTS, FaultInjector
from .media import MediaTools
from .schedule import Desired, desired_state
from .store import Store

AdapterFactory = Callable[[CameraConfig], CameraAdapter]


class CameraPool:
    """Adapters, one lock per camera, and a 'pause transfers' flag per camera.

    The lock serialises camera operations *per camera* (the other cameras are
    unaffected).  CPU-heavy work (analysis, extraction, hashing) never runs
    while a camera lock is held -- only the transfer itself does, and control
    can interrupt it via the pause flag.
    """

    def __init__(self, factory: AdapterFactory):
        self._factory = factory
        self._adapters: dict[str, tuple[CameraConfig, CameraAdapter]] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._pause: dict[str, threading.Event] = {}
        self._connected: dict[str, bool] = {}
        self._guard = threading.Lock()

    def _lock_for(self, cid: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(cid, threading.RLock())

    def pause_event(self, cid: str) -> threading.Event:
        with self._guard:
            return self._pause.setdefault(cid, threading.Event())

    def adapter(self, cam: CameraConfig) -> CameraAdapter:
        with self._guard:
            held = self._adapters.get(cam.id)
            if held is None or (held[0].serial, held[0].interface) != (cam.serial, cam.interface):
                if held is not None:
                    try:
                        held[1].close()
                    except Exception:  # noqa: BLE001 - best effort
                        pass
                held = (cam, self._factory(cam))
                self._adapters[cam.id] = held
                self._connected[cam.id] = False
            return held[1]

    def invalidate(self, cid: str) -> None:
        with self._guard:
            self._connected[cid] = False

    def ensure_connected(self, cam: CameraConfig) -> CameraAdapter:
        ad = self.adapter(cam)
        if not self._connected.get(cam.id):
            ad.connect()
            self._connected[cam.id] = True
        return ad

    @contextmanager
    def exclusive(self, cam: CameraConfig, *, timeout: float = 30.0, interrupt_transfer: bool = False,
                  ) -> Iterator[CameraAdapter]:
        """Hold the camera lock.  ``interrupt_transfer`` asks a running download
        to abort so control commands are not queued behind a long transfer."""
        lock = self._lock_for(cam.id)
        pause = self.pause_event(cam.id)
        if interrupt_transfer:
            pause.set()
        got = lock.acquire(timeout=timeout)
        try:
            if not got:
                raise Deferred(f"camera {cam.id} is busy", 15.0)
            if interrupt_transfer:
                pause.clear()
            try:
                yield self.ensure_connected(cam)
            except (CameraDisconnected, CameraTimeout):
                self.invalidate(cam.id)
                raise
        finally:
            if got:
                lock.release()
            if interrupt_transfer:
                pause.clear()

    def close(self) -> None:
        for _, ad in list(self._adapters.values()):
            try:
                ad.close()
            except Exception:  # noqa: BLE001
                pass


def default_disk_free(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


@dataclass
class Context:
    cfg_mgr: ConfigManager
    store: Store
    clock: Clock
    pool: CameraPool
    tools: MediaTools
    faults: FaultInjector = NO_FAULTS
    disk_free: Callable[[Path], int] = default_disk_free
    owner: str = "service"
    heartbeat: Callable[[], None] = field(default=lambda: None)
    #: unique token of the running job's lease (used to keep temp files per-owner)
    job_token: Callable[[], str] = field(default=lambda: "local")

    @property
    def cfg(self) -> Config:
        return self.cfg_mgr.config

    @property
    def paths(self) -> dict[str, Path]:
        return self.cfg_mgr.paths()

    def desired(self, cam: CameraConfig) -> Desired:
        return desired_state(self.cfg, self.store.overrides(), cam.id, self.clock.now())

    def ensure_space(self, path: Path, needed: int, what: str) -> None:
        """Raise :class:`ResourceExhausted` unless ``needed`` bytes fit while
        keeping the configured reserve free.  Nothing is ever purged to make room."""
        free = self.disk_free(path)
        if free - needed < self.cfg.reserve_bytes:
            raise ResourceExhausted(
                f"{what}: need {needed} bytes but only {free} free with a {self.cfg.reserve_bytes} byte reserve "
                f"at {path}")


def translate_oserror(exc: OSError, what: str) -> Exception:
    """Disk-full becomes a pausing resource error; other OS errors pass through."""
    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return ResourceExhausted(f"{what}: disk full ({exc})")
    return exc
