"""Bounded one-camera validation: discover -> record -> stop -> settle ->
download new media -> verify.  It never deletes anything and never touches
files that were already on the card.

The JSON report states which *mode* produced it.  ``simulator_pass`` is a
software check only; ``hardware_pass`` can only come from a real camera;
``hardware_not_run`` means no camera was available and is never a pass.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .camera import CameraAdapter, RemoteFile, compare_generation
from .clock import Clock, SystemClock, iso
from .errors import AmbiguousIdentity, CameraError, MediaInvalid, WakeRequired
from .ingest import settle_listing
from .media import MediaTools, sha256_file, verify_local_file
from .pathsafe import safe_local_basename, safe_name

STAGES = ["identity", "baseline", "start_confirmed", "recording_observed", "stop_confirmed",
          "listing_settled", "new_media_found", "download_verified", "existing_media_unchanged"]


class _Report:
    def __init__(self, mode: str, camera_id: str) -> None:
        self.responsible = False  # True from the moment a start is attempted until a stop is confirmed
        self.data: dict[str, Any] = {
            "report_version": 1, "mode": mode, "camera_id": camera_id, "software_version": __version__,
            "started_utc": iso(datetime.now(timezone.utc)), "result": None, "hardware_validated": False,
            "deletions_issued": 0, "recording_stop_unresolved": False,
            "stages": {s: {"status": "not_run"} for s in STAGES}, "files": [], "notes": [],
        }

    def stage(self, name: str, status: str, **detail: Any) -> None:
        self.data["stages"][name] = {"status": status, **detail}


def run_validation(adapter: CameraAdapter, *, mode: str, out_dir: Path, seconds: float,
                   tools: MediaTools, clock: Clock | None = None, poll_s: float = 1.0,
                   confirm_polls: int = 15, settle_polls: int = 60,
                   report_path: Path | None = None) -> dict[str, Any]:
    """``mode`` is ``"simulator"`` or ``"hardware"`` and is recorded verbatim."""
    if mode not in ("simulator", "hardware"):
        raise ValueError("mode must be 'simulator' or 'hardware'")
    if not (1.0 <= seconds <= 3600.0):
        raise ValueError("validation recording time is bounded to 1..3600 seconds (use the soak stage for longer)")
    clock = clock or SystemClock()
    rep = _Report(mode, adapter.camera_id)
    fail: str | None = None
    try:
        fail = _run(adapter, rep, mode, out_dir, seconds, tools, clock, poll_s, confirm_polls, settle_polls)
    except (WakeRequired, AmbiguousIdentity) as exc:
        rep.stage("identity", "fail", reason=exc.reason, error=str(exc))
        fail = "not_run" if isinstance(exc, WakeRequired) else "fail"
    except CameraError as exc:
        fail = f"camera error: {exc.reason}: {exc}"
    except MediaInvalid as exc:
        fail = f"media invalid: {exc.reason}: {exc}"
    finally:
        if rep.responsible:
            unresolved = not _ensure_stopped(adapter, rep, clock, poll_s, confirm_polls)
            if unresolved:
                rep.data["recording_stop_unresolved"] = True
                fail = (fail or "") + ("; " if fail else "") + \
                    "STOP UNRESOLVED: the camera may still be recording - stop it manually"
            elif fail is None:
                fail = "recording was left running and had to be stopped by cleanup"
        try:
            adapter.close()
        except Exception:  # noqa: BLE001
            pass
    data = rep.data
    if fail == "not_run":
        data["result"] = f"{mode}_not_run" if mode == "hardware" else "simulator_fail"
        data["notes"].append("no camera could be reached; this is NOT a hardware pass")
    elif fail:
        data["result"] = f"{mode}_fail"
        data["notes"].append(fail)
    else:
        data["result"] = f"{mode}_pass"
    data["hardware_validated"] = data["result"] == "hardware_pass"
    data["finished_utc"] = iso(datetime.now(timezone.utc))
    if mode == "simulator":
        data["notes"].append("simulated camera: proves the software path only, never counts as hardware validation")
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def _ensure_stopped(adapter: CameraAdapter, rep: _Report, clock: Clock, poll_s: float,
                    confirm_polls: int, attempts: int = 3) -> bool:
    """Bounded best-effort reconcile after a start was attempted: reconnect,
    re-read status, stop if not provably idle, and confirm non-encoding."""
    for i in range(attempts):
        try:
            if i:
                try:
                    adapter.connect()
                except CameraError:
                    pass
            if adapter.status().encoding is not False:
                adapter.stop_recording()
                if _poll(adapter, clock, False, confirm_polls, poll_s) is None:
                    clock.sleep(poll_s)
                    continue
            rep.responsible = False
            rep.stage("stop_confirmed", "pass", note="recovered by post-failure reconciliation")
            rep.data["notes"].append("recording was stopped by the post-failure reconciliation")
            return True
        except CameraError:
            clock.sleep(poll_s)
    return False


def _poll(adapter: CameraAdapter, clock: Clock, want_encoding: bool, polls: int, poll_s: float) -> int | None:
    for i in range(polls):
        st = adapter.status()
        if st.encoding is want_encoding:
            return i + 1
        clock.sleep(poll_s)
    return None


def _run(adapter: CameraAdapter, rep: _Report, mode: str, out_dir: Path, seconds: float, tools: MediaTools,
         clock: Clock, poll_s: float, confirm_polls: int, settle_polls: int) -> str | None:
    ident = adapter.connect()
    rep.stage("identity", "pass", serial=ident.serial, model=ident.model, firmware=ident.firmware,
              interface=ident.interface)
    st0 = adapter.status()
    if st0.encoding is not False:
        rep.stage("baseline", "fail", encoding=st0.encoding)
        return "camera is not idle (encoding=%s); refusing to start" % st0.encoding
    baseline = adapter.list_media()
    rep.stage("baseline", "pass", existing_files=len(baseline), telemetry=st0.to_json())

    rep.responsible = True  # from here a failure must still try to stop the camera
    adapter.start_recording()
    polls = _poll(adapter, clock, True, confirm_polls, poll_s)
    if polls is None:
        rep.stage("start_confirmed", "fail", note="shutter acknowledged but camera never reported encoding")
        return "start not confirmed"
    rep.stage("start_confirmed", "pass", polls=polls)
    samples = []
    t0 = time.monotonic()
    waited = 0.0
    while waited < seconds:
        step = min(5.0, seconds - waited)
        clock.sleep(step)
        waited += step
        samples.append({"t": round(waited, 1), "encoding": adapter.status().encoding})
    bad = [s for s in samples if s["encoding"] is not True]
    rep.stage("recording_observed", "fail" if bad else "pass", seconds=seconds, samples=samples,
              wall_seconds=round(time.monotonic() - t0, 2))
    if bad:
        return "recording did not stay active for the whole interval"
    adapter.stop_recording()
    polls = _poll(adapter, clock, False, confirm_polls, poll_s)
    if polls is None:
        rep.stage("stop_confirmed", "fail")
        return "stop not confirmed"
    rep.responsible = False
    rep.stage("stop_confirmed", "pass", polls=polls)
    listing = settle_listing(adapter, clock, poll_s, settle_polls, adapter.camera_id)
    rep.stage("listing_settled", "pass", files=len(listing))
    new = [f for f in listing if not any(f.path == b.path and compare_generation(b, f) == "same" for b in baseline)]
    if not new:
        rep.stage("new_media_found", "fail")
        return "no new media appeared after recording"
    rep.stage("new_media_found", "pass", files=[f.path for f in new])

    dest_dir = out_dir / safe_name(ident.serial, "camera")
    dest_dir.mkdir(parents=True, exist_ok=True)
    for f in sorted(new, key=lambda x: x.path):
        dest = dest_dir / safe_local_basename(f.path)
        part = dest.with_name(dest.name + ".part")
        t1 = time.monotonic()
        with open(part, "wb") as fh:
            adapter.download(f, fh)
            fh.flush()
        info = verify_local_file(tools, part, f.size)
        part.replace(dest)
        sha, size = sha256_file(dest)
        secs = max(time.monotonic() - t1, 1e-6)
        rep.data["files"].append({"remote_path": f.path, "local_path": str(dest), "bytes": size, "sha256": sha,
                                  "reported_size": f.size, "duration_s": info.duration, "codec": info.codec,
                                  "resolution": f"{info.width}x{info.height}", "fps": info.fps,
                                  "throughput_MBps": round(size / secs / 1e6, 2)})
    rep.stage("download_verified", "pass", files=len(new))
    after = adapter.list_media()
    changed = [b.path for b in baseline if not any(a.path == b.path and compare_generation(b, a) == "same"
                                                   for a in after)]
    rep.stage("existing_media_unchanged", "fail" if changed else "pass", changed=changed)
    return f"pre-existing files changed: {changed}" if changed else None
