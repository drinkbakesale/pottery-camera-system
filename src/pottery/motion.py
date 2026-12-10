"""Frame-difference motion analysis on low-resolution sampled frames.

This is a *motion heuristic*, not pottery recognition.  Pipeline per sample
pair: downscale -> grayscale -> Gaussian blur -> ROI crop -> absolute
difference -> subtract the median difference (global luminance compensation)
-> threshold -> keep only connected components above a minimum area (noise
filter) -> temporal hysteresis (enter after ``min_on`` active samples, leave
after ``hold`` quiet ones).

Sensitivity (1..10, per camera) lowers the pixel threshold and the minimum
component area, so higher values accept subtler/lower-contrast and smaller
movements.  Output is the *raw*, unpadded activity: padding and merging are
done afterwards by :func:`pottery.policy.merge_activity`.

Accuracy is only characterised on generated signals (see
``docs/motion-evaluation.md``); real-studio recall and false-positive rates
are unknown until measured on labelled footage.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from .errors import AnalysisError
from .faults import NO_FAULTS, FaultInjector

ALGORITHM = "framediff-v1"


@dataclass(frozen=True)
class MotionSettings:
    sensitivity: float = 5.0
    roi: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    sample_fps: float = 2.0
    analysis_width: int = 320
    blur_kernel: int = 5
    min_on_samples: int = 2
    hold_samples: int = 2

    @property
    def pixel_threshold(self) -> float:
        """Gray-level change that counts as 'moved' (28.4 at s=1 ... 5.0 at s=10)."""
        return 31.0 - 2.6 * self.sensitivity

    def min_area_px(self, roi_pixels: int) -> int:
        """Smallest connected changed region (in analysis pixels) that counts."""
        return max(4, int(round(roi_pixels * 0.00015 * 5.0 / self.sensitivity)))

    def describe(self) -> dict[str, Any]:
        return {"algorithm": ALGORITHM, "sensitivity": self.sensitivity, "roi": list(self.roi),
                "sample_fps": self.sample_fps, "analysis_width": self.analysis_width,
                "blur_kernel": self.blur_kernel, "min_on_samples": self.min_on_samples,
                "hold_samples": self.hold_samples, "pixel_threshold": self.pixel_threshold}


def settings_version(settings: dict[str, Any]) -> str:
    return hashlib.sha1(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:10]


@dataclass
class AnalysisResult:
    intervals: list[tuple[float, float]]  # raw, unpadded, chapter-local seconds
    duration: float
    fps: float
    samples: int
    elapsed_s: float
    settings: dict[str, Any]


def _prep(frame: np.ndarray, settings: MotionSettings, size: tuple[int, int],
          roi_px: tuple[int, int, int, int]) -> np.ndarray:
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    small = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
    k = settings.blur_kernel
    if k > 1:
        small = cv2.GaussianBlur(small, (k, k), 0)
    x0, y0, x1, y1 = roi_px
    return small[y0:y1, x0:x1].astype(np.int16)


def _changed(prev: np.ndarray, cur: np.ndarray, settings: MotionSettings) -> int:
    """Pixels in components large enough to count as movement (0 = none)."""
    diff = cur - prev
    diff = diff - int(np.median(diff))  # global brightness drift is not motion
    mask = (np.abs(diff) >= settings.pixel_threshold).astype(np.uint8)
    if not mask.any():
        return 0
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    min_area = settings.min_area_px(mask.size)
    return int(sum(int(a) for a in stats[1:, cv2.CC_STAT_AREA] if a >= min_area))


def activity_from_flags(times: list[float], active: list[bool], min_on: int, hold: int,
                        duration: float) -> list[tuple[float, float]]:
    """Hysteresis over per-sample flags.  ``active[n]`` means motion between
    sample ``n-1`` and ``n``; an interval spans from the earlier sample of the
    first active pair to the last active sample."""
    out: list[tuple[float, float]] = []
    on_run: list[int] = []
    inside = False
    start = last = 0.0
    quiet = 0
    for n, flag in enumerate(active):
        if not inside:
            if flag:
                on_run.append(n)
                if len(on_run) >= min_on:
                    inside, quiet = True, 0
                    start, last = times[max(0, on_run[0] - 1)], times[n]
            else:
                on_run = []
        else:
            if flag:
                last, quiet = times[n], 0
            else:
                quiet += 1
                if quiet >= hold:
                    out.append((start, last))
                    inside, on_run = False, []
    if inside:
        out.append((start, last))
    clipped = []
    for s, e in out:
        s, e = max(0.0, s), min(duration, e)
        if e > s:
            clipped.append((s, e))
    return clipped


def analyze_video(path: Path | str, settings: MotionSettings, *, duration: float | None = None,
                  progress: Callable[[float], None] | None = None,
                  faults: FaultInjector = NO_FAULTS) -> AnalysisResult:
    """Analyze one original file.  Fails closed: an unreadable or short-decoding
    video raises :class:`AnalysisError` rather than yielding 'no activity'."""
    t0 = time.monotonic()
    cap = cv2.VideoCapture(str(Path(path).resolve()))
    if not cap.isOpened():
        raise AnalysisError(f"cannot open video for analysis: {path}")
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if not math.isfinite(fps) or fps <= 0:
            raise AnalysisError("video reports no usable frame rate")
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration = float(duration or (total_frames / fps if total_frames else 0.0))
        if duration <= 0:
            raise AnalysisError("video duration unknown")
        step = max(1, int(round(fps / settings.sample_fps)))
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if width <= 0 or height <= 0:
            raise AnalysisError("video reports no frame size")
        aw = min(settings.analysis_width, width)
        size = (aw, max(1, int(round(height * aw / width))))
        x0, y0, x1, y1 = settings.roi
        roi_px = (int(x0 * size[0]), int(y0 * size[1]),
                  max(int(x0 * size[0]) + 2, int(round(x1 * size[0]))),
                  max(int(y0 * size[1]) + 2, int(round(y1 * size[1]))))

        times: list[float] = []
        active: list[bool] = []
        prev: np.ndarray | None = None
        idx = 0
        halfway_checked = False
        expected = max(1, int(duration * fps))
        while cap.grab():
            if idx % step == 0:
                ok, frame = cap.retrieve()
                if not ok or frame is None:
                    raise AnalysisError(f"frame decode failed at index {idx}")
                cur = _prep(frame, settings, size, roi_px)
                times.append(idx / fps)
                active.append(False if prev is None else _changed(prev, cur, settings) > 0)
                prev = cur
            idx += 1
            if progress and idx % (step * 8) == 0:
                progress(min(1.0, idx / expected))
            if not halfway_checked and idx >= expected // 2:
                halfway_checked = True
                faults.check("analysis.midpoint")
        if idx < expected * 0.9:
            raise AnalysisError(f"decoded only {idx} of ~{expected} frames; refusing to report 'no activity'")
        if len(times) < 2:
            raise AnalysisError("video too short for motion analysis (fewer than 2 samples)")
        intervals = activity_from_flags(times, active, settings.min_on_samples, settings.hold_samples, duration)
        if progress:
            progress(1.0)
        return AnalysisResult(intervals=intervals, duration=duration, fps=fps, samples=len(times),
                              elapsed_s=time.monotonic() - t0, settings=settings.describe())
    finally:
        cap.release()
