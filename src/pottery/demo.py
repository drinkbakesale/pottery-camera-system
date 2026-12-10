"""Simulation harness: the *production* :class:`Service` wired to simulated
cameras, a manual (accelerated) clock and generated real video.

Used by ``pottery demo`` and by the acceptance tests so that scenarios run the
real scheduler, store, ingest, analysis, extraction and cleanup code -- only
the camera hardware and wall-clock time are replaced.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .camera import CameraAdapter
from .clock import ManualClock
from .config import ConfigManager, default_schedule
from .faults import NO_FAULTS, FaultInjector
from .media import MediaTools
from .service import Service
from .simulator import SimAdapter, SimBus, SimDevice, SimRecording
from .store import Store
from .synth import Scene, make_video

SERIALS = ["C3501324000111", "C3501324000222", "C3501324000333"]
NAMES = ["Camera 1 - Wheel", "Camera 2 - Overhead", "Camera 3 - Workbench"]


@dataclass
class SimEnv:
    workdir: Path
    clock: ManualClock
    bus: SimBus
    cfg_mgr: ConfigManager
    store: Store
    service: Service
    cams: list[str]
    media: dict[str, Path] = field(default_factory=dict)
    tz: ZoneInfo = ZoneInfo("America/Boise")

    def device(self, cam_id: str) -> SimDevice:
        serial = next(c.serial for c in self.cfg_mgr.config.cameras if c.id == cam_id)
        return self.bus.devices[serial]

    def new_service(self, **kw: Any) -> Service:
        """A fresh service + fresh SQLite connection (simulates a restart)."""
        self.store.close()
        self.store = Store(self.workdir / "state" / "pottery.sqlite", self.clock)
        cfg_mgr = ConfigManager.load(self.workdir / "config.json")
        self.cfg_mgr = cfg_mgr
        self.service = Service(cfg_mgr, self.store, self.adapter_factory, clock=self.clock, **kw)
        return self.service

    def adapter_factory(self, cam: Any) -> CameraAdapter:
        return SimAdapter(cam.id, self.bus, cam.serial, cam.interface)


def base_config(workdir: Path, n_cameras: int, tz: str = "America/Boise", **overrides: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "timezone": tz, "automatic_recording": True,
        "cameras": [{"id": f"cam{i + 1}", "name": NAMES[i], "serial": SERIALS[i], "sensitivity": 5.0}
                    for i in range(n_cameras)],
        "schedule": default_schedule(),
        "paths": {"state_dir": "state", "ingest_root": "ingest", "backup_root": "backup",
                  "clips_root": "Pottery Content"},
        "reserve_free_gb": 0, "retention_days": 14, "cleanup_enabled": False,
        "retry": {"max_attempts": 3, "base_s": 30, "max_s": 600},
        "control": {"poll_interval_s": 1.0, "confirm_polls": 5, "settle_polls": 12},
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k] = cfg[k] | v
        else:
            cfg[k] = v
    return cfg


def make_media(workdir: Path, kinds: tuple[str, ...] = ("active", "quiet"), seconds: int = 60) -> dict[str, Path]:
    """Real H.264+AAC clips: ``active`` has movement in [20,40); ``quiet`` has none."""
    d = workdir / "_media"
    out = {}
    for kind in kinds:
        p = d / f"{kind}.mp4"
        if not p.exists():
            scene = Scene("patch") if kind == "active" else Scene("static")
            make_video(p, scene, seconds=seconds, audio=True)
        out[kind] = p
    return out


def build_env(workdir: Path, n_cameras: int = 1, *, start_local: datetime | None = None,
              tz: str = "America/Boise", config: dict[str, Any] | None = None,
              plan: Callable[[int, dict[str, Path]], list[SimRecording]] | None = None,
              faults: FaultInjector = NO_FAULTS, tools: MediaTools | None = None,
              disk_free: Callable[..., int] | None = None, media: dict[str, Path] | None = None,
              **cfg_overrides: Any) -> SimEnv:
    workdir.mkdir(parents=True, exist_ok=True)
    zone = ZoneInfo(tz)
    start = start_local or datetime(2026, 11, 16, 8, 59, tzinfo=zone)  # a Monday
    clock = ManualClock(start)
    media = media or make_media(workdir)
    raw = config or base_config(workdir, n_cameras, tz, **cfg_overrides)
    cfg_mgr = ConfigManager.create(workdir / "config.json", copy.deepcopy(raw))
    store = Store(workdir / "state" / "pottery.sqlite", clock)
    bus = SimBus()
    for i, cam in enumerate(cfg_mgr.config.cameras):
        recs = plan(i, media) if plan else [
            SimRecording(chapters=[(media["active"], 60.0), (media["active"], 60.0)])]
        bus.attach(SimDevice(cam.serial or SERIALS[i], clock, plan=recs))
    kw: dict[str, Any] = {"faults": faults}
    if tools is not None:
        kw["tools"] = tools
    if disk_free is not None:
        kw["disk_free"] = disk_free
    env = SimEnv(workdir, clock, bus, cfg_mgr, store, None, [c.id for c in cfg_mgr.config.cameras],  # type: ignore[arg-type]
                 media, zone)
    env.service = Service(cfg_mgr, store, env.adapter_factory, clock=clock, **kw)
    return env


def run_recording_day(env: SimEnv, hours: float = 8.0) -> None:
    """Start at the scheduled time, 'record' for ``hours`` (instant), stop."""
    env.service.tick()
    env.clock.advance(hours * 3600)
    env.service.tick()


def summarize(env: SimEnv) -> dict[str, Any]:
    snap = env.service.snapshot()
    clips_root = env.cfg_mgr.paths()["clips_root"]
    files = sorted(str(p.relative_to(clips_root)) for p in clips_root.rglob("*.mp4")) if clips_root.exists() else []
    return {"cameras": [{k: c[k] for k in ("name", "requested", "observed")} for c in snap["cameras"]],
            "media": snap["media_counts"], "clips": snap["clips"], "alerts": [a["message"] for a in snap["alerts"]],
            "clip_files": files}
