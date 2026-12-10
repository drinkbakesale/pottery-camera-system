"""Shared helpers for the acceptance tests (production code under test lives
in ``pottery``; nothing here re-implements business logic)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pottery.clock import UTC, parse_iso
from pottery.demo import SimEnv, build_env
from pottery.faults import FaultInjector
from pottery.simulator import SimRecording
from pottery.synth import Scene, make_video

BOISE = ZoneInfo("America/Boise")


def sha(path: Path | str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def local(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=BOISE)


def make_env(tmp: Path, media: dict[str, Path], n: int = 1, **kw: Any) -> SimEnv:
    kw.setdefault("start_local", local(2026, 11, 16, 9, 0, 0))
    return build_env(tmp, n, media=media, **kw)


def work_day(env: SimEnv, hours: float = 8.0) -> None:
    """Scheduled start (already inside the window), 'record', scheduled stop."""
    env.service.tick()
    env.clock.advance(hours * 3600)
    env.service.tick()


def pending_jobs(env: SimEnv) -> list[dict[str, Any]]:
    return [j for j in env.store.jobs() if j["state"] in ("pending", "running")]


def process(env: SimEnv, rounds: int = 12, step_s: float = 700.0) -> None:
    """Run jobs; if only delayed retries remain, advance the clock and go on."""
    for _ in range(rounds):
        env.service.run_until_idle()
        if not pending_jobs(env):
            return
        env.clock.advance(step_s)
    env.service.run_until_idle()


def restart(env: SimEnv, **kw: Any) -> Any:
    svc = env.new_service(**kw)
    svc.start()
    return svc


def plan_chapters(*chapters: tuple[Path, float], gaps: list[float] | None = None) -> SimRecording:
    return SimRecording(chapters=list(chapters), gaps_s=gaps or [])


def by_state(env: SimEnv, state: str) -> list[dict[str, Any]]:
    return env.store.all("SELECT * FROM media WHERE state=? ORDER BY media_id", state)


def all_media(env: SimEnv) -> list[dict[str, Any]]:
    return env.store.all("SELECT * FROM media ORDER BY camera_id, recording_key, chapter")


def manifests(env: SimEnv) -> list[dict[str, Any]]:
    root = env.cfg_mgr.paths()["clips_root"]
    out = []
    for p in sorted(root.rglob("Clip_*.json")):
        out.append(json.loads(p.read_text()))
    return out


def clip_files(env: SimEnv) -> list[Path]:
    root = env.cfg_mgr.paths()["clips_root"]
    return sorted(root.rglob("*.mp4")) if root.exists() else []


def tree_snapshot(root: Path) -> dict[str, str]:
    """relative path -> sha256 for every file under ``root``."""
    if not root.exists():
        return {}
    return {str(p.relative_to(root)): sha(p) for p in sorted(root.rglob("*")) if p.is_file()}


def utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=UTC)


__all__ = [n for n in dir() if not n.startswith("_")]
