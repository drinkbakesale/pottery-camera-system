"""Deterministic synthetic video for tests, the simulator and ``pottery demo``.

These are *controlled signals*, not pottery footage: results on them describe
algorithm behaviour only.  Every scene is fully determined by its parameters
and seed, and is encoded with real FFmpeg (known GOP, optional audio).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

W, H = 640, 360


def _background() -> np.ndarray:
    x = np.linspace(70, 130, W, dtype=np.float32)[None, :]
    y = np.linspace(0, 20, H, dtype=np.float32)[:, None]
    bg = x + y
    # fixed texture so the scene is not trivially flat
    rng = np.random.default_rng(7)
    blocks = rng.integers(-12, 13, size=(H // 40, W // 40)).astype(np.float32)
    bg += np.kron(blocks, np.ones((40, 40), dtype=np.float32))
    return bg


@dataclass
class Scene:
    """A 640x360 scene.  ``frame(i, fps)`` returns a uint8 grayscale image."""

    kind: str = "static"  # static | patch | noise | ramp
    active: tuple[float, float] = (20.0, 40.0)
    patch_xy: tuple[int, int] = (360, 150)  # top-left start of the 24x24 patch
    patch_size: int = 24
    patch_value: int = 235
    step_px: int = 4
    step_s: float = 0.5
    noise_amp: int = 2
    seed: int = 1234
    ramp_base: float = 80.0
    ramp_peak: float = 40.0  # added to ramp_base at the midpoint: 80 -> 120 -> 80
    ramp_period_s: float = 60.0
    _bg: np.ndarray = field(default_factory=_background, repr=False)
    _rng: np.random.Generator | None = field(default=None, repr=False)

    def frame(self, i: int, fps: float) -> np.ndarray:
        t = i / fps
        if self.kind == "ramp":
            # spatially uniform frame: every pixel equals the same value, 80 -> 120 -> 80
            half = self.ramp_period_s / 2
            frac = t / half if t <= half else max(0.0, 2 - t / half)
            level = int(np.rint(self.ramp_base + self.ramp_peak * frac))
            return np.full((H, W), level, dtype=np.uint8)
        img = self._bg.copy()
        if self.kind == "patch":
            a0, a1 = self.active
            k = int(max(0.0, min(t, a1 - self.step_s) - a0) / self.step_s + 1e-9) if t >= a0 else 0
            x, y = self.patch_xy[0] + self.step_px * k, self.patch_xy[1]
            s = self.patch_size
            img[y:y + s, x:x + s] = self.patch_value
        elif self.kind == "noise":
            if self._rng is None:
                self._rng = np.random.default_rng(self.seed)
            img += self._rng.integers(-self.noise_amp, self.noise_amp + 1, size=img.shape)
        return np.clip(img, 0, 255).astype(np.uint8)


def make_video(path: Path | str, scene: Scene | Callable[[int, float], np.ndarray], *, seconds: float,
               fps: int = 10, gop: int = 20, audio: bool = False, crf: int = 18, bframes: int = 0,
               size: tuple[int, int] = (W, H)) -> Path:
    """Encode ``scene`` to H.264 (and AAC if ``audio``) with a fixed GOP."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame_fn = scene.frame if isinstance(scene, Scene) else scene
    n = int(round(seconds * fps))
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{size[0]}x{size[1]}",
           "-r", str(fps), "-i", "-"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-g", str(gop),
            "-keyint_min", str(gop), "-sc_threshold", "0", "-bf", str(bframes), "-pix_fmt", "yuv420p"]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "96k", "-shortest"]
    cmd += ["-movflags", "+faststart", str(path)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for i in range(n):
            proc.stdin.write(frame_fn(i, float(fps)).tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        if proc.wait() != 0:
            raise RuntimeError(f"ffmpeg failed: {err[:400]}")
    finally:
        if proc.poll() is None:
            proc.kill()
    return path


def corrupt_middle(src: Path, dst: Path, *, length: int = 4000, seed: int = 99) -> Path:
    """Same length as ``src`` but with garbage overwriting part of the media data."""
    data = bytearray(Path(src).read_bytes())
    rng = np.random.default_rng(seed)
    start = len(data) // 2
    data[start:start + length] = rng.integers(0, 256, size=length, dtype=np.uint8).tobytes()
    Path(dst).write_bytes(bytes(data))
    return Path(dst)


def truncate(src: Path, dst: Path, keep_fraction: float = 0.6) -> Path:
    data = Path(src).read_bytes()
    Path(dst).write_bytes(data[: int(len(data) * keep_fraction)])
    return Path(dst)
