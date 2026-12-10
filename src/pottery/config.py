"""Validated configuration.

The config file (JSON) is the single source of truth for every setting the
dashboard can edit.  Updates are validated as a whole *before* anything is
written; an invalid update raises :class:`ConfigError` and leaves both the
in-memory config and the file untouched (atomic replace on success).
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ConfigError
from .pathsafe import safe_name

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True)
class CameraConfig:
    id: str
    name: str
    serial: str | None = None
    interface: str | None = None
    enabled: bool = True
    sensitivity: float = 5.0
    roi: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)

    @property
    def dir_name(self) -> str:
        return safe_name(self.name, fallback=self.id)


@dataclass(frozen=True)
class Window:
    start: str  # "HH:MM"
    end: str  # "HH:MM"; <= start means it ends the next day (overnight)

    def start_time(self) -> dtime:
        return dtime.fromisoformat(self.start)

    def end_time(self) -> dtime:
        return dtime.fromisoformat(self.end)


@dataclass(frozen=True)
class MotionConfig:
    sample_fps: float = 2.0
    analysis_width: int = 320
    blur_kernel: int = 5
    min_on_samples: int = 2  # consecutive active samples to enter activity
    hold_samples: int = 2  # consecutive quiet samples to leave activity


@dataclass(frozen=True)
class ClipConfig:
    pre_s: float = 10.0
    post_s: float = 20.0
    merge_gap_s: float = 5.0
    minimum_s: float = 1.0
    mode: str = "copy"  # "copy" (lossless, GOP aligned) | "reencode" (explicit opt-in)
    chapter_gap_tolerance_s: float = 5.0


@dataclass(frozen=True)
class PathsConfig:
    state_dir: str = "state"
    ingest_root: str = "ingest"
    backup_root: str = "backup"
    clips_root: str = "Pottery Content"


@dataclass(frozen=True)
class RetryConfig:
    max_attempts: int = 5
    base_s: float = 30.0
    max_s: float = 900.0


@dataclass(frozen=True)
class ControlConfig:
    poll_interval_s: float = 1.0
    confirm_polls: int = 10
    settle_polls: int = 20
    keep_ready_interval_s: float = 60.0
    tick_interval_s: float = 5.0
    max_premature_stops: int = 3
    telemetry_stale_s: float = 30.0
    sync_camera_clock: bool = False
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    decode_check: str = "full"  # "full" decodes every frame; "off" is rejected
    lease_s: float = 900.0


@dataclass(frozen=True)
class Config:
    timezone: str = "America/Boise"
    automatic_recording: bool = True
    cameras: tuple[CameraConfig, ...] = ()
    schedule: dict[str, tuple[Window, ...]] = field(default_factory=dict)
    motion: MotionConfig = MotionConfig()
    clips: ClipConfig = ClipConfig()
    paths: PathsConfig = PathsConfig()
    retry: RetryConfig = RetryConfig()
    control: ControlConfig = ControlConfig()
    reserve_free_gb: float = 20.0
    retention_days: float = 14.0
    cleanup_enabled: bool = False

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def camera(self, camera_id: str) -> CameraConfig:
        for cam in self.cameras:
            if cam.id == camera_id:
                return cam
        raise KeyError(camera_id)

    @property
    def enabled_cameras(self) -> tuple[CameraConfig, ...]:
        return tuple(c for c in self.cameras if c.enabled)

    @property
    def reserve_bytes(self) -> int:
        return int(self.reserve_free_gb * 1e9)

    def analysis_settings(self, cam: CameraConfig) -> dict[str, Any]:
        """Everything that changes what the analyzer/extractor would produce."""
        return {
            "algorithm": "framediff-v1",
            "sensitivity": cam.sensitivity,
            "roi": list(cam.roi),
            "motion": _asdict(self.motion),
        }

    def clip_settings(self) -> dict[str, Any]:
        return {"pre": self.clips.pre_s, "post": self.clips.post_s, "gap": self.clips.merge_gap_s,
                "minimum": self.clips.minimum_s, "mode": self.clips.mode,
                "chapter_gap_tolerance_s": self.clips.chapter_gap_tolerance_s}

    def to_dict(self) -> dict[str, Any]:
        return {
            "timezone": self.timezone,
            "automatic_recording": self.automatic_recording,
            "cameras": [_asdict(c) | {"roi": list(c.roi)} for c in self.cameras],
            "schedule": {d: [_asdict(w) for w in self.schedule.get(d, ())] for d in WEEKDAYS},
            "motion": _asdict(self.motion),
            "clips": _asdict(self.clips),
            "paths": _asdict(self.paths),
            "retry": _asdict(self.retry),
            "control": _asdict(self.control),
            "reserve_free_gb": self.reserve_free_gb,
            "retention_days": self.retention_days,
            "cleanup_enabled": self.cleanup_enabled,
        }


def _asdict(obj: Any) -> dict[str, Any]:
    return {k: getattr(obj, k) for k in obj.__dataclass_fields__}


# ----------------------------------------------------------------- validation

def _num(value: Any, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number, got {value!r}")
    if not (lo <= value <= hi):
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {value}")
    return float(value)


def _int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer, got {value!r}")
    if not (lo <= value <= hi):
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {value}")
    return value


def _bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be true or false, got {value!r}")
    return value


def _str(value: Any, name: str, max_len: int = 200) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ConfigError(f"{name} must be a non-empty string up to {max_len} chars")
    if any(ord(c) < 32 for c in value):
        raise ConfigError(f"{name} contains control characters")
    return value


def _check_keys(data: dict, allowed: set[str], where: str) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise ConfigError(f"unknown setting(s) in {where}: {sorted(unknown)}")


def _section(data: Any, name: str) -> dict:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{name} must be an object")
    return data


def _parse_camera(raw: Any, idx: int) -> CameraConfig:
    where = f"cameras[{idx}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be an object")
    _check_keys(raw, {"id", "name", "serial", "interface", "enabled", "sensitivity", "roi"}, where)
    cid = _str(raw.get("id"), f"{where}.id", 32)
    if not _ID_RE.match(cid):
        raise ConfigError(f"{where}.id must match {_ID_RE.pattern}")
    name = _str(raw.get("name", cid), f"{where}.name", 64)
    serial = raw.get("serial")
    if serial is not None:
        serial = _str(serial, f"{where}.serial", 32)
        if not re.fullmatch(r"[A-Za-z0-9]{3,32}", serial):
            raise ConfigError(f"{where}.serial must be 3-32 alphanumerics (full serial preferred)")
    iface = raw.get("interface")
    if iface is not None:
        iface = _str(iface, f"{where}.interface", 64)
    roi_raw = raw.get("roi", [0.0, 0.0, 1.0, 1.0])
    if not isinstance(roi_raw, (list, tuple)) or len(roi_raw) != 4:
        raise ConfigError(f"{where}.roi must be [x0, y0, x1, y1] fractions")
    roi = tuple(_num(v, f"{where}.roi", 0.0, 1.0) for v in roi_raw)
    if roi[2] - roi[0] < 0.02 or roi[3] - roi[1] < 0.02:
        raise ConfigError(f"{where}.roi must have x1>x0 and y1>y0 with at least 2% extent")
    return CameraConfig(
        id=cid, name=name, serial=serial, interface=iface,
        enabled=_bool(raw.get("enabled", True), f"{where}.enabled"),
        sensitivity=_num(raw.get("sensitivity", 5.0), f"{where}.sensitivity", 1.0, 10.0),
        roi=roi,  # type: ignore[arg-type]
    )


def _parse_schedule(raw: Any) -> dict[str, tuple[Window, ...]]:
    raw = _section(raw, "schedule")
    _check_keys(raw, set(WEEKDAYS), "schedule")
    out: dict[str, tuple[Window, ...]] = {}
    for day in WEEKDAYS:
        windows = []
        entries = raw.get(day, [])
        if not isinstance(entries, list):
            raise ConfigError(f"schedule.{day} must be a list of windows")
        for i, w in enumerate(entries):
            where = f"schedule.{day}[{i}]"
            if not isinstance(w, dict):
                raise ConfigError(f"{where} must be an object")
            _check_keys(w, {"start", "end"}, where)
            for key in ("start", "end"):
                if not isinstance(w.get(key), str) or not _HHMM.match(w[key]):
                    raise ConfigError(f"{where}.{key} must be HH:MM (24h), got {w.get(key)!r}")
            if w["start"] == w["end"]:
                raise ConfigError(f"{where} start and end are equal")
            windows.append(Window(w["start"], w["end"]))
        out[day] = tuple(windows)
    _check_no_overlap(out)
    return out


def _check_no_overlap(schedule: dict[str, tuple[Window, ...]]) -> None:
    base = datetime(2024, 1, 1)  # a Monday, arbitrary reference week
    spans: list[tuple[datetime, datetime, str]] = []
    for offset, day in enumerate(WEEKDAYS):
        for w in schedule.get(day, ()):
            start = datetime.combine((base + timedelta(days=offset)).date(), w.start_time())
            end = datetime.combine((base + timedelta(days=offset)).date(), w.end_time())
            if end <= start:
                end += timedelta(days=1)
            spans.append((start, end, f"{day} {w.start}-{w.end}"))
    week = timedelta(days=7)
    spans += [(s + week, e + week, n) for s, e, n in spans]  # wrap Sunday-night overnight windows
    spans.sort()
    for (s1, e1, n1), (s2, e2, n2) in zip(spans, spans[1:]):
        if s2 < e1 and n1 != n2:
            raise ConfigError(f"schedule windows overlap: {n1} and {n2}")


def parse_config(data: Any, base_dir: Path | None = None) -> Config:
    """Validate a raw dict into a :class:`Config` (raises ConfigError)."""
    if not isinstance(data, dict):
        raise ConfigError("config must be a JSON object")
    _check_keys(data, {"timezone", "automatic_recording", "cameras", "schedule", "motion", "clips",
                       "paths", "retry", "control", "reserve_free_gb", "retention_days",
                       "cleanup_enabled"}, "config")
    tzname = _str(data.get("timezone", "America/Boise"), "timezone", 64)
    try:
        ZoneInfo(tzname)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ConfigError(f"unknown timezone {tzname!r}") from exc

    cams_raw = data.get("cameras", [])
    if not isinstance(cams_raw, list) or len(cams_raw) > 3:
        raise ConfigError("cameras must be a list of at most 3 cameras")
    cameras = tuple(_parse_camera(c, i) for i, c in enumerate(cams_raw))
    if len({c.id for c in cameras}) != len(cameras):
        raise ConfigError("camera ids must be unique")
    if len({c.dir_name.lower() for c in cameras}) != len(cameras):
        raise ConfigError("camera names must stay distinct after filesystem sanitizing")
    serials = [c.serial.lower() for c in cameras if c.serial]
    if len(set(serials)) != len(serials):
        raise ConfigError("camera serials must be unique")

    m = _section(data.get("motion"), "motion")
    _check_keys(m, set(MotionConfig.__dataclass_fields__), "motion")
    motion = MotionConfig(
        sample_fps=_num(m.get("sample_fps", 2.0), "motion.sample_fps", 0.2, 10.0),
        analysis_width=_int(m.get("analysis_width", 320), "motion.analysis_width", 64, 1280),
        blur_kernel=_int(m.get("blur_kernel", 5), "motion.blur_kernel", 1, 15),
        min_on_samples=_int(m.get("min_on_samples", 2), "motion.min_on_samples", 1, 10),
        hold_samples=_int(m.get("hold_samples", 2), "motion.hold_samples", 1, 20),
    )
    if motion.blur_kernel % 2 == 0:
        raise ConfigError("motion.blur_kernel must be odd")

    c = _section(data.get("clips"), "clips")
    _check_keys(c, set(ClipConfig.__dataclass_fields__), "clips")
    mode = c.get("mode", "copy")
    if mode not in ("copy", "reencode"):
        raise ConfigError("clips.mode must be 'copy' or 'reencode'")
    clips = ClipConfig(
        pre_s=_num(c.get("pre_s", 10.0), "clips.pre_s", 0, 600),
        post_s=_num(c.get("post_s", 20.0), "clips.post_s", 0, 600),
        merge_gap_s=_num(c.get("merge_gap_s", 5.0), "clips.merge_gap_s", 0, 3600),
        minimum_s=_num(c.get("minimum_s", 1.0), "clips.minimum_s", 0, 600),
        mode=mode,
        chapter_gap_tolerance_s=_num(c.get("chapter_gap_tolerance_s", 5.0),
                                     "clips.chapter_gap_tolerance_s", 0, 600),
    )

    p = _section(data.get("paths"), "paths")
    _check_keys(p, set(PathsConfig.__dataclass_fields__), "paths")
    paths = PathsConfig(**{k: _str(p.get(k, getattr(PathsConfig(), k)), f"paths.{k}", 500)
                           for k in PathsConfig.__dataclass_fields__})
    _check_paths(paths, base_dir)

    r = _section(data.get("retry"), "retry")
    _check_keys(r, set(RetryConfig.__dataclass_fields__), "retry")
    retry = RetryConfig(
        max_attempts=_int(r.get("max_attempts", 5), "retry.max_attempts", 1, 50),
        base_s=_num(r.get("base_s", 30.0), "retry.base_s", 0, 86400),
        max_s=_num(r.get("max_s", 900.0), "retry.max_s", 0, 86400 * 7),
    )
    if retry.max_s < retry.base_s:
        raise ConfigError("retry.max_s must be >= retry.base_s")

    k = _section(data.get("control"), "control")
    _check_keys(k, set(ControlConfig.__dataclass_fields__), "control")
    d = ControlConfig()
    control = ControlConfig(
        poll_interval_s=_num(k.get("poll_interval_s", d.poll_interval_s), "control.poll_interval_s", 0, 60),
        confirm_polls=_int(k.get("confirm_polls", d.confirm_polls), "control.confirm_polls", 1, 600),
        settle_polls=_int(k.get("settle_polls", d.settle_polls), "control.settle_polls", 2, 3600),
        keep_ready_interval_s=_num(k.get("keep_ready_interval_s", d.keep_ready_interval_s),
                                   "control.keep_ready_interval_s", 1, 3600),
        tick_interval_s=_num(k.get("tick_interval_s", d.tick_interval_s), "control.tick_interval_s", 0.1, 3600),
        max_premature_stops=_int(k.get("max_premature_stops", d.max_premature_stops),
                                 "control.max_premature_stops", 0, 100),
        telemetry_stale_s=_num(k.get("telemetry_stale_s", d.telemetry_stale_s),
                               "control.telemetry_stale_s", 1, 86400),
        sync_camera_clock=_bool(k.get("sync_camera_clock", d.sync_camera_clock), "control.sync_camera_clock"),
        ffmpeg_bin=_str(k.get("ffmpeg_bin", d.ffmpeg_bin), "control.ffmpeg_bin", 500),
        ffprobe_bin=_str(k.get("ffprobe_bin", d.ffprobe_bin), "control.ffprobe_bin", 500),
        decode_check=k.get("decode_check", "full"),
        lease_s=_num(k.get("lease_s", d.lease_s), "control.lease_s", 5, 86400),
    )
    if control.decode_check != "full":
        raise ConfigError("control.decode_check must be 'full' (decode validation cannot be disabled)")

    return Config(
        timezone=tzname,
        automatic_recording=_bool(data.get("automatic_recording", True), "automatic_recording"),
        cameras=cameras,
        schedule=_parse_schedule(data.get("schedule")),
        motion=motion, clips=clips, paths=paths, retry=retry, control=control,
        reserve_free_gb=_num(data.get("reserve_free_gb", 20.0), "reserve_free_gb", 0, 1e6),
        retention_days=_num(data.get("retention_days", 14.0), "retention_days", 0, 3650),
        cleanup_enabled=_bool(data.get("cleanup_enabled", False), "cleanup_enabled"),
    )


def _resolve(base: Path | None, value: str) -> Path:
    p = Path(value).expanduser()
    if not p.is_absolute() and base is not None:
        p = base / p
    return p.resolve()


def _check_paths(paths: PathsConfig, base: Path | None) -> None:
    roots = {k: _resolve(base, getattr(paths, k)) for k in PathsConfig.__dataclass_fields__}
    names = list(roots)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            ra, rb = roots[a], roots[b]
            if ra == rb or ra in rb.parents or rb in ra.parents:
                raise ConfigError(f"paths.{a} and paths.{b} must be distinct, non-nested directories")


def resolved_paths(config: Config, base_dir: Path | None) -> dict[str, Path]:
    return {k: _resolve(base_dir, getattr(config.paths, k)) for k in PathsConfig.__dataclass_fields__}


def default_schedule() -> dict[str, list[dict[str, str]]]:
    day = [{"start": "09:00", "end": "17:00"}]
    return {"mon": day, "tue": day, "wed": day, "thu": day, "fri": day, "sat": [], "sun": []}


# --------------------------------------------------------------------- manager

def _deep_merge(base: Any, patch: Any) -> Any:
    if isinstance(base, dict) and isinstance(patch, dict):
        out = dict(base)
        for k, v in patch.items():
            out[k] = _deep_merge(base.get(k), v) if k in base else copy.deepcopy(v)
        return out
    return copy.deepcopy(patch)


class ConfigManager:
    """Owns the config file; validated, atomic, thread-safe updates."""

    def __init__(self, path: Path | str, raw: dict[str, Any], config: Config):
        self.path = Path(path)
        self._raw = raw
        self._config = config
        self._lock = threading.RLock()
        self.last_error: str | None = None
        self.version = 1

    @classmethod
    def load(cls, path: Path | str) -> "ConfigManager":
        path = Path(path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ConfigError(f"config file not found: {path}") from exc
        except json.JSONDecodeError as exc:
            raise ConfigError(f"config file is not valid JSON: {exc}") from exc
        config = parse_config(raw, path.parent)
        return cls(path, raw, config)

    @classmethod
    def create(cls, path: Path | str, raw: dict[str, Any]) -> "ConfigManager":
        """Validate ``raw`` and write it as a new config file."""
        path = Path(path)
        config = parse_config(raw, path.parent)
        mgr = cls(path, copy.deepcopy(raw), config)
        mgr._write(raw)
        return mgr

    @property
    def config(self) -> Config:
        with self._lock:
            return self._config

    @property
    def base_dir(self) -> Path:
        return self.path.parent

    def paths(self) -> dict[str, Path]:
        return resolved_paths(self.config, self.base_dir)

    def raw(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._raw)

    def update(self, patch: dict[str, Any]) -> Config:
        """Apply ``patch`` (deep-merged; lists replace) after full validation."""
        with self._lock:
            candidate = _deep_merge(self._raw, patch)
            try:
                config = parse_config(candidate, self.base_dir)
            except ConfigError as exc:
                self.last_error = str(exc)
                raise
            self._write(candidate)
            self._raw, self._config = candidate, config
            self.version += 1
            self.last_error = None
            return config

    def replace_section(self, key: str, value: Any) -> Config:
        with self._lock:
            candidate = copy.deepcopy(self._raw)
            candidate[key] = value
            try:
                config = parse_config(candidate, self.base_dir)
            except ConfigError as exc:
                self.last_error = str(exc)
                raise
            self._write(candidate)
            self._raw, self._config = candidate, config
            self.version += 1
            self.last_error = None
            return config

    def reload(self) -> bool:
        """Pick up manual edits; an invalid file keeps the previous config."""
        with self._lock:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                config = parse_config(raw, self.base_dir)
            except (OSError, json.JSONDecodeError, ConfigError) as exc:
                self.last_error = f"ignored invalid config file: {exc}"
                return False
            if raw != self._raw:
                self._raw, self._config = raw, config
                self.version += 1
            self.last_error = None
            return True

    def _write(self, raw: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        data = json.dumps(raw, indent=2, sort_keys=False) + "\n"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
