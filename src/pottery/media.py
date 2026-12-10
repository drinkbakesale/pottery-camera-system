"""FFmpeg/ffprobe wrappers.  Every call uses an argv list -- file names are
never interpolated into a shell string, so metacharacters are literal."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import MediaInvalid, PotteryError

# data-stream chatter GoPro files produce that is not media corruption
_BENIGN_STDERR = ("gpmd", "tmcd", "Unknown: none", "unknown_data", "Could not find codec parameters for stream")


class PreflightError(PotteryError):
    """A required external tool is missing."""


@dataclass(frozen=True)
class ProbeInfo:
    duration: float
    codec: str
    width: int
    height: int
    fps: float
    has_audio: bool
    audio_codec: str | None
    pix_fmt: str | None
    start_time: float

    def to_json(self) -> dict[str, Any]:
        return {"duration": self.duration, "codec": self.codec, "width": self.width, "height": self.height,
                "fps": self.fps, "has_audio": self.has_audio, "audio_codec": self.audio_codec,
                "pix_fmt": self.pix_fmt, "start_time": self.start_time}

    @staticmethod
    def from_json(d: dict[str, Any]) -> "ProbeInfo":
        return ProbeInfo(**d)


def _fps(text: str | None) -> float:
    try:
        num, _, den = (text or "0/1").partition("/")
        return float(num) / float(den or 1) if float(den or 1) else 0.0
    except ValueError:
        return 0.0


class MediaTools:
    def __init__(self, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe", decode_timeout_s: float = 6 * 3600):
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.decode_timeout_s = decode_timeout_s

    def preflight(self) -> dict[str, str]:
        """Raise :class:`PreflightError` naming every missing tool."""
        found, missing = {}, []
        for label, exe in (("ffmpeg", self.ffmpeg), ("ffprobe", self.ffprobe)):
            path = shutil.which(exe)
            if path is None:
                missing.append(f"{label} (looked for {exe!r} on PATH)")
            else:
                found[label] = path
        if missing:
            raise PreflightError("missing required tool(s): " + "; ".join(missing)
                                 + ". Install FFmpeg (https://ffmpeg.org/download.html) and retry.")
        return found

    def _run(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False,
                                  stdin=subprocess.DEVNULL, errors="replace")
        except FileNotFoundError as exc:
            raise PreflightError(f"cannot execute {argv[0]!r}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise MediaInvalid(f"{argv[0]} timed out after {timeout:.0f}s", reason="tool_timeout") from exc

    # ---------------------------------------------------------------- probe
    def probe(self, path: Path | str) -> ProbeInfo:
        p = self._run([self.ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json",
                       str(Path(path).resolve())], 120)
        if p.returncode != 0:
            raise MediaInvalid(f"ffprobe failed ({p.returncode}): {p.stderr.strip()[:300]}", reason="probe_failed")
        try:
            data = json.loads(p.stdout)
        except json.JSONDecodeError as exc:
            raise MediaInvalid("ffprobe produced unparsable output", reason="probe_failed") from exc
        streams = data.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        if video is None:
            raise MediaInvalid("no video stream", reason="no_video")
        fmt = data.get("format", {})
        try:
            duration = float(fmt.get("duration") or video.get("duration") or 0)
        except ValueError:
            duration = 0.0
        if not duration > 0:
            raise MediaInvalid("no usable duration", reason="no_duration")
        return ProbeInfo(
            duration=duration, codec=str(video.get("codec_name")), width=int(video.get("width") or 0),
            height=int(video.get("height") or 0), fps=_fps(video.get("avg_frame_rate") or video.get("r_frame_rate")),
            has_audio=audio is not None, audio_codec=audio.get("codec_name") if audio else None,
            pix_fmt=video.get("pix_fmt"), start_time=float(fmt.get("start_time") or 0.0))

    def decode_check(self, path: Path | str) -> None:
        """Decode every video/audio frame; any decoder complaint is corruption."""
        argv = [self.ffmpeg, "-v", "error", "-nostdin", "-xerror", "-i", str(Path(path).resolve()),
                "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"]
        p = self._run(argv, self.decode_timeout_s)
        lines = [ln for ln in p.stderr.splitlines()
                 if ln.strip() and not any(tok in ln for tok in _BENIGN_STDERR)]
        if p.returncode != 0 or lines:
            raise MediaInvalid(f"decode check failed (exit {p.returncode}): {' | '.join(lines[:3])[:400]}",
                               reason="decode_errors")

    def keyframes(self, path: Path | str) -> list[float]:
        p = self._run([self.ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                       "packet=pts_time,dts_time,flags", "-of", "csv=p=0", str(Path(path).resolve())], 1800)
        if p.returncode != 0:
            raise MediaInvalid(f"keyframe scan failed: {p.stderr.strip()[:200]}", reason="probe_failed")
        times = []
        for line in p.stdout.splitlines():
            parts = line.split(",")
            if len(parts) >= 3 and "K" in parts[2]:
                raw = parts[0] if parts[0] not in ("", "N/A") else parts[1]
                try:
                    times.append(float(raw))
                except ValueError:
                    continue
        return sorted(times)

    def packet_times(self, path: Path | str) -> list[float]:
        p = self._run([self.ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                       "packet=pts_time", "-of", "csv=p=0", str(Path(path).resolve())], 1800)
        out = []
        for line in p.stdout.splitlines():
            try:
                out.append(float(line.split(",")[0]))
            except ValueError:
                continue
        return sorted(out)

    def ffmpeg_run(self, args: list[str], timeout: float = 3600) -> subprocess.CompletedProcess[str]:
        return self._run([self.ffmpeg, "-nostdin", "-v", "error", "-y", *args], timeout)


def sha256_file(path: Path | str, chunk: int = 4 * 1024 * 1024) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
            n += len(b)
    return h.hexdigest(), n


def fsync_path(path: Path | str) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_dir(path: Path | str) -> None:
    if os.name == "nt":  # directories cannot be opened for fsync on Windows
        return
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(tmp: Path, final: Path) -> None:
    """fsync ``tmp`` then atomically rename onto ``final`` and fsync the dir."""
    fsync_path(tmp)
    os.replace(tmp, final)
    fsync_dir(final.parent)


def verify_local_file(tools: MediaTools, path: Path, expected_size: int | None) -> ProbeInfo:
    """Full validation of a downloaded file: size evidence, probe, full decode.

    Missing size evidence is *not* verifiable.  A file ffprobe can read but
    whose decode reports errors is rejected.
    """
    if expected_size is None:
        raise MediaInvalid("camera did not report a byte size; cannot certify completeness",
                           reason="size_unknown")
    actual = path.stat().st_size
    if actual != expected_size:
        raise MediaInvalid(f"size mismatch: have {actual} bytes, camera reports {expected_size}",
                           reason="size_mismatch")
    info = tools.probe(path)
    tools.decode_check(path)
    return info
