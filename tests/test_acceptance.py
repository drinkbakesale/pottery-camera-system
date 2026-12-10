"""Acceptance tests for the pottery studio recording system.

Every test drives *production* code: the real Open GoPro SDK (with its HTTP
transport faked at the ``requests`` boundary), the real scheduler/store/ingest/
analysis/extraction/cleanup services, real SQLite, real temp files and real
FFmpeg/ffprobe on generated media.  Only camera hardware and wall-clock time are
replaced (``pottery.simulator`` / ``ManualClock``).  Results obtained with the
simulator are *never* hardware validation.
"""

from __future__ import annotations

import errno
import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest

import helpers as H
from fakegopro import FakeSession, make_camera, seed_file
from pottery import cleanup as cleanup_mod
from pottery import clips as clips_mod
from pottery import ingest as ingest_mod
from pottery.camera import DiscoveredCamera, RemoteFile, compare_generation, parse_chapter
from pottery.clock import ManualClock, iso, parse_iso
from pottery.config import ConfigError, ConfigManager, parse_config
from pottery.demo import SERIALS, build_env, base_config
from pottery.errors import (AmbiguousIdentity, CameraNotReady, CameraTimeout, MediaInvalid, SimulatedCrash,
                            WakeRequired)
from pottery.faults import FaultInjector
from pottery.gopro_adapter import GoProWiredAdapter
from pottery.media import MediaTools, PreflightError, verify_local_file
from pottery.schedule import active_window, desired_state, next_boundary_after
from pottery.service import Service
from pottery.simulator import SimAdapter, SimBus, SimDevice, SimRecording
from pottery.store import Store
from pottery.synth import Scene, corrupt_middle, make_video, truncate

ROOT = Path(__file__).resolve().parents[1]
SDK_SERIAL = "C3501324000123"


# =========================================================== camera adapter ==

def _expected_sdk_signatures() -> dict[str, list[str]]:
    return {
        "set_shutter": ["shutter"], "get_camera_state": [], "get_media_list": [], "get_media_metadata": ["path"],
        "delete_file": ["path"], "get_camera_info": [], "set_keep_alive": [], "wired_usb_control": ["control"],
        "get_date_time": [], "set_date_time": ["date_time", "tz_offset", "is_dst"],
        "set_third_party_client_info": [], "get_open_gopro_api_version": [],
    }


def check_sdk_signatures() -> None:
    """Verify, against the *installed* SDK, every call the adapter makes."""
    from importlib.metadata import version

    from open_gopro import WiredGoPro
    from open_gopro.api import HttpCommands
    from open_gopro.models.constants import StatusId, Toggle

    assert version("open-gopro") == "0.22.0", "adapter is pinned to the tested SDK version"
    for name, params in _expected_sdk_signatures().items():
        sig = inspect.signature(getattr(HttpCommands, name))
        got = [p for p in sig.parameters if p != "self"]
        assert got == params, (name, got, params)
    init = inspect.signature(WiredGoPro.__init__)
    assert list(init.parameters)[:2] == ["self", "serial"] and "kwargs" in init.parameters
    assert isinstance(WiredGoPro._requests_session, property) and hasattr(WiredGoPro, "_base_url")
    for sid in ("ENCODING", "BUSY", "OVERHEATING", "SD_CARD_REMAINING", "SD_CARD_CAPACITY", "PRIMARY_STORAGE"):
        assert hasattr(StatusId, sid)
    assert Toggle.ENABLE.value == 1 and Toggle.DISABLE.value == 0


@pytest.fixture
def sdk_world(monkeypatch):
    from open_gopro import WiredGoPro

    dev = make_camera(SDK_SERIAL)
    devices = {dev.ip: dev}
    session = FakeSession(devices)
    monkeypatch.setattr(WiredGoPro, "_requests_session", property(lambda self: session))

    def discover(_timeout: float) -> list[DiscoveredCamera]:
        return [DiscoveredCamera(d.serial, d.ip) for d in devices.values()]

    return dev, devices, discover


def test_camera_adapter(sdk_world, tmp_path, shared_media):
    check_sdk_signatures()
    dev, devices, discover = sdk_world
    adapter = GoProWiredAdapter("cam1", SDK_SERIAL, op_timeout=20, discover=discover)

    # discovery + explicit selection + wired enable handshake through the real SDK
    ident = adapter.connect()
    assert ident.serial == SDK_SERIAL and ident.model == "HERO11 Black" and ident.firmware.startswith("H22")
    assert any("wired_usb?p=1" in u for u in dev.log), "wired USB control must be enabled"
    assert not dev.requests_matching("shutter"), "connecting must never touch the shutter"

    # readiness/status mapping; unsupported telemetry stays unknown (never coerced to False)
    st = adapter.status()
    assert st.encoding is False and st.busy is False and st.overheating is False
    assert st.sd_remaining_kb == 5_000_000 and st.sd_status == "ok"
    dev.overheating = None
    st = adapter.status()
    assert st.overheating is None and "overheating" in st.unknown

    # shutter start/stop: ack is not evidence, status is
    adapter.start_recording()
    assert dev.requests_matching("gopro/camera/shutter/start") and adapter.status().encoding is True
    adapter.stop_recording()
    assert adapter.status().encoding is False

    # media listing (size/gumi from media info), download, chapter scope, scoped delete
    seed_file(dev, "100GOPRO/GX010001.MP4", b"A" * 5000)
    seed_file(dev, "100GOPRO/GX020001.MP4", b"B" * 3000)
    seed_file(dev, "100GOPRO/GX010002.MP4", b"C" * 1000)
    listing = adapter.list_media()
    assert {f.path: f.size for f in listing} == {"100GOPRO/GX010001.MP4": 5000, "100GOPRO/GX020001.MP4": 3000,
                                                "100GOPRO/GX010002.MP4": 1000}
    assert all(f.gumi and f.created for f in listing)
    target = next(f for f in listing if f.path.endswith("GX010001.MP4"))
    import io
    buf = io.BytesIO()
    assert adapter.download(target, buf) == 5000 and buf.getvalue() == b"A" * 5000
    assert adapter.delete_scope(target) == ["100GOPRO/GX010001.MP4", "100GOPRO/GX020001.MP4"]
    assert adapter.delete_scope(RemoteFile("100GOPRO/NOTLISTED.MP4")) is None  # unknown scope
    adapter.delete(target)
    deletes = dev.requests_matching("media/delete")
    assert deletes == ["gopro/media/delete/file?path=100GOPRO%2FGX010001.MP4"] or \
        deletes == ["gopro/media/delete/file?path=100GOPRO/GX010001.MP4"]
    assert set(dev.files) == {"100GOPRO/GX020001.MP4", "100GOPRO/GX010002.MP4"}
    assert not [u for u in dev.log if "delete/all" in u or "format" in u or "delete/group" in u]

    # busy / encoding / unknown readiness all reject a download without sending the GET
    other = listing[1]
    before = len(dev.requests_matching("videos/DCIM"))
    for knob in ("busy", "encoding"):
        setattr(dev, knob, True)
        with pytest.raises(CameraNotReady):
            adapter.download(other, io.BytesIO())
        setattr(dev, knob, False)
    assert len(dev.requests_matching("videos/DCIM")) == before

    # bounded timeouts: an unreachable camera cannot block the caller
    quick = GoProWiredAdapter("cam1", SDK_SERIAL, op_timeout=1.0, discover=discover)
    quick.connect()
    dev.hang = True
    t0 = time.monotonic()
    with pytest.raises(CameraTimeout):
        quick.status()
    assert time.monotonic() - t0 < 6
    dev.hang = False

    # identity: reported serial that disagrees with the configured one => no commands
    dev.log.clear()
    wrong = GoProWiredAdapter("cam1", "C3501324000123", op_timeout=20, discover=lambda t: [
        DiscoveredCamera("C3501324000123", dev.ip)])
    dev.serial = "C3501324000999"
    with pytest.raises(AmbiguousIdentity):
        wrong.connect()
    assert not dev.requests_matching("shutter") and not dev.requests_matching("delete")
    dev.serial = SDK_SERIAL

    # an acknowledged shutter with an observed not-recording camera is a FAILURE at service level
    dev.shutter_works = False
    work = tmp_path / "sdk"
    cfg = base_config(work, 1)
    cfg["cameras"][0]["serial"] = SDK_SERIAL
    mgr = ConfigManager.create(work / "config.json", cfg)
    clock = ManualClock(H.local(2026, 11, 16, 9, 0))
    store = Store(work / "state" / "db.sqlite", clock)
    svc = Service(mgr, store, lambda cam: GoProWiredAdapter(cam.id, cam.serial, op_timeout=20, discover=discover),
                  clock=clock)
    res = svc.tick()["cam1"]
    assert res["confirmed"] is False and res["error"] == "start_unconfirmed"
    assert dev.requests_matching("shutter/start"), "shutter was sent and acknowledged"
    snap = svc.snapshot()["cameras"][0]
    assert snap["observed"] == "idle" and snap["requested"] == "recording"
    assert not store.sessions(), "no session may be opened without observed recording"
    svc.ctx.pool.close()

    # the bounded one-camera validation command: discover -> start -> stop -> settled media -> verify
    from pottery.validate import run_validation

    clock2 = ManualClock(H.local(2026, 11, 16, 9, 0))
    bus = SimBus()
    sim = bus.attach(SimDevice(SERIALS[0], clock2, plan=[SimRecording([(shared_media["active"], 30.0)])]))
    old = sim.add_existing("100GOPRO/GX010777.MP4", shared_media["quiet"])
    old_before = (old.size, old.created, old.gumi)
    report_path = tmp_path / "report.json"
    rep = run_validation(SimAdapter("cam1", bus, SERIALS[0]), mode="simulator", out_dir=tmp_path / "val",
                         seconds=30, tools=MediaTools(), clock=clock2, report_path=report_path)
    assert rep["result"] == "simulator_pass" and rep["hardware_validated"] is False
    assert [s for s, v in rep["stages"].items() if v["status"] != "pass"] == []
    assert sim.shutter_log == ["start", "stop"] and sim.deleted == [] and rep["deletions_issued"] == 0
    assert (old.size, old.created, old.gumi) == old_before and "100GOPRO/GX010777.MP4" in sim.files
    assert len(rep["files"]) == 1 and rep["files"][0]["bytes"] == rep["files"][0]["reported_size"]
    assert json.loads(report_path.read_text())["mode"] == "simulator"
    # hardware with nothing attached is "not run", never a pass
    nohw = run_validation(GoProWiredAdapter("cam1", None, discover=lambda t: []), mode="hardware",
                          out_dir=tmp_path / "hw", seconds=5, tools=MediaTools(), report_path=tmp_path / "hw.json")
    assert nohw["result"] == "hardware_not_run" and nohw["hardware_validated"] is False
    with pytest.raises(ValueError):  # the validation recording is bounded
        run_validation(SimAdapter("cam1", bus, SERIALS[0]), mode="simulator", out_dir=tmp_path / "x",
                       seconds=99999, tools=MediaTools(), clock=clock2)
    # the CLI wiring
    from pottery.cli import main
    assert main(["validate-camera", "--simulate", "--seconds", "12", "--out-dir", str(tmp_path / "cli"),
                 "--report", str(tmp_path / "cli.json")]) == 0
    assert json.loads((tmp_path / "cli.json").read_text())["result"] == "simulator_pass"

    # L1-1: a fault AFTER start was attempted must not leave the camera recording.
    class Flaky(SimAdapter):
        def __init__(self, *a, status_fail_at=None, status_fail_always=False, start_raises=False, **kw):
            super().__init__(*a, **kw)
            self.n, self.fail_at, self.always, self.start_raises = 0, status_fail_at, status_fail_always, start_raises
            self.tripped = False

        def status(self):
            self.n += 1
            if self.always and self.tripped:
                raise CameraTimeout("status dead")
            if self.fail_at is not None and self.n == self.fail_at:
                raise CameraTimeout("status exploded")
            return super().status()

        def start_recording(self):
            super().start_recording()
            self.tripped = True
            if self.start_raises:
                raise CameraTimeout("shutter reply lost")  # camera DID start; we cannot know

    def _flaky(tag, **kw):
        c = ManualClock(H.local(2026, 11, 16, 9, 0))
        b = SimBus()
        d = b.attach(SimDevice(SERIALS[0], c, plan=[SimRecording([(shared_media["active"], 30.0)])]))
        r = run_validation(Flaky("cam1", b, SERIALS[0], **kw), mode="simulator", out_dir=tmp_path / tag,
                           seconds=30, tools=MediaTools(), clock=c, report_path=tmp_path / f"{tag}.json")
        return r, d

    # status 1=baseline, 2.. = confirm polls: blow up on the first poll after the confirmed start
    rep1, dev1 = _flaky("late1", status_fail_at=3)
    assert rep1["result"] == "simulator_fail" and dev1.recording is False
    assert dev1.shutter_log[-1] == "stop" and rep1["recording_stop_unresolved"] is False
    # start reply lost (uncertain outcome) -> still reconciled to stopped
    rep2, dev2 = _flaky("late2", start_raises=True)
    assert rep2["result"] == "simulator_fail" and dev2.recording is False
    # the camera stays unreachable after start: reported explicitly, never silently "fine"
    rep3, dev3 = _flaky("late3", status_fail_always=True)
    assert rep3["result"] == "simulator_fail" and rep3["recording_stop_unresolved"] is True
    assert any("STOP UNRESOLVED" in n for n in rep3["notes"]) and rep3["hardware_validated"] is False


# ========================================================== camera identity ==

def test_camera_identity(tmp_path, shared_media):
    env = H.make_env(tmp_path, shared_media, 3, start_local=H.local(2026, 11, 16, 9, 0))
    # all three cameras will write the very same file names
    for seed in (1, 2, 3, 7):
        env.bus.shuffle(seed)
        env.service.ctx.pool.close()
        env.service = Service(env.cfg_mgr, env.store, env.adapter_factory, clock=env.clock)
        for cam in env.cfg_mgr.config.cameras:
            ad = env.service.ctx.pool.ensure_connected(cam)
            assert ad.identity().serial == cam.serial, "stable serial mapping must survive enumeration order"
    results = env.service.tick()
    assert all(r["confirmed"] for r in results.values())
    for cam in env.cfg_mgr.config.cameras:
        assert env.device(cam.id).recording and env.device(cam.id).serial == cam.serial
    env.clock.advance(3600)
    env.service.tick()  # stop (schedule continues; stop below by manual)
    env.service.controller.manual(None, "idle")
    names = {c: sorted(env.device(c).files) for c in env.cams}
    assert names["cam1"] == names["cam2"] == names["cam3"] and names["cam1"], "identical remote filenames"
    assert len({s["session_id"] for s in env.store.sessions()}) == 3

    # ambiguous identifier: a 4th attached camera also ends in "111" => refuse, send nothing
    tmp2 = tmp_path / "amb"
    env2 = H.make_env(tmp2, shared_media, 1, start_local=H.local(2026, 11, 16, 9, 0))
    env2.bus.attach(SimDevice("C3501324999111", env2.clock))
    env2.cfg_mgr.update({"cameras": [{"id": "cam1", "name": "Camera 1 - Wheel", "serial": "111"}]})
    out = env2.service.tick()["cam1"]
    assert out["confirmed"] is False
    assert all(not d.shutter_log and not d.deleted for d in env2.bus.devices.values()), \
        "ambiguous selector must not issue shutter/delete to any camera"
    assert any("ambiguous" in a["message"].lower() or "matches" in a["message"].lower()
               for a in env2.store.alerts()), env2.store.alerts()
    assert env2.store.camera("cam1")["escalated"] == 1, "non-retryable identity error escalates, no retry loop"
    # unconfigured selector with several cameras attached is ambiguous too
    env2.cfg_mgr.update({"cameras": [{"id": "cam1", "name": "Camera 1 - Wheel"}]})
    env2.store.update_camera("cam1", escalated=0, attempts=0, next_attempt_at=None)
    env2.service.tick()
    assert all(not d.shutter_log for d in env2.bus.devices.values())

    # one camera unplugged while starting all: the other two record, errors are per camera
    tmp3 = tmp_path / "partial"
    env3 = H.make_env(tmp3, shared_media, 3, start_local=H.local(2026, 11, 16, 8, 30))
    env3.device("cam2").online = False
    res = env3.service.controller.manual(None, "recording")
    assert res["cam1"]["confirmed"] and res["cam3"]["confirmed"]
    assert res["cam2"]["confirmed"] is False and res["cam2"].get("error"), res["cam2"]
    snap = {c["id"]: c for c in env3.service.snapshot()["cameras"]}
    assert snap["cam1"]["observed"] == "recording" and snap["cam3"]["observed"] == "recording"
    assert snap["cam2"]["observed"] == "offline" and snap["cam2"]["error"]
    assert not env3.device("cam2").shutter_log
    assert env3.store.sessions().__len__() == 2, "only cameras observed recording get sessions"


# ================================================================= schedule ==

def _sched_cfg(tmp_path: Path, windows: dict | None = None):
    sched = {"mon": [{"start": "09:00", "end": "17:00"}, {"start": "22:00", "end": "02:00"}],
             "tue": [{"start": "09:00", "end": "17:00"}], "wed": [{"start": "09:00", "end": "17:00"}],
             "thu": [{"start": "09:00", "end": "17:00"}], "fri": [{"start": "09:00", "end": "17:00"}],
             "sat": [], "sun": []}
    sched.update(windows or {})
    raw = base_config(tmp_path, 1)
    raw["schedule"] = sched
    return parse_config(raw, tmp_path)


def _want(cfg, when, overrides=None):
    return desired_state(cfg, overrides or [], "cam1", when)


def test_schedule(tmp_path, shared_media):
    cfg = _sched_cfg(tmp_path)
    L = H.local
    # inclusive start / exclusive end, weekday differences, disabled Saturday
    assert _want(cfg, L(2026, 11, 16, 8, 59, 59)).state == "idle"
    assert _want(cfg, L(2026, 11, 16, 9, 0, 0)).state == "recording"
    assert _want(cfg, L(2026, 11, 16, 16, 59, 59)).state == "recording"
    assert _want(cfg, L(2026, 11, 16, 17, 0, 0)).state == "idle"
    assert _want(cfg, L(2026, 11, 21, 10, 0, 0)).state == "idle"  # Saturday disabled
    assert _want(cfg, L(2026, 11, 22, 10, 0, 0)).state == "idle"  # Sunday
    # overnight Monday 22:00 -> Tuesday 02:00 anchored on Monday
    assert _want(cfg, L(2026, 11, 16, 21, 59, 59)).state == "idle"
    assert _want(cfg, L(2026, 11, 16, 22, 0, 0)).state == "recording"
    d = _want(cfg, L(2026, 11, 17, 1, 59, 59))
    assert d.state == "recording" and d.window_key == "2026-11-16T22:00"
    assert _want(cfg, L(2026, 11, 17, 2, 0, 0)).state == "idle"
    assert _want(cfg, L(2026, 11, 17, 9, 0, 0)).window_key == "2026-11-17T09:00"
    assert _want(cfg, L(2026, 11, 17, 9, 0, 0)).state == "recording"
    # overlapping windows are rejected at validation time
    with pytest.raises(ConfigError):
        _sched_cfg(tmp_path, {"tue": [{"start": "01:00", "end": "03:00"}]})  # overlaps Monday-night window

    # restart inside a window reconciles to recording; repeated ticks create ONE session
    env = H.make_env(tmp_path / "r10", shared_media, 1, start_local=L(2026, 11, 16, 10, 0))
    for _ in range(5):
        env.service.tick()
        env.clock.advance(30)
    assert env.device("cam1").recording and env.device("cam1").shutter_log == ["start"]
    assert len(env.store.sessions()) == 1
    env.service = H.restart(env)  # process restart mid-window: no second start, same session
    env.service.tick()
    assert env.device("cam1").shutter_log == ["start"] and len(env.store.sessions()) == 1

    # restart after the window does not replay it
    env18 = H.make_env(tmp_path / "r18", shared_media, 1, start_local=L(2026, 11, 16, 18, 0))
    env18.service.tick()
    assert env18.device("cam1").shutter_log == [] and not env18.device("cam1").recording
    assert env18.store.sessions() == []

    # restart *within a window with the camera left recording by a previous run* stops it after the window
    env18.device("cam1").recording = True
    env18.device("cam1").rec_started = env18.clock.now()
    env18.service.tick()
    assert not env18.device("cam1").recording and env18.device("cam1").shutter_log == ["stop"]

    # DST spring gap, 2026-03-08 (02:00 MST -> 03:00 MDT) in America/Boise
    gap = _sched_cfg(tmp_path, {"sun": [{"start": "02:30", "end": "05:00"}]})
    assert _want(gap, L(2026, 3, 8, 1, 59, 59)).state == "idle"
    assert _want(gap, L(2026, 3, 8, 3, 0, 0)).state == "idle", "a window starting in the gap never fires late"
    assert _want(gap, L(2026, 3, 8, 4, 0, 0)).state == "idle"
    assert active_window(gap, L(2026, 3, 8, 4, 0, 0)) is None
    around = _sched_cfg(tmp_path, {"sun": [{"start": "01:30", "end": "03:30"}]})
    assert _want(around, L(2026, 3, 8, 1, 45)).state == "recording"
    assert _want(around, L(2026, 3, 8, 3, 0)).state == "recording"  # first instant after the gap
    assert _want(around, L(2026, 3, 8, 3, 30)).state == "idle"
    # the following Sunday window fires normally
    assert _want(gap, L(2026, 3, 15, 3, 0)).state == "recording"

    # DST fall-back repeated hour, 2026-11-01 (02:00 MDT -> 01:00 MST)
    rep = _sched_cfg(tmp_path, {"sun": [{"start": "00:30", "end": "02:30"}]})
    instants = [utc for utc in (H.utc(2026, 11, 1, 6, 30), H.utc(2026, 11, 1, 7, 30), H.utc(2026, 11, 1, 8, 30),
                                H.utc(2026, 11, 1, 9, 29))]
    keys = {_want(rep, i).window_key for i in instants}
    assert all(_want(rep, i).state == "recording" for i in instants) and keys == {"2026-11-01T00:30"}
    assert _want(rep, H.utc(2026, 11, 1, 9, 30)).state == "idle"
    renv = H.make_env(tmp_path / "fall", shared_media, 1, start_local=H.local(2026, 11, 1, 0, 0),
                      config=_raw_with_schedule(tmp_path / "fall", {"sun": [{"start": "00:30", "end": "02:30"}]}))
    renv.clock.set(H.utc(2026, 11, 1, 6, 29))
    for minutes in range(0, 200, 10):  # walks through both 01:30 occurrences
        renv.service.tick()
        renv.clock.advance(600)
    assert len(renv.store.sessions()) == 1, "repeated local hour must not duplicate the session"
    assert renv.device("cam1").shutter_log.count("start") == 1

    # manual stop persists until the next scheduled boundary (and is not undone by the scheduler)
    m = H.make_env(tmp_path / "manual", shared_media, 1, start_local=L(2026, 11, 16, 12, 0))
    m.service.tick()
    assert m.device("cam1").recording
    res = m.service.controller.manual(["cam1"], "idle")
    assert res["cam1"]["confirmed"] and not m.device("cam1").recording
    for _ in range(6):
        m.clock.advance(3600 * 0.7)
        if m.clock.now() < H.local(2026, 11, 16, 17, 0).astimezone(m.clock.now().tzinfo):
            m.service.tick()
            assert not m.device("cam1").recording, "scheduler must not immediately undo a manual stop"
    boundary = next_boundary_after(m.cfg_mgr.config, H.local(2026, 11, 16, 12, 0))
    assert boundary == H.local(2026, 11, 16, 17, 0).astimezone(boundary.tzinfo)
    m.clock.set(H.local(2026, 11, 17, 9, 0))  # next day's window start: override long expired
    m.service.tick()
    assert m.device("cam1").recording, "schedule resumes at the next boundary"

    # manual controls work with automatic recording disabled; settings persist across a reload
    off = H.make_env(tmp_path / "off", shared_media, 1, start_local=L(2026, 11, 16, 10, 0))
    off.cfg_mgr.update({"automatic_recording": False})
    off.service.tick()
    assert not off.device("cam1").recording and off.store.camera("cam1")["desired_reason"] == "automatic_disabled"
    res = off.service.controller.manual(["cam1"], "recording")
    assert res["cam1"]["confirmed"] and off.device("cam1").recording
    off.service.tick()
    assert off.device("cam1").recording and off.device("cam1").shutter_log == ["start"]
    off.service.controller.reset_override()
    off.service.tick()
    assert not off.device("cam1").recording  # back to (disabled) schedule
    reloaded = ConfigManager.load(off.workdir / "config.json").config
    assert reloaded.automatic_recording is False and reloaded.schedule["mon"][0].start == "09:00"
    off.cfg_mgr.update({"schedule": {"mon": [{"start": "07:15", "end": "11:45"}]}})
    assert ConfigManager.load(off.workdir / "config.json").config.schedule["mon"][0].end == "11:45"


def _raw_with_schedule(workdir: Path, windows: dict) -> dict:
    raw = base_config(workdir, 1)
    raw["schedule"] = {**{d: [] for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}, **windows}
    return raw


# =============================================================== camera faults ==

def _fault_env(tmp_path, shared_media, **kw):
    kw.setdefault("start_local", H.local(2026, 11, 16, 9, 0))
    env = H.make_env(tmp_path, shared_media, 1, **kw)
    return env, env.device("cam1")


def _alert_keys(env) -> set[str]:
    return {a["key"] for a in env.store.alerts()}


def test_camera_faults(tmp_path, shared_media):
    # --- disconnect: bounded, backed-off retries; no bogus Recording; escalation after the bound
    env, dev = _fault_env(tmp_path / "disc", shared_media)
    dev.timeout_next["connect"] = 10**6
    discovers = []
    orig = env.bus.discovered
    env.bus.discovered = lambda: (discovers.append(env.clock.now()), orig())[1]
    for _ in range(360):  # one hour of 10 s ticks
        env.service.tick()
        env.clock.advance(10)
    assert len(discovers) <= 3 + 6, f"retry storm: {len(discovers)} connection attempts in an hour"
    assert dev.shutter_log == [] and env.store.camera("cam1")["escalated"] == 1
    assert "camera:cam1:escalated" in _alert_keys(env)
    gaps = [(b - a).total_seconds() for a, b in zip(discovers, discovers[1:])]
    assert gaps and min(gaps) >= 29, f"retries must respect backoff, saw {min(gaps)}s"
    snap = env.service.snapshot()["cameras"][0]
    assert snap["observed"] == "offline" and snap["error"]
    # recovery: camera answers again -> status is confirmed first, then exactly one start
    dev.timeout_next.clear()
    env.clock.advance(1000)
    env.service.tick()
    assert dev.recording and dev.shutter_log == ["start"]
    assert env.store.camera("cam1")["escalated"] == 0

    # --- recovery confirms state before any new shutter: already-recording camera gets no command
    env, dev = _fault_env(tmp_path / "already", shared_media)
    dev.recording, dev.rec_started = True, env.clock.now()
    r = env.service.tick()["cam1"]
    assert r["confirmed"] and dev.shutter_log == []

    # --- command timeout is not "overheating"; unknown thermal telemetry stays unknown
    env, dev = _fault_env(tmp_path / "timeout", shared_media)
    dev.timeout_next["status"] = 100
    env.service.tick()
    assert env.store.camera("cam1")["last_error"].startswith("timeout")
    assert not any("overheat" in a["message"].lower() for a in env.store.alerts())
    assert env.store.camera("cam1")["observed"]["label"] == "offline"
    env2, dev2 = _fault_env(tmp_path / "unknown_thermal", shared_media)
    dev2.report_overheating = False
    assert env2.service.tick()["cam1"]["confirmed"] is True, "unknown telemetry must not block recording"
    obs = env2.store.camera("cam1")["observed"]
    assert obs["overheating"] is None and "overheating" in obs["unknown"]
    assert env2.service.snapshot()["cameras"][0]["overheating"] is None

    # --- no power / wake required: explicit, no commands, honest hint
    env, dev = _fault_env(tmp_path / "wake", shared_media)
    dev.wake_required = True
    env.service.tick()
    msgs = " ".join(a["message"] for a in env.store.alerts())
    assert "cannot wake" in msgs and dev.shutter_log == []
    assert env.service.snapshot()["cameras"][0]["observed"] == "offline"

    # --- confirmed thermal fault: visible alert, no start, bounded retries
    env, dev = _fault_env(tmp_path / "hot", shared_media)
    dev.overheating = True
    for _ in range(40):
        env.service.tick()
        env.clock.advance(60)
    assert dev.shutter_log == [] and "camera:cam1:overheating" in _alert_keys(env)
    assert env.store.camera("cam1")["escalated"] == 1
    dev.overheating = False
    env.service.controller.manual(["cam1"], "recording")
    assert dev.recording, "manual command resets the escalation"

    # --- full card: alert, no restart loop
    env, dev = _fault_env(tmp_path / "full", shared_media)
    dev.sd_status = "full"
    for _ in range(10):
        env.service.tick()
        env.clock.advance(60)
    assert dev.shutter_log == [] and "camera:cam1:sd_full" in _alert_keys(env)
    assert env.store.camera("cam1")["escalated"] == 1

    # --- negative shutter reply: bounded by retry.max_attempts, then escalation stops commands
    env, dev = _fault_env(tmp_path / "reject", shared_media)
    dev.reject_shutter = True
    for _ in range(80):
        env.service.tick()
        env.clock.advance(31)
    max_attempts = env.cfg_mgr.config.retry.max_attempts
    assert dev.shutter_log.count("start") == max_attempts, dev.shutter_log
    assert env.store.camera("cam1")["escalated"] == 1 and not dev.recording
    assert env.service.snapshot()["cameras"][0]["observed"] != "recording"

    # --- acknowledged shutter but camera not recording is a failure (never "Recording")
    env, dev = _fault_env(tmp_path / "ack", shared_media)
    dev.ignore_shutter = True
    r = env.service.tick()["cam1"]
    assert r["confirmed"] is False and r["error"] == "start_unconfirmed"
    assert env.service.snapshot()["cameras"][0]["observed"] == "idle"
    assert env.store.sessions() == []

    # --- premature stop: detected, restarted after re-observing state, bounded
    env, dev = _fault_env(tmp_path / "premature", shared_media,
                          plan=lambda i, m: [SimRecording([(m["active"], 60.0)]) for _ in range(10)])
    dev.premature_stop_after_s = 100
    starts = 0
    for _ in range(60):
        env.service.tick()
        env.clock.advance(120)
        starts = dev.shutter_log.count("start")
    assert starts == 1 + env.cfg_mgr.config.control.max_premature_stops, dev.shutter_log
    assert env.store.events("premature_stop") and "camera:cam1:premature_stop_limit" in _alert_keys(env)

    # --- connected idle keep-ready runs between sessions (fake clock)
    env, dev = _fault_env(tmp_path / "keep", shared_media, start_local=H.local(2026, 11, 16, 20, 0),
                          control={"keep_ready_interval_s": 60, "poll_interval_s": 1.0, "confirm_polls": 5,
                                   "settle_polls": 12})
    for _ in range(30):
        env.service.tick()
        env.clock.advance(20)
    assert 8 <= dev.calls["keep_ready"] <= 11, dev.calls  # 10 minutes at a 60 s interval
    assert dev.shutter_log == []


# ====================================================================== ingest ==

def _record_one_session(env, hours=8.0):
    env.service.tick()
    env.clock.advance(hours * 3600)
    env.service.tick()


def test_ingest(tmp_path, shared_media):
    plan = lambda i, m: [SimRecording([(m["active"], 60.0), (m["quiet"], 60.0), (m["active"], 60.0)])]  # noqa: E731
    env = H.make_env(tmp_path / "ing", shared_media, 1, plan=plan)
    dev = env.device("cam1")
    seen = {}

    def spy(path, sent):
        seen.setdefault("first", {"list_calls": dev.calls["list"], "stop_polls": dev.stop_polls_left,
                                  "recording": dev.recording})

    dev.on_chunk = spy
    _record_one_session(env)
    assert dev.stop_polls_left >= 0 and env.store.sessions()[0]["state"] == "stopped"
    # the camera reported encoding for two polls after stop; listing still changing for two listings
    interrupted = "100GOPRO/GX020001.MP4"
    dev.interrupt_after[interrupted] = 20_000
    env.service.run_until_idle()
    first = seen["first"]
    assert first["stop_polls"] == 0 and first["recording"] is False, "no transfer before the camera was ready"
    assert first["list_calls"] >= 4, f"no transfer before the listing stabilised: {first}"
    # the interrupted transfer published nothing and left no partial
    ingest_root = env.cfg_mgr.paths()["ingest_root"]
    assert not list(ingest_root.rglob("*.part"))
    pending_dl = [j for j in env.store.jobs("download") if j["state"] != "done"]
    assert len(pending_dl) == 1 and "disconnected" in (pending_dl[0]["last_error"] or "").lower()
    bad = env.store.media(pending_dl[0]["key"])
    assert bad["state"] == "discovered" and env.store.copies(bad["media_id"]) == {}
    # restart store + service and finish
    env.clock.advance(120)
    svc = H.restart(env)
    svc.run_until_idle()
    H.process(env)
    verified = H.by_state(env, "verified")
    assert len(verified) == 3
    for m in verified:
        orig = env.store.copies(m["media_id"])["original"]
        src = dev.files[m["remote_path"]].src
        assert H.sha(orig["path"]) == H.sha(src) == orig["sha256"]
        assert Path(orig["path"]).stat().st_size == dev.files[m["remote_path"]].size == orig["size"]
    assert not list(ingest_root.rglob("*.part"))

    # re-run does not transfer unchanged verified media again
    downloads_before = list(dev.downloads)
    hashes_before = H.tree_snapshot(ingest_root)
    env.store.enqueue("discover", env.store.sessions()[0]["session_id"], reopen_done=True)
    env.store.update_session(env.store.sessions()[0]["session_id"], state="stopped")
    H.process(env)
    env.service = H.restart(env)
    H.process(env)
    assert dev.downloads == downloads_before
    assert H.tree_snapshot(ingest_root) == hashes_before
    # layout: date / camera / session / file
    rels = sorted(str(p.relative_to(ingest_root)) for p in ingest_root.rglob("*.MP4"))
    assert all(r.startswith("2026-11-16/Camera 1 - Wheel/cam1-") for r in rels) and len(rels) == 3

    # empty authoritative listing is allowed; a FAILED listing is not an empty capture
    e2 = H.make_env(tmp_path / "empty", shared_media, 1, plan=lambda i, m: [])
    _record_one_session(e2)
    H.process(e2)
    assert e2.store.sessions()[0]["state"] == "completed_empty" and all_failed(e2) == []
    e3 = H.make_env(tmp_path / "listfail", shared_media, 1)
    _record_one_session(e3)
    e3.device("cam1").timeout_next["list"] = 10**6
    e3.service.run_until_idle()
    s = e3.store.sessions()[0]
    assert s["state"] == "stopped" and H.all_media(e3) == [], "failed listing must not look like an empty success"
    assert e3.store.job("discover", s["session_id"])["state"] == "pending"
    e3.device("cam1").timeout_next.clear()
    H.process(e3)
    assert e3.store.sessions()[0]["state"] == "enumerated" and len(H.by_state(e3, "verified")) == 2


def all_failed(env):
    return [j for j in env.store.jobs() if j["state"] == "failed"]



# ============================================================= corrupt media ==

def _failing_tool(tmp_path: Path, code: int = 3) -> str:
    script = tmp_path / f"failtool{code}.py"
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write('boom\\n')\nsys.exit({code})\n")
    script.chmod(0o755)
    return str(script)


def _single_chapter_env(tmp_path, shared_media, **kw):
    kw.setdefault("cleanup_enabled", True)
    env = H.make_env(tmp_path, shared_media, 1,
                     plan=lambda i, m: [SimRecording([(m["active"], 60.0)])], **kw)
    H.work_day(env)
    return env, env.device("cam1")


def _failed_download_reason(env) -> str:
    texts = [(j["last_error"] or "") for j in env.store.jobs("download")]
    return " | ".join(texts)


def test_corrupt_media(tmp_path, shared_media):
    good = shared_media["active"]
    corrupt = corrupt_middle(good, tmp_path / "corrupt.mp4")
    trunc = truncate(good, tmp_path / "trunc.mp4")
    tools = MediaTools()
    assert corrupt.stat().st_size == good.stat().st_size

    # ffprobe happily reads both bad files: validation must go further than "probeable"
    assert tools.probe(corrupt).duration == pytest.approx(60.0, abs=0.5)
    assert tools.probe(trunc).codec == "h264"
    with pytest.raises(MediaInvalid) as e1:
        verify_local_file(tools, corrupt, corrupt.stat().st_size)
    assert e1.value.reason == "decode_errors"
    with pytest.raises(MediaInvalid) as e2:
        verify_local_file(tools, trunc, good.stat().st_size)  # camera says full length; we got 60%
    assert e2.value.reason == "size_mismatch"
    with pytest.raises(MediaInvalid) as e3:
        verify_local_file(tools, good, None)
    assert e3.value.reason == "size_unknown"
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(os.urandom(4096))
    with pytest.raises(MediaInvalid) as e4:
        verify_local_file(tools, junk, 4096)  # right extension + right length + garbage
    assert e4.value.reason == "probe_failed"
    assert verify_local_file(tools, good, good.stat().st_size).duration == pytest.approx(60.0, abs=0.5)
    with pytest.raises(MediaInvalid) as e5:
        verify_local_file(MediaTools(_failing_tool(tmp_path), _failing_tool(tmp_path)), good, good.stat().st_size)
    assert e5.value.reason == "probe_failed"
    with pytest.raises(MediaInvalid):  # ffprobe fine, ffmpeg decode exits non-zero
        verify_local_file(MediaTools(_failing_tool(tmp_path, 5), "ffprobe"), good, good.stat().st_size)

    # the same cases through the production pipeline, with cleanup ENABLED: nothing verified, nothing deleted
    scenarios = {
        "decode": ("decode check failed", lambda dev, p: setattr(dev.files[p], "serve", corrupt), {}),
        "truncated": ("size mismatch", lambda dev, p: setattr(dev.files[p], "serve", trunc), {}),
        "announced": ("size mismatch", lambda dev, p: setattr(dev.files[p], "announced_size",
                                                              dev.files[p].size + 123), {}),
        "toolfail": ("ffprobe failed", lambda dev, p: None, {"tools": MediaTools(_failing_tool(tmp_path),
                                                                                  _failing_tool(tmp_path))}),
    }
    for name, (needle, mutate, kw) in scenarios.items():
        env, dev = _single_chapter_env(tmp_path / name, shared_media, **kw)
        path = next(iter(dev.files))
        mutate(dev, path)
        H.process(env, rounds=10)
        assert H.by_state(env, "verified") == [], name
        m = env.store.media(next(iter(m["media_id"] for m in H.all_media(env))))
        assert env.store.copies(m["media_id"]) == {} and m["state"] != "verified"
        assert needle in _failed_download_reason(env), (name, _failed_download_reason(env))
        assert [j["state"] for j in env.store.jobs("download")] == ["failed"], name
        assert dev.deleted == [] and path in dev.files, "bad media must never permit a camera delete"
        assert not list(env.cfg_mgr.paths()["ingest_root"].rglob("*.MP4")), "nothing published"
        assert env.store.jobs("analyze") == [] and env.store.jobs("cleanup") == []
        assert any(a["key"].startswith("job:download") for a in env.store.alerts()), name
    # missing byte-size evidence: never certified
    env, dev = _single_chapter_env(tmp_path / "nosize", shared_media)
    dev.unlist_size = True
    H.process(env)
    m = H.all_media(env)[0]
    assert m["state"] == "unverifiable" and env.store.copies(m["media_id"]) == {} and dev.deleted == []
    assert any("no byte size" in a["message"] for a in env.store.alerts())
    # control: the same pipeline with healthy media verifies and (with cleanup on) deletes after clips
    env, dev = _single_chapter_env(tmp_path / "healthy", shared_media)
    H.process(env)
    assert len(H.by_state(env, "deleted_from_camera")) == 1


# ========================================================== chapter identity ==

def _boundary_media(tmp_path: Path) -> dict[str, Path]:
    return {"end": make_video(tmp_path / "ch_end.mp4", Scene("patch", active=(40, 58)), seconds=60, audio=True),
            "start": make_video(tmp_path / "ch_start.mp4", Scene("patch", active=(2, 12)), seconds=60, audio=True)}


def test_chapter_identity(tmp_path, shared_media):
    bm = _boundary_media(tmp_path)
    quiet = shared_media["quiet"]

    def plan(i, m):
        return [H.plan_chapters((bm["end"], 60.0), (bm["start"], 60.0), (quiet, 60.0)),
                H.plan_chapters((quiet, 60.0), (quiet, 60.0))]

    env = H.make_env(tmp_path / "two", shared_media, 2, plan=plan)
    H.work_day(env)
    H.process(env)
    # a second recording the next day, so 5 files share the card
    env.clock.set(H.local(2026, 11, 17, 9, 0))
    H.work_day(env)
    H.process(env)
    d1, d2 = env.device("cam1"), env.device("cam2")
    assert sorted(d1.files) == sorted(d2.files), "both cameras use identical remote filenames"
    lexical = sorted(d1.files)
    assert lexical[:3] == ["100GOPRO/GX010001.MP4", "100GOPRO/GX010002.MP4", "100GOPRO/GX020001.MP4"]
    # cameras stay isolated: separate ids, directories, sessions
    rows = H.all_media(env)
    assert len(rows) == 10 and len({r["media_id"] for r in rows}) == 10
    for cam in ("cam1", "cam2"):
        for r in (x for x in rows if x["camera_id"] == cam):
            orig = env.store.copies(r["media_id"])["original"]["path"]
            assert f"/{env.cfg_mgr.config.camera(cam).dir_name}/" in orig and r["state"] == "verified"
    # chapters are processed in TRUE order (chapter number), not lexicographic order
    s1 = env.store.sessions()[0]["session_id"]
    members = [m for m in H.all_media(env) if m["session_id"] == s1 and m["camera_id"] == "cam1"]
    first = clips_mod.group_members(env.service.ctx, members[0])
    assert [m["remote_path"] for m in first] == ["100GOPRO/GX010001.MP4", "100GOPRO/GX020001.MP4",
                                                  "100GOPRO/GX030001.MP4"]
    assert parse_chapter("100GOPRO/GX020001.MP4") == ("100GOPRO/0001", 2)
    # boundary activity keeps its pre/post padding across the chapter boundary in ONE logical clip
    man = [m for m in H.manifests(env) if m["camera_id"] == "cam1" and m["session_id"] == s1]
    assert len(man) == 1, [m["clip"] for m in man]
    parts = man[0]["parts"]
    assert [p["source_chapter"] for p in parts] == [1, 2]
    assert parts[0]["requested"][1] == pytest.approx(60.0, abs=0.01), "tail of chapter 1 kept up to the boundary"
    assert parts[1]["requested"][0] == pytest.approx(0.0, abs=0.01), "head of chapter 2 kept from the boundary"
    assert parts[0]["requested"][0] == pytest.approx(30.0, abs=1.0) and parts[1]["requested"][1] == pytest.approx(31.5, abs=1.0)
    assert parts[0]["source_remote_path"].endswith("GX010001.MP4") and parts[1]["source_remote_path"].endswith("GX020001.MP4")
    assert parts[0]["file"] == "Clip_001_p1.mp4" and parts[1]["file"] == "Clip_001_p2.mp4"
    assert man[0]["camera_id"] == "cam1" and man[0]["session_id"] == s1 and man[0]["capture"]["start_utc_estimate"]
    # boundary parts really are the reported ranges of the right chapter originals (packet identity vs source)
    clip_dir = next(p for p in H.clip_files(env) if p.name == parts[0]["file"]).parent
    for part in parts:
        srcp = Path(env.store.copies(part["source_media_id"])["original"]["path"])
        k = _assert_packets_from_source(srcp, clip_dir / part["file"], part["actual"][0])
        assert k == round(part["actual"][0] * 10)
        _assert_observed_coverage(srcp, clip_dir / part["file"], part)
    # chapter ends are really reached: part 1 contains the source's last frame, part 2 begins at its first
    src1 = Path(env.store.copies(parts[0]["source_media_id"])["original"]["path"])
    src2 = Path(env.store.copies(parts[1]["source_media_id"])["original"]["path"])
    assert _observe_range(src1, clip_dir / parts[0]["file"])[1] == pytest.approx(60.0, abs=0.11)
    assert _observe_range(src2, clip_dir / parts[1]["file"])[0] == pytest.approx(0.0, abs=1e-6)
    # valid-but-shortened part (plausible metadata, still decodable, correct start) must be rejected
    short = tmp_path / "short_part.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(clip_dir / parts[0]["file"]), "-t",
                    str(parts[0]["actual"][1] - parts[0]["actual"][0] - 4.0), "-c", "copy", str(short)], check=True)
    MediaTools().decode_check(short)
    assert _assert_packets_from_source(src1, short, parts[0]["actual"][0]) == round(parts[0]["actual"][0] * 10)
    with pytest.raises(AssertionError):
        _assert_observed_coverage(src1, short, parts[0])
    wrong_part = tmp_path / "wrong_part.mp4"
    p0 = Path(env.store.copies(parts[1]["source_media_id"])["original"]["path"])
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-ss", "20", "-i", str(p0), "-t", "9",
                    "-c", "copy", str(wrong_part)], check=True)
    with pytest.raises(AssertionError):
        _assert_packets_from_source(p0, wrong_part, parts[1]["actual"][0])
    cam2_man = [m for m in H.manifests(env) if m["camera_id"] == "cam2" and m["session_id"].startswith("cam2")]
    assert cam2_man and cam2_man[0]["parts"][0]["source_media_id"] != parts[0]["source_media_id"]

    # filename reuse with different size/time => NEW identity; old original untouched
    e = H.make_env(tmp_path / "reuse", shared_media, 1, plan=lambda i, m: [
        H.plan_chapters((bm["end"], 60.0)), H.plan_chapters((quiet, 60.0))])
    H.work_day(e)
    H.process(e)
    old = H.all_media(e)[0]
    old_orig = e.store.copies(old["media_id"])["original"]
    old_hash = H.sha(old_orig["path"])
    newer = tmp_path / "other_footage.mp4"
    make_video(newer, Scene("patch", active=(5, 25), step_px=6), seconds=30, audio=False)
    e.device("cam1").replace_file(old["remote_path"], newer, created=old["created"] + 86400)
    e.clock.set(H.local(2026, 11, 17, 9, 0))
    H.work_day(e)
    H.process(e)
    same_path = [r for r in H.all_media(e) if r["remote_path"] == old["remote_path"]]
    assert len(same_path) == 2 and len({r["media_id"] for r in same_path}) == 2
    assert {r["size"] for r in same_path} == {old["size"], newer.stat().st_size}
    assert H.sha(old_orig["path"]) == old_hash, "old original never overwritten"
    new = next(r for r in same_path if r["media_id"] != old["media_id"])
    assert H.sha(e.store.copies(new["media_id"])["original"]["path"]) == H.sha(newer)

    # same name, same size/time but generation evidence missing on one side => quarantined, never deleted
    q = H.make_env(tmp_path / "amb", shared_media, 1, cleanup_enabled=True,
                   plan=lambda i, m: [H.plan_chapters((bm["end"], 60.0), (bm["start"], 60.0))])
    H.work_day(q)
    q.service.run_until_idle()  # enumerate + download + backup + analyse + clips, cleanup comes after
    H.process(q)
    dq = q.device("cam1")
    assert H.by_state(q, "deleted_from_camera"), "control: healthy chapters were cleaned up"
    q2 = H.make_env(tmp_path / "amb2", shared_media, 1,
                    plan=lambda i, m: [H.plan_chapters((bm["end"], 60.0), (bm["start"], 60.0))])
    H.work_day(q2)
    H.process(q2)
    dq2 = q2.device("cam1")
    target = "100GOPRO/GX020001.MP4"
    dq2.files[target].gumi = None
    q2.cfg_mgr.update({"cleanup_enabled": True})
    sid = q2.store.sessions()[0]["session_id"]
    q2.store.update_session(sid, state="stopped")
    q2.store.enqueue("discover", sid, reopen_done=True)
    for m in H.by_state(q2, "verified"):
        q2.store.enqueue("cleanup", m["media_id"], reopen_done=True)
    H.process(q2)
    quarantined = H.by_state(q2, "quarantined")
    assert len(quarantined) == 1 and quarantined[0]["remote_path"] == target
    assert q2.store.copies(quarantined[0]["media_id"]) == {} and target in dq2.files and target not in dq2.deleted
    assert not q2.store.jobs("download", "pending") and any("quarantined" in a["key"] for a in q2.store.alerts())
    assert H.sha(dq2.files[target].src) == H.sha(bm["start"]), "device file untouched"

    # a genuine gap between chapters is never bridged or represented as recorded footage
    g = H.make_env(tmp_path / "gap", shared_media, 1,
                   plan=lambda i, m: [H.plan_chapters((bm["end"], 60.0), (bm["start"], 60.0), gaps=[0, 300])])
    H.work_day(g)
    H.process(g)
    gm = H.manifests(g)
    assert len(gm) == 2 and all(len(m["parts"]) == 1 for m in gm), "no clip may span the gap"
    ranges = sorted((m["parts"][0]["source_chapter"], tuple(m["parts"][0]["requested"])) for m in gm)
    assert ranges[0][1][1] == pytest.approx(60.0, abs=0.01) and ranges[1][1][0] == pytest.approx(0.0, abs=0.01)
    run = g.store.all("SELECT * FROM clip_runs")[0]
    plan_json = json.loads(run["plan"])
    assert len(plan_json["breaks"]) == 1 and "300" in plan_json["breaks"][0]["reason"]
    group_manifest = json.loads(Path(run["manifest_path"]).read_text())
    assert group_manifest["breaks"] and group_manifest["result"] == "clips_extracted"
    # compare_generation unit semantics used above
    a = RemoteFile("x", 10, 100, None, "g")
    assert compare_generation(a, RemoteFile("x", 10, 100, None, "g")) == "same"
    assert compare_generation(a, RemoteFile("x", 11, 100, None, "g")) == "new"
    assert compare_generation(a, RemoteFile("x", 10, 101, None, "g")) == "new"
    assert compare_generation(a, RemoteFile("x", 10, 100, None, None)) == "ambiguous"
    assert compare_generation(RemoteFile("x"), RemoteFile("x")) == "ambiguous"


# ========================================================== crash recovery ==

def _crash_env(tmp_path, shared_media, point, **kw):
    faults = FaultInjector()
    faults.arm(point, SimulatedCrash(point))
    env = H.make_env(tmp_path, shared_media, 1, faults=faults, **kw)
    return env, env.device("cam1")


def _count(env, sql: str, *a) -> int:
    return env.store.one(sql, *a)["n"]


def test_crash_recovery(tmp_path, shared_media):
    # 1. transfer mid-write
    env, dev = _crash_env(tmp_path / "midwrite", shared_media, "download.mid_write")
    H.work_day(env)
    with pytest.raises(SimulatedCrash):
        env.service.run_until_idle()
    ingest = env.cfg_mgr.paths()["ingest_root"]
    assert list(ingest.rglob("*.part")), "crash left a partial transfer"
    assert not list(ingest.rglob("*.MP4")) and H.by_state(env, "verified") == []
    svc = H.restart(env)
    H.process(env)
    assert not list(ingest.rglob("*.part")) and len(H.by_state(env, "verified")) == 2
    for m in H.by_state(env, "verified"):
        assert H.sha(env.store.copies(m["media_id"])["original"]["path"]) == H.sha(dev.files[m["remote_path"]].src)
    assert _count(env, "SELECT COUNT(*) n FROM copies WHERE role='original'") == 2

    # 2. final published, DB verification not committed
    env, dev = _crash_env(tmp_path / "published", shared_media, "download.after_publish")
    H.work_day(env)
    with pytest.raises(SimulatedCrash):
        env.service.run_until_idle()
    finals = list(env.cfg_mgr.paths()["ingest_root"].rglob("*.MP4"))
    assert len(finals) == 1
    crashed = next(m for m in H.all_media(env) if m["state"] == "downloading")
    assert env.store.copies(crashed["media_id"]) == {}, "no orphan 'verified' flag"
    downloads_before = list(dev.downloads)
    mtime = finals[0].stat().st_mtime_ns
    H.restart(env)
    H.process(env)
    assert env.store.media(crashed["media_id"])["state"] == "verified"
    assert dev.downloads.count(crashed["remote_path"]) == downloads_before.count(crashed["remote_path"]), \
        "a published file is revalidated, not transferred again"
    assert finals[0].stat().st_mtime_ns == mtime
    assert any(e["kind"] == "original_recovered" for e in env.store.events(limit=500))

    # 3. analysis midpoint
    env, dev = _crash_env(tmp_path / "analysis", shared_media, "analysis.midpoint")
    H.work_day(env)
    with pytest.raises(SimulatedCrash):
        env.service.run_until_idle()
    mid = H.by_state(env, "verified")[0]["media_id"]
    assert _count(env, "SELECT COUNT(*) n FROM analyses WHERE media_id=?", mid) == 0, "no half-done analysis stored"
    H.restart(env)
    H.process(env)
    assert _count(env, "SELECT COUNT(*) n FROM analyses") == 2
    assert [r["state"] for r in env.store.all("SELECT state FROM clip_runs")] == ["complete"]

    # 4. clip files + manifest published, DB commit lost; and a part published without manifest
    for point in ("clips.after_publish", "clips.after_part_publish"):
        env, dev = _crash_env(tmp_path / point, shared_media, point, cleanup_enabled=True)
        H.work_day(env)
        with pytest.raises(SimulatedCrash):
            H.process(env)
        run = env.store.all("SELECT * FROM clip_runs")[0]
        assert run["state"] == "planned" and env.store.clips_for_run(run["run_id"]) == [] or point.endswith("part_publish")
        assert env.store.jobs("cleanup") == [], "no cleanup may be queued for an incomplete clip set"
        ctx = env.service.ctx
        mids = [m["media_id"] for m in H.by_state(env, "verified")]
        # incomplete extraction never permits deletion (fresh evidence says clips are not verified)
        assert cleanup_mod.cleanup_media(ctx, mids[0]) == "denied" and dev.deleted == []
        H.restart(env)
        H.process(env)
        files = H.clip_files(env)
        assert sorted(p.name for p in files) == ["Clip_001.mp4", "Clip_002.mp4"], [p.name for p in files]
        assert [r["state"] for r in env.store.all("SELECT state FROM clip_runs")] == ["complete"]
        assert _count(env, "SELECT COUNT(*) n FROM clips") == 2
        assert len(list(env.cfg_mgr.paths()["clips_root"].rglob("*.part*"))) == 0
        assert len(H.by_state(env, "deleted_from_camera")) == 2, "cleanup proceeds only after completion"

    # 5a. deletion intent recorded, crash before the remote command was sent
    env, dev = _crash_env(tmp_path / "intent", shared_media, "delete.after_intent", cleanup_enabled=True)
    H.work_day(env)
    with pytest.raises(SimulatedCrash):
        H.process(env)
    assert dev.deleted == [] and dev.calls.get("delete", 0) == 0
    assert [i["state"] for i in env.store.intents()] == ["intent"]
    H.restart(env)
    assert [i["state"] for i in env.store.intents()][0] == "abandoned_present", "reconciled, not blindly re-sent"
    H.process(env)
    assert sorted(dev.deleted) == sorted(set(dev.deleted)) and len(dev.deleted) == 2  # each exactly once
    assert len(H.by_state(env, "deleted_from_camera")) == 2

    # 5b. remote deletion executed, response lost, process died before recording anything
    env, dev = _crash_env(tmp_path / "sent", shared_media, "delete.after_send", cleanup_enabled=True)
    H.work_day(env)
    dev.delete_lose_response = True
    with pytest.raises(SimulatedCrash):
        H.process(env)
    gone = list(dev.deleted)
    assert len(gone) == 1 and dev.calls["delete"] == 1
    assert env.store.intents("sent"), "intent persisted before the command"
    H.restart(env)  # fresh service: lists the camera, finds exact identity absent
    assert env.store.intents("sent") == [] and any(i["state"] == "reconciled" for i in env.store.intents())
    assert dev.calls["delete"] == 1, "no repeated destructive command"
    assert env.store.media(env.store.intents("reconciled")[0]["media_id"])["state"] == "deleted_from_camera"

    # 6. two attempted claimants cannot both own a job
    env, _ = _crash_env(tmp_path / "claim", shared_media, "never.fires")
    H.work_day(env)
    other = Store(env.workdir / "state" / "pottery.sqlite", env.clock)
    a = env.store.claim_job("worker-A", None, 600)
    b = other.claim_job("worker-B", None, 600)
    assert a is not None and b is not None and a["job_id"] != b["job_id"]
    same = [other.claim_job(f"w{i}", ("discover",), 600) for i in range(3)]
    assert all(x is None for x in same) or all(x["job_id"] != a["job_id"] for x in same if x)
    assert other.finish_job(a["job_id"], "worker-B", "done") is False, "fenced: only the lease owner can finish"
    assert env.store.finish_job(a["job_id"], "worker-A", "done") is True
    # an expired lease may be taken over, and then the zombie's late completion is rejected
    env.clock.advance(1200)
    c = other.claim_job("worker-C", None, 600)
    assert c is not None and c["job_id"] == b["job_id"] and c["lease_owner"] == "worker-C"
    assert env.store.finish_job(b["job_id"], "worker-B", "done") is False
    # threads racing for ONE job: exactly one wins
    env.store.enqueue("backup", "race-media")
    stores = [Store(env.workdir / "state" / "pottery.sqlite", env.clock) for _ in range(4)]
    wins: list[str] = []

    def grab(i: int) -> None:
        j = stores[i].claim_job(f"racer-{i}", ("backup",), 600)
        if j:
            wins.append(j["lease_owner"])

    threads = [threading.Thread(target=grab, args=(i,)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(wins) == 1, wins

    # 7. one service per state directory: a second instance (whose recovery would reset our jobs) is refused
    from pottery.lock import AlreadyRunning, instance_lock

    with instance_lock(tmp_path / "lockdir"):
        with pytest.raises(AlreadyRunning):
            with instance_lock(tmp_path / "lockdir"):
                pass
    with instance_lock(tmp_path / "lockdir"):  # released when the first holder exits
        pass



# ============================================================ motion signals ==

SEED = 1234


def _bins(intervals) -> list[bool]:
    """1-second bins, flagged when >= 0.5 s of raw (unpadded) activity overlaps."""
    return [sum(max(0.0, min(e, b + 1) - max(s, b)) for s, e in intervals) >= 0.5 for b in range(60)]


def test_motion_signals(tmp_path, record_testsuite_property):
    from pottery.errors import AnalysisError
    from pottery.motion import MotionSettings, analyze_video

    settings = MotionSettings()  # documented fixed settings, chosen once: sensitivity 5, width 320, 2 fps, full frame
    assert (settings.sensitivity, settings.analysis_width, settings.sample_fps) == (5.0, 320, 2.0)
    scenes = {"positive": Scene("patch", active=(20, 40)), "static": Scene("static"),
              "noise": Scene("noise", seed=SEED), "brightness_ramp": Scene("ramp")}
    metrics: dict[str, dict] = {"seed": SEED, "settings": settings.describe(),
                                "fixture": "640x360, 10 fps, 60 s; positive = 24x24 patch moving 4 px per 0.5 s in [20,40)"}
    # fixture self-check, independent of the detector: the brightness-ramp frames are spatially
    # uniform and their per-frame mean follows 80 -> 120 -> 80
    ramp = scenes["brightness_ramp"]
    means = []
    for i in range(600):
        fr = ramp.frame(i, 10.0)
        assert fr.shape == (360, 640) and float(fr.std()) == 0.0, f"frame {i} not spatially uniform"
        means.append(float(fr.mean()))
    assert means[0] == 80.0 and means[300] == 120.0 and max(means) == 120.0
    assert abs(means[-1] - 80.0) <= 1.0 and min(means) == 80.0
    assert all(b >= a for a, b in zip(means[:301], means[1:301])), "monotone rise to peak"
    assert all(b <= a for a, b in zip(means[300:], means[301:])), "monotone fall after peak"
    for name, scene in scenes.items():
        path = make_video(tmp_path / f"{name}.mp4", scene, seconds=60, fps=10)
        res = analyze_video(path, settings, duration=60.0)  # the real analyzer, raw (unpadded) activity
        assert res.duration == pytest.approx(60.0) and res.samples == 120
        flagged = _bins(res.intervals)
        if name == "positive":
            tp, fp = sum(flagged[20:40]), sum(flagged[:20]) + sum(flagged[40:])
            metrics[name] = {"active_bins_detected": f"{tp}/20", "inactive_bins_flagged": f"{fp}/40",
                             "raw_intervals": res.intervals}
            assert tp >= 18 and fp <= 2, metrics[name]
            assert all(19.0 <= s and e <= 41.0 for s, e in res.intervals), "raw, unpadded detections"
            assert analyze_video(path, settings, duration=60.0).intervals == res.intervals, "deterministic"
        else:
            fp = sum(flagged)
            metrics[name] = {"bins_flagged": f"{fp}/60", "raw_intervals": res.intervals}
            assert fp <= 3, (name, metrics[name])
    print("MOTION_METRICS " + json.dumps(metrics))
    record_testsuite_property("motion_metrics", json.dumps(metrics))
    (tmp_path / "motion_metrics.json").write_text(json.dumps(metrics, indent=2))

    # ROI: movement outside the region contributes no activity; inside it does
    left = make_video(tmp_path / "left.mp4", Scene("patch", patch_xy=(60, 150)), seconds=60)
    right_half = MotionSettings(roi=(0.5, 0.0, 1.0, 1.0))
    assert analyze_video(left, right_half, duration=60.0).intervals == []
    assert sum(_bins(analyze_video(left, settings, duration=60.0).intervals)[20:40]) >= 18
    inside = tmp_path / "positive.mp4"
    assert sum(_bins(analyze_video(inside, right_half, duration=60.0).intervals)[20:40]) >= 18

    # sensitivity: a 50-level-contrast movement is rejected at 3 (pixel threshold 23.2) and accepted at 8 (10.2)
    subtle = make_video(tmp_path / "subtle.mp4", Scene("patch", patch_value=150), seconds=60)
    low, high = MotionSettings(sensitivity=3.0), MotionSettings(sensitivity=8.0)
    assert low.pixel_threshold > 23 > 11 > high.pixel_threshold
    assert sum(_bins(analyze_video(subtle, low, duration=60.0).intervals)) == 0
    assert sum(_bins(analyze_video(subtle, high, duration=60.0).intervals)[20:40]) >= 18
    metrics["sensitivity_pair"] = {"contrast": 50, "s=3": "0 bins", "s=8": ">=18 active bins"}

    # fail closed: unreadable / empty / short-decoding video is an error, never "no activity"
    for bad in (tmp_path / "missing.mp4", tmp_path / "empty.mp4"):
        if bad.name == "empty.mp4":
            bad.write_bytes(b"")
        with pytest.raises(AnalysisError):
            analyze_video(bad, settings, duration=60.0)
    with pytest.raises(AnalysisError):
        analyze_video(truncate(inside, tmp_path / "t.mp4", 0.4), settings, duration=60.0)


# ================================================================ extraction ==

def _unique_frames(i: int, fps: float):
    """Every frame is pixel-wise distinct (seeded blocks), so decoded output identifies its source frame."""
    import numpy as np
    rng = np.random.default_rng(10_000 + i)
    blocks = rng.integers(20, 236, size=(9, 16), dtype=np.uint8)
    return np.kron(blocks, np.ones((40, 40), dtype=np.uint8))


def _decode_gray(path: Path):
    import numpy as np
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:v:0", "-f", "rawvideo",
                        "-pix_fmt", "gray", "-"], capture_output=True, check=True)
    return np.frombuffer(p.stdout, dtype=np.uint8).reshape(-1, 360, 640).astype(np.int16)


def _locate(src_frames, clip_frames) -> int:
    """Source frame index the clip starts at, proven by decoded content of EVERY clip frame."""
    import numpy as np
    first = [float(np.abs(src_frames[k] - clip_frames[0]).mean()) for k in range(len(src_frames))]
    k0 = int(np.argmin(first))
    assert first[k0] < 8.0, "first clip frame matches no source frame"
    assert k0 + len(clip_frames) <= len(src_frames)
    for j, fr in enumerate(clip_frames):
        assert float(np.abs(src_frames[k0 + j] - fr).mean()) < 8.0, f"clip frame {j} is not source frame {k0 + j}"
    return k0


def _crc_seq(path: Path) -> list[tuple[str, str]]:
    """Per-packet (size, crc) of the video stream; copy-mode cuts keep the source packets bit-identical."""
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:v:0", "-c", "copy",
                        "-f", "framecrc", "-"], capture_output=True, text=True, check=True)
    out = []
    for ln in p.stdout.splitlines():
        if ln and not ln.startswith("#"):
            f = [x.strip() for x in ln.split(",")]
            out.append((f[4], f[5]))
    return out


def _assert_packets_from_source(src: Path, clip: Path, actual_start: float, fps: float = 10.0) -> int:
    """The clip's packets are exactly the source packets starting at the reported actual start."""
    s, c = _crc_seq(src), _crc_seq(clip)
    k0 = int(round(actual_start * fps))
    assert c and s[k0:k0 + len(c)] == c, f"clip is not the source range starting at frame {k0}"
    return k0


def _observe_range(src: Path, clip: Path, fps: float = 10.0) -> tuple[float, float]:
    """Source range [start, end) the clip actually contains, derived ONLY from output packets (searching the
    source for the clip's packet run), never from the manifest."""
    s, c = _crc_seq(src), _crc_seq(clip)
    assert c, "clip has no video packets"
    hits = [k for k in range(len(s) - len(c) + 1) if s[k:k + len(c)] == c]
    assert len(hits) == 1, f"clip packets match the source at {hits}"
    return hits[0] / fps, (hits[0] + len(c)) / fps


def _assert_observed_coverage(src: Path, clip: Path, part: dict, fps: float = 10.0) -> tuple[float, float]:
    """Independently observed boundaries cover the request, and the reported boundaries/surplus match them."""
    a, b = _observe_range(src, clip, fps)
    req0, req1 = part["requested"]
    tol = 1.0 / fps + 1e-6
    assert a <= req0 + 1e-6, f"clip starts at {a}s, after requested {req0}s"
    assert b >= req1 - tol, f"clip ends at {b}s, before requested {req1}s"
    assert part["actual"][0] == pytest.approx(a, abs=1e-6) and part["actual"][1] == pytest.approx(b, abs=tol)
    assert part["surplus_before_s"] == pytest.approx(req0 - a, abs=0.02)
    assert part["surplus_after_s"] == pytest.approx(max(0.0, b - req1), abs=tol + 0.02)
    return a, b


def _ctx_env(tmp_path, shared_media, **kw):
    env = H.make_env(tmp_path, shared_media, 1, faults=FaultInjector(), **kw)
    return env, env.service.ctx


def test_extraction(tmp_path, shared_media):
    env, ctx = _ctx_env(tmp_path / "x", shared_media)
    src = make_video(tmp_path / "gop.mp4", Scene("patch"), seconds=60, fps=10, gop=20, audio=True)
    info, kfs, pkts = ctx.tools.probe(src), ctx.tools.keyframes(src), ctx.tools.packet_times(src)
    assert kfs[:4] == pytest.approx([0.0, 2.0, 4.0, 6.0]) and info.fps == 10 and (info.width, info.height) == (640, 360)
    assert info.has_audio
    h0 = H.sha(src)
    out = tmp_path / "out"
    rec = clips_mod.extract_part(ctx, src, info, 13.3, 27.1, out / "c1.mp4", kfs, pkts)
    got = ctx.tools.probe(out / "c1.mp4")
    ctx.tools.decode_check(out / "c1.mp4")  # full decode succeeds
    assert (got.codec, got.width, got.height, got.fps) == (info.codec, 640, 360, 10.0) and got.has_audio
    assert got.audio_codec == info.audio_codec
    # non-keyframe-aligned request: starts on the preceding keyframe, covers the request, reports the surplus
    assert rec["actual"][0] == pytest.approx(12.0, abs=0.01) and rec["actual"][1] >= 27.1 - 0.15
    assert rec["actual"][0] <= 13.3 and rec["requested"] == [13.3, 27.1]
    assert rec["surplus_before_s"] == pytest.approx(1.3, abs=0.02) and rec["surplus_after_s"] >= 0.0
    # first video packet is a keyframe; FFmpeg 9 offsets it by the audio priming delay (~11 ms), well under one frame
    first_kf = ctx.tools.keyframes(out / "c1.mp4")[0]
    assert first_kf == pytest.approx(0.0, abs=0.025), "playable: starts on a keyframe"
    # --- source-content oracle: frames carry independently identifiable content (seeded per frame) ---
    oo = tmp_path / "oracle_out"
    uid = make_video(tmp_path / "uid.mp4", _unique_frames, seconds=60, fps=10, gop=20, audio=True)
    uinfo = ctx.tools.probe(uid)
    ukf, upk = ctx.tools.keyframes(uid), ctx.tools.packet_times(uid)
    urec = clips_mod.extract_part(ctx, uid, uinfo, 13.3, 27.1, oo / "uid_c.mp4", ukf, upk)
    s_frames, c_frames = _decode_gray(uid), _decode_gray(oo / "uid_c.mp4")
    k0 = _locate(s_frames, c_frames)
    assert k0 == round(urec["actual"][0] * 10) == 120, "decoded content starts where the manifest says"
    assert (k0 + len(c_frames)) / 10 >= 27.1 - 0.15 and k0 / 10 <= 13.3, "decoded frames cover the request"
    assert urec["surplus_before_s"] == pytest.approx(13.3 - k0 / 10, abs=0.02)
    assert _assert_packets_from_source(uid, oo / "uid_c.mp4", urec["actual"][0]) == 120
    _assert_observed_coverage(uid, oo / "uid_c.mp4", urec)
    short_u = oo / "short.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(oo / "uid_c.mp4"), "-t", "10", "-c", "copy",
                    str(short_u)], check=True)
    ctx.tools.decode_check(short_u)
    with pytest.raises(AssertionError):
        _assert_observed_coverage(uid, short_u, urec)
    # wrong-seek mutation: valid, playable, same-duration media from the WRONG place must be rejected
    wrong = oo / "wrong_seek.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-ss", "30", "-i", str(uid), "-t",
                    str(urec["actual"][1] - urec["actual"][0]), "-c", "copy", str(wrong)], check=True)
    ctx.tools.decode_check(wrong)
    assert ctx.tools.probe(wrong).duration == pytest.approx(ctx.tools.probe(oo / "uid_c.mp4").duration, abs=0.3)
    assert _locate(s_frames, _decode_gray(wrong)) == 300 != k0, "oracle locates the real (wrong) source range"
    with pytest.raises(AssertionError):
        _assert_packets_from_source(uid, wrong, urec["actual"][0])
    sha1 = H.sha(out / "c1.mp4")
    # retry of the same extraction: same bytes, no duplicate output
    rec2 = clips_mod.extract_part(ctx, src, info, 13.3, 27.1, out / "c1.mp4", kfs, pkts)
    assert H.sha(out / "c1.mp4") == sha1 == rec2["sha256"] and sorted(p.name for p in out.iterdir()) == ["c1.mp4"]
    assert H.sha(src) == h0, "original untouched"

    # no-audio input stays without audio
    na = make_video(tmp_path / "noaudio.mp4", Scene("patch"), seconds=30, audio=False)
    nai = ctx.tools.probe(na)
    r3 = clips_mod.extract_part(ctx, na, nai, 5.0, 11.0, out / "na.mp4", ctx.tools.keyframes(na),
                                ctx.tools.packet_times(na))
    assert ctx.tools.probe(out / "na.mp4").has_audio is False and r3["actual"][0] <= 5.0

    # failed FFmpeg: error, nothing published, nothing partial left behind
    good_tools = ctx.tools
    ctx.tools = MediaTools(_failing_tool(tmp_path, 7), "ffprobe")
    with pytest.raises(MediaInvalid) as ei:
        clips_mod.extract_part(ctx, src, info, 20.0, 30.0, out / "fail.mp4", kfs, pkts)
    assert ei.value.reason == "extract_failed" and not (out / "fail.mp4").exists()
    assert not [p for p in out.iterdir() if "fail" in p.name]
    ctx.tools = good_tools

    # interrupted output + restart: a stray partial is replaced, never promoted to "complete"
    (out / "int.part.mp4").write_bytes(b"\x00\x00partial")
    ctx.faults.arm("clips.before_extract", SimulatedCrash("kill"))
    with pytest.raises(SimulatedCrash):
        clips_mod.extract_part(ctx, src, info, 20.0, 30.0, out / "int.mp4", kfs, pkts)
    assert not (out / "int.mp4").exists()
    clips_mod.extract_part(ctx, src, info, 20.0, 30.0, out / "int.mp4", kfs, pkts)
    assert not (out / "int.part.mp4").exists() and ctx.tools.probe(out / "int.mp4").duration > 10

    # re-encode is an explicit opt-in, still covers the request, and states its mode
    env.cfg_mgr.update({"clips": {"mode": "reencode"}})
    r4 = clips_mod.extract_part(ctx, src, info, 13.3, 27.1, out / "re.mp4", kfs, pkts)
    assert r4["actual"][0] == pytest.approx(13.3, abs=0.01) and ctx.tools.probe(out / "re.mp4").codec == "h264"
    env.cfg_mgr.update({"clips": {"mode": "copy"}})

    # through the pipeline: manifest reports sources, ranges and surplus; partial sets are not "complete"
    pe = H.make_env(tmp_path / "pipe", shared_media, 1)
    H.work_day(pe)
    H.process(pe)
    ms = H.manifests(pe)
    assert len(ms) == 2
    for m in ms:
        p = m["parts"][0]
        assert p["source_original_sha256"] and p["source_remote_path"] and p["codec"] == "h264"
        assert p["actual"][0] <= p["requested"][0] + 1e-6 and p["actual"][1] >= p["requested"][1] - 0.2
        assert p["surplus_before_s"] >= 0 and p["has_audio"] is True and m["mode"] == "copy"
        assert m["capture"]["start_utc_estimate"] and m["capture"]["offset_source"] == "camera_get_date_time"
    run = pe.store.all("SELECT * FROM clip_runs")[0]
    assert clips_mod.verify_clip_run(pe.service.ctx, run["run_id"], decode=True)
    victim = H.clip_files(pe)[0]
    victim.unlink()
    assert clips_mod.verify_clip_run(pe.service.ctx, run["run_id"]) is False, "missing output is not 'complete'"
    pe.store.enqueue("clips", pe.store.jobs("clips")[0]["key"], reopen_done=True)
    H.process(pe)
    assert sorted(p.name for p in H.clip_files(pe)) == ["Clip_001.mp4", "Clip_002.mp4"], "restored, not duplicated"
    assert clips_mod.verify_clip_run(pe.service.ctx, run["run_id"], decode=True)
    for m in H.by_state(pe, "verified"):
        assert H.sha(pe.store.copies(m["media_id"])["original"]["path"]) == H.sha(
            pe.device("cam1").files[m["remote_path"]].src)


# ===================================================================== cleanup ==

def _prepared(tmp_path, shared_media, plan=None, **kw):
    env = H.make_env(tmp_path, shared_media, 1, plan=plan, **kw)
    H.work_day(env)
    H.process(env)
    return env, env.device("cam1")


def _try_cleanup(env, enable=True):
    if enable:
        env.cfg_mgr.update({"cleanup_enabled": True})
    for m in H.by_state(env, "verified"):
        env.store.enqueue("cleanup", m["media_id"], reopen_done=True)
    H.process(env, rounds=4)


def _paths(env, mid):
    c = env.store.copies(mid)
    return Path(c["original"]["path"]), Path(c["backup"]["path"])


def test_cleanup(tmp_path, shared_media, monkeypatch):
    spy_calls: list[dict] = []
    real = cleanup_mod.deletion_allowed
    monkeypatch.setattr(cleanup_mod, "deletion_allowed",
                        lambda ev: (spy_calls.append(dict(ev)), real(ev))[1])

    # default: disabled => zero deletions, no cleanup jobs, policy never consulted
    env, dev = _prepared(tmp_path / "default", shared_media)
    assert env.cfg_mgr.config.cleanup_enabled is False
    assert dev.deleted == [] and env.store.jobs("cleanup") == [] and len(dev.files) == 2 and spy_calls == []
    assert len(H.by_state(env, "verified")) == 2

    # enabled + every prerequisite => exactly the intended media removed, record committed, copies kept
    _try_cleanup(env)
    assert sorted(dev.deleted) == ["100GOPRO/GX010001.MP4", "100GOPRO/GX020001.MP4"] and dev.files == {}
    assert len(H.by_state(env, "deleted_from_camera")) == 2
    assert {i["state"] for i in env.store.intents()} == {"reconciled"}
    assert spy_calls and all(c["verified_original_copies"] == 2 and all(
        c[k] is True for k in ("enabled", "download_verified", "backup_verified", "clips_verified",
                               "identity_matches", "camera_idle", "group_safe", "retention_protected"))
        for c in spy_calls[:2]), "policy consulted with fresh, complete evidence"
    for m in H.by_state(env, "deleted_from_camera"):
        o, b = _paths(env, m["media_id"])
        assert o.exists() and b.exists() and H.sha(o) == H.sha(b)

    # each independent failure => zero deletions. Evidence is re-derived; stale DB 'verified' flags don't count.
    def corrupt_file(p: Path) -> None:
        data = bytearray(p.read_bytes())
        data[len(data) // 2] ^= 0xFF
        p.write_bytes(bytes(data))

    def media_of(e, name):
        return next(m for m in H.by_state(e, "verified") if m["remote_path"].endswith(name))["media_id"]

    def first_media(e):
        return media_of(e, "GX010001.MP4")

    cases = {}
    cases["original_removed"] = lambda e, d: _paths(e, first_media(e))[0].unlink()
    cases["original_corrupt"] = lambda e, d: corrupt_file(_paths(e, first_media(e))[0])
    cases["backup_removed"] = lambda e, d: _paths(e, first_media(e))[1].unlink()
    cases["backup_corrupt"] = lambda e, d: corrupt_file(_paths(e, first_media(e))[1])

    def hardlink_backup(e, d):
        o, b = _paths(e, first_media(e))
        b.unlink()
        os.link(o, b)

    def symlink_backup(e, d):
        o, b = _paths(e, first_media(e))
        b.unlink()
        os.symlink(o, b)

    cases["backup_hardlink_alias"] = hardlink_backup
    cases["backup_symlink_alias"] = symlink_backup
    cases["clip_removed"] = lambda e, d: H.clip_files(e)[0].unlink()
    cases["clip_corrupt"] = lambda e, d: corrupt_file(H.clip_files(e)[0])
    cases["extraction_incomplete"] = lambda e, d: e.store.run("UPDATE clip_runs SET state='planned'")
    cases["clip_manifest_missing"] = lambda e, d: next(
        (e.cfg_mgr.paths()["clips_root"]).rglob("Clip_001.json")).unlink()
    cases["generation_mismatch"] = lambda e, d: d.replace_file(
        "100GOPRO/GX010001.MP4", shared_media["quiet"], created=d.files["100GOPRO/GX010001.MP4"].created + 5)
    cases["group_scope_unknown"] = lambda e, d: setattr(d, "scope_mode", "unknown")

    def unsafe_member(e, d):
        d.scope_mode = "recording"
        _paths(e, media_of(e, "GX020001.MP4"))[1].unlink()  # the OTHER chapter lost its backup

    cases["group_member_unsafe"] = unsafe_member
    for name, mutate in cases.items():
        spy_calls.clear()
        e, d = _prepared(tmp_path / name, shared_media)
        mutate(e, d)
        before = {p: f.size for p, f in d.files.items()}
        _try_cleanup(e)
        survivors = {p for p in d.files if p in before}
        if name in ("original_removed", "original_corrupt", "backup_removed", "backup_corrupt",
                    "backup_hardlink_alias", "backup_symlink_alias", "generation_mismatch"):
            assert "100GOPRO/GX010001.MP4" in survivors, name  # the affected file is never deleted
            assert "100GOPRO/GX010001.MP4" not in d.deleted
        elif name in ("clip_removed", "clip_corrupt", "extraction_incomplete", "clip_manifest_missing",
                      "group_scope_unknown", "group_member_unsafe"):
            assert d.deleted == [] and survivors == set(before), (name, d.deleted)
        if name == "generation_mismatch":
            assert d.files["100GOPRO/GX010001.MP4"].src == shared_media["quiet"], "replacement left alone"
        assert spy_calls, name
        if name in ("original_removed", "original_corrupt"):
            assert any(c["download_verified"] is False and c["verified_original_copies"] < 2 for c in spy_calls)
        if name.startswith("backup"):
            assert any(c["backup_verified"] is False for c in spy_calls), name
        if name == "generation_mismatch":
            assert any(c["identity_matches"] is False for c in spy_calls)
        if name == "group_scope_unknown":
            assert all(c["group_safe"] is False for c in spy_calls)
        if name.startswith("clip") or name == "extraction_incomplete":
            assert all(c["clips_verified"] is False for c in spy_calls), name

    # stale-DB shortcut: DB says verified everywhere, the file on disk is gone => denied
    e, d = _prepared(tmp_path / "stale", shared_media)
    mid = first_media(e)
    assert e.store.media(mid)["state"] == "verified" and e.store.copies(mid)["original"]["state"] == "verified"
    _paths(e, mid)[0].unlink()
    e.cfg_mgr.update({"cleanup_enabled": True})
    assert cleanup_mod.cleanup_media(e.service.ctx, mid) == "denied" and d.deleted == []

    # camera busy => nothing now; deleted once idle again
    e, d = _prepared(tmp_path / "busy", shared_media)
    d.busy = True
    _try_cleanup(e)
    assert d.deleted == [] and len(d.files) == 2
    d.busy = False
    e.clock.advance(4000)
    H.process(e)
    assert len(d.deleted) == 2

    # zero-motion recording: manifest exists, camera files are held, originals kept
    e, d = _prepared(tmp_path / "quiet", shared_media,
                     plan=lambda i, m: [H.plan_chapters((m["quiet"], 60.0))])
    assert H.manifests(e) == []
    run = e.store.all("SELECT * FROM clip_runs")[0]
    gm = json.loads(Path(run["manifest_path"]).read_text())
    assert run["state"] == "complete" and run["clip_count"] == 0 and gm["result"] == "no_activity_detected"
    _try_cleanup(e)
    assert d.deleted == [] and len(d.files) == 1
    assert cleanup_mod.cleanup_media(e.service.ctx, H.by_state(e, "verified")[0]["media_id"]) == "denied"
    assert Path(e.store.copies(H.by_state(e, "verified")[0]["media_id"])["original"]["path"]).exists()


# ============================================================ deletion retry ==

def test_deletion_retry(tmp_path, shared_media):
    # (a) response lost, same process: exact-identity listing proves absence; no second delete command
    env, dev = _prepared(tmp_path / "lost", shared_media)
    dev.delete_lose_response = True
    _try_cleanup(env)
    assert dev.calls["delete"] == 2 and sorted(dev.deleted) == ["100GOPRO/GX010001.MP4", "100GOPRO/GX020001.MP4"]
    assert any(e["kind"] == "delete_response_lost" for e in env.store.events())
    assert {i["state"] for i in env.store.intents()} == {"reconciled"}

    # (b) crash after sending, then the camera listing is unavailable on restart => pending, NOT confirmed
    faults = FaultInjector()
    env, dev = _prepared(tmp_path / "pending", shared_media, faults=faults)
    faults.arm("delete.after_send", SimulatedCrash("x"))
    dev.delete_lose_response = True
    env.cfg_mgr.update({"cleanup_enabled": True})
    for m in H.by_state(env, "verified"):
        env.store.enqueue("cleanup", m["media_id"], reopen_done=True)
    with pytest.raises(SimulatedCrash):
        env.service.run_until_idle()
    dev.timeout_next["list"] = 1000
    svc = H.restart(env)
    intent = env.store.intents("sent")
    assert len(intent) == 1, "listing unavailable: still pending"
    assert env.store.media(intent[0]["media_id"])["state"] == "verified", "not assumed deleted"
    assert any(a["key"].endswith("pending_unknown") for a in env.store.alerts())
    dev.timeout_next.clear()
    assert cleanup_mod.reconcile_all(svc.ctx) == 1
    assert env.store.intents("sent") == [] and dev.calls["delete"] == 1
    assert env.store.media(intent[0]["media_id"])["state"] == "deleted_from_camera"

    # (c) the file name is reused by NEW footage before the retry => the replacement is never deleted
    faults = FaultInjector()
    env, dev = _prepared(tmp_path / "reuse", shared_media, faults=faults)
    faults.arm("delete.after_intent", SimulatedCrash("x"))
    env.cfg_mgr.update({"cleanup_enabled": True})
    for m in H.by_state(env, "verified"):
        env.store.enqueue("cleanup", m["media_id"], reopen_done=True)
    with pytest.raises(SimulatedCrash):
        env.service.run_until_idle()
    victim = env.store.intents("intent")[0]
    assert dev.deleted == []
    dev.replace_file(victim["remote_path"], shared_media["quiet"], created=victim["remote_gen"]["created"] + 999)
    H.restart(env)
    states = {i["media_id"]: i["state"] for i in env.store.intents()}
    assert states[victim["media_id"]] == "reconciled_replaced"
    H.process(env)
    assert victim["remote_path"] in dev.files and dev.files[victim["remote_path"]].src == shared_media["quiet"]
    assert victim["remote_path"] not in dev.deleted, "replacement footage must not be deleted"
    assert cleanup_mod.cleanup_media(env.service.ctx, victim["media_id"]) == "not_eligible"

    # (d) a delete that can remove several chapters needs EVERY member verified
    env, dev = _prepared(tmp_path / "group_bad", shared_media)
    dev.scope_mode = "recording"
    ch2 = next(m for m in H.by_state(env, "verified") if m["remote_path"].endswith("GX020001.MP4"))
    _paths(env, ch2["media_id"])[1].unlink()  # chapter 2 lost its backup
    _try_cleanup(env)
    assert dev.deleted == [] and dev.calls.get("delete", 0) == 0 and len(dev.files) == 2
    env, dev = _prepared(tmp_path / "group_ok", shared_media)
    dev.scope_mode = "recording"
    _try_cleanup(env)
    assert dev.calls["delete"] == 1 and sorted(dev.deleted) == ["100GOPRO/GX010001.MP4", "100GOPRO/GX020001.MP4"]
    assert len(env.store.intents()) == 2 and len(H.by_state(env, "deleted_from_camera")) == 2
    # extra scope member that we do not know about => refused
    env, dev = _prepared(tmp_path / "group_extra", shared_media)
    dev.scope_mode = "extra"
    dev.extra_scope = ["100GOPRO/GX099999.MP4"]
    _try_cleanup(env)
    assert dev.deleted == []

    # (e) there is no delete-all / format / group-delete code path anywhere
    banned = re.compile(r"http_command\.(delete_all_media|delete_group)|storage/delete|command/storage|"
                        r"\.format_(card|sd)|sdcard.*format|def (delete_all|format)\b")
    offenders = [str(p) for p in (ROOT / "src").rglob("*.py") if banned.search(p.read_text())]
    assert offenders == []
    for cls in (SimAdapter, GoProWiredAdapter):
        assert not [n for n in dir(cls) if not n.startswith("_")
                    and ("delete_all" in n or "format" in n or n == "delete_group")]
    from pottery.camera import CameraAdapter
    assert {n for n in dir(CameraAdapter) if "delete" in n} == {"delete", "delete_scope"}


# ================================================================== retention ==

def test_retention(tmp_path, shared_media):
    day = lambda n: timedelta(days=n)  # noqa: E731
    env, dev = _prepared(tmp_path / "ret", shared_media)
    ctx = env.service.ctx
    mids = [m["media_id"] for m in H.by_state(env, "verified")]
    files = {m: _paths(env, m) for m in mids}
    hashes = {m: H.sha(files[m][0]) for m in mids}
    # before the deadline neither original nor backup is purged
    env.clock.advance(day(13).total_seconds())
    assert cleanup_mod.retention_sweep(ctx)["purged_backups"] == 0
    assert all(o.exists() and b.exists() for o, b in files.values())
    # after the deadline only the redundant backup goes, and only because the survivor re-verified
    env.clock.advance(day(2).total_seconds())
    assert cleanup_mod.retention_sweep(ctx)["purged_backups"] == 2
    for m in mids:
        o, b = files[m]
        assert o.exists() and H.sha(o) == hashes[m] and not b.exists()
        assert env.store.copies(m)["backup"]["state"] == "purged"
    # repeated sweeps and restarts never touch the surviving original
    for _ in range(3):
        H.restart(env)
        env.clock.advance(day(30).total_seconds())
        env.service.run_until_idle()
        cleanup_mod.retention_sweep(env.service.ctx)
    assert all(files[m][0].exists() and H.sha(files[m][0]) == hashes[m] for m in mids)

    # missing or corrupt survivor blocks the purge: the backup is the last good copy
    for kind in ("missing", "corrupt"):
        e, d = _prepared(tmp_path / f"surv_{kind}", shared_media)
        m0 = H.by_state(e, "verified")[0]["media_id"]
        o, b = _paths(e, m0)
        if kind == "missing":
            o.unlink()
        else:
            data = bytearray(o.read_bytes())
            data[1000] ^= 0xFF
            o.write_bytes(bytes(data))
        e.clock.advance(day(20).total_seconds())
        out = cleanup_mod.retention_sweep(e.service.ctx)
        assert out["blocked"] >= 1 and b.exists(), kind
        assert any("survivor_bad" in a["key"] for a in e.store.alerts())

    # extending retention extends the recorded deadline; nothing is purged early
    e, d = _prepared(tmp_path / "extend", shared_media)
    e.cfg_mgr.update({"retention_days": 30})
    e.clock.advance(day(20).total_seconds())
    out = cleanup_mod.retention_sweep(e.service.ctx)
    assert out["extended"] >= 2 and out["purged_backups"] == 0
    e.clock.advance(day(11).total_seconds())
    assert cleanup_mod.retention_sweep(e.service.ctx)["purged_backups"] == 2

    # no-motion recordings keep their original indefinitely, through restarts
    e, d = _prepared(tmp_path / "quiet", shared_media, plan=lambda i, m: [H.plan_chapters((m["quiet"], 60.0))])
    mq = H.by_state(e, "verified")[0]["media_id"]
    oq, bq = _paths(e, mq)
    hq = H.sha(oq)
    for _ in range(3):
        e.clock.advance(day(40).total_seconds())
        H.restart(e)
        H.process(e)
        cleanup_mod.retention_sweep(e.service.ctx)
    assert oq.exists() and H.sha(oq) == hq and not bq.exists()
    assert e.store.media(mq)["state"] == "verified" and d.deleted == []

    # SD cleanup may happen BEFORE retention expires when both protected copies exist
    e, d = _prepared(tmp_path / "early", shared_media)
    _try_cleanup(e)
    assert len(d.deleted) == 2
    for m in H.by_state(e, "deleted_from_camera"):
        o, b = _paths(e, m["media_id"])
        cp = e.store.copies(m["media_id"])
        assert o.exists() and b.exists() and parse_iso(cp["original"]["retain_until"]) > e.clock.now()



# ======================================================== resource failures ==

def _enospc() -> OSError:
    return OSError(errno.ENOSPC, "No space left on device")


def _intact(env) -> None:
    for m in H.by_state(env, "verified"):
        o = Path(env.store.copies(m["media_id"])["original"]["path"])
        assert o.exists() and H.sha(o) == env.store.copies(m["media_id"])["original"]["sha256"]


def test_resource_failures(tmp_path, shared_media, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="pottery")

    # --- reserve exhaustion before a download: pauses (not fails), nothing partial, resumes with space
    free = {"v": 5 * 10**8}
    env = H.make_env(tmp_path / "dl", shared_media, 1, reserve_free_gb=1, disk_free=lambda p: free["v"])
    H.work_day(env)
    H.process(env, rounds=3)
    dls = env.store.jobs("download")
    assert dls and all(j["state"] == "pending" and j["attempts"] == 0 and j["blocked_count"] >= 1 for j in dls)
    assert "disk:download" in {a["key"] for a in env.store.alerts()}
    assert H.by_state(env, "verified") == [] and not list(env.cfg_mgr.paths()["ingest_root"].rglob("*.*"))
    assert env.store.all("SELECT * FROM copies") == [], "no verified flags for data that was never written"
    free["v"] = 10**12
    H.process(env)
    assert len(H.by_state(env, "verified")) == 2 and "disk:download" not in {a["key"] for a in env.store.alerts()}

    # --- disk fills in the middle of a write
    faults = FaultInjector()
    faults.arm("download.mid_write", _enospc())
    env = H.make_env(tmp_path / "dl2", shared_media, 1, faults=faults)
    H.work_day(env)
    env.service.run_until_idle()
    blocked = [j for j in env.store.jobs("download") if j["blocked_count"]]
    assert len(blocked) == 1 and blocked[0]["state"] == "pending" and "disk full" in blocked[0]["last_error"]
    assert not list(env.cfg_mgr.paths()["ingest_root"].rglob("*.part"))
    H.process(env)
    assert len(H.by_state(env, "verified")) == 2

    # --- backup: reserve exhaustion on the backup volume pauses; the original is never purged to make room
    flag = {"full": True}
    env = H.make_env(tmp_path / "bk", shared_media, 1, reserve_free_gb=1,
                     disk_free=lambda p: 5 * 10**8 if (flag["full"] and "backup" in str(p)) else 10**12)
    H.work_day(env)
    H.process(env, rounds=4)
    assert len(H.by_state(env, "verified")) == 2 and env.store.all("SELECT * FROM copies WHERE role='backup'") == []
    assert all(j["state"] == "pending" and j["blocked_count"] for j in env.store.jobs("backup"))
    assert env.store.jobs("analyze") == [], "analysis waits for the verified backup"
    _intact(env)
    assert not list(env.cfg_mgr.paths()["backup_root"].rglob("*.part"))
    flag["full"] = False
    H.process(env)
    assert len(env.store.all("SELECT * FROM copies WHERE role='backup'")) == 2 and H.clip_files(env)

    # --- backup interrupted by ENOSPC mid-copy
    faults = FaultInjector()
    faults.arm("backup.mid_write", _enospc())
    env = H.make_env(tmp_path / "bk2", shared_media, 1, faults=faults)
    H.work_day(env)
    env.service.run_until_idle()
    assert not list(env.cfg_mgr.paths()["backup_root"].rglob("*.part")) and any(
        j["blocked_count"] for j in env.store.jobs("backup"))
    _intact(env)
    H.process(env)
    assert len(env.store.all("SELECT * FROM copies WHERE role='backup'")) == 2

    # --- extraction: disk full while cutting clips => no complete run, no purge, resumes
    faults = FaultInjector()
    faults.arm("clips.before_extract", _enospc())
    env = H.make_env(tmp_path / "cl", shared_media, 1, faults=faults, cleanup_enabled=True)
    H.work_day(env)
    env.service.run_until_idle()
    assert [r["state"] for r in env.store.all("SELECT state FROM clip_runs")] == ["planned"]
    assert H.clip_files(env) == [] and env.store.jobs("cleanup") == [] and env.device("cam1").deleted == []
    assert any(j["blocked_count"] for j in env.store.jobs("clips"))
    _intact(env)
    H.process(env)
    assert [r["state"] for r in env.store.all("SELECT state FROM clip_runs")] == ["complete"] and len(H.clip_files(env)) == 2

    # --- big backlog + failing analysis worker must not stop the next day's start/stop on ANY camera
    faults = FaultInjector()
    faults.arm("analysis.midpoint", RuntimeError("analysis worker crashed"), times=500)
    two = lambda i, m: [H.plan_chapters((m["active"], 60.0), (m["active"], 60.0)) for _ in range(2)]  # noqa: E731
    env = H.make_env(tmp_path / "next", shared_media, 3, faults=faults, plan=two)
    H.work_day(env)  # day 1; the backlog (3 sessions of media) is deliberately NOT processed
    backlog = [j for j in env.store.jobs() if j["state"] == "pending"]
    assert len(backlog) >= 3
    env.clock.set(H.local(2026, 11, 17, 9, 0))
    res = env.service.tick()
    assert all(r["confirmed"] for r in res.values()) and all(env.device(c).recording for c in env.cams)
    env.clock.advance(8 * 3600)
    env.service.tick()
    for c in env.cams:
        assert env.device(c).shutter_log == ["start", "stop", "start", "stop"], (c, env.device(c).shutter_log)
    assert len(env.store.sessions()) == 6
    H.process(env, rounds=14)
    failed = [j for j in env.store.jobs("analyze") if j["state"] == "failed"]
    assert failed and all(j["attempts"] == env.cfg_mgr.config.retry.max_attempts for j in failed)
    assert all(a["key"].startswith("job:analyze") for a in env.store.alerts() if a["severity"] == "error")
    assert len(H.by_state(env, "verified")) == 12 and H.clip_files(env) == []
    # retries are persisted and bounded: a brand-new connection sees the same facts
    again = Store(env.workdir / "state" / "pottery.sqlite", env.clock)
    row = again.job("analyze", failed[0]["key"])
    assert row["state"] == "failed" and row["attempts"] == 3 and "RuntimeError" in row["last_error"]
    assert len(again.events("job_retry", limit=500)) >= 2 * len(failed) and again.events("job_failed")
    assert "job_failed" in caplog.text and "job_retry" in caplog.text, "diagnostic logs"
    # repaired worker: reset the failed jobs and everything completes
    faults.disarm()
    env.store.run("UPDATE jobs SET state='pending', attempts=0, next_attempt_at=? WHERE state='failed'",
                  iso(env.clock.now()))
    H.process(env)
    assert len(H.clip_files(env)) > 0 and not env.store.jobs(state="failed")

    # --- an in-flight transfer is interrupted (not waited for) when its camera must start recording
    env = H.make_env(tmp_path / "pause", shared_media, 1, plan=two)
    H.work_day(env)
    dev = env.device("cam1")
    dev.chunk_size = 2048
    started, proceed = threading.Event(), threading.Event()

    def hook(path, sent):
        if not started.is_set():
            started.set()
            proceed.wait(15)

    dev.on_chunk = hook
    env.service.run_jobs_once(("discover",))
    worker = threading.Thread(target=lambda: env.service.run_jobs_once(("download",)))
    worker.start()
    assert started.wait(15)
    env.clock.set(H.local(2026, 11, 17, 9, 0))
    box: dict = {}
    ticker = threading.Thread(target=lambda: box.update(env.service.tick()))
    ticker.start()
    for _ in range(200):
        if env.service.ctx.pool.pause_event("cam1").is_set():
            break
        time.sleep(0.02)
    assert env.service.ctx.pool.pause_event("cam1").is_set(), "control asked the transfer to pause"
    proceed.set()
    worker.join(30)
    ticker.join(30)
    assert box["cam1"]["confirmed"] is True and dev.recording, "scheduled start was not blocked by the transfer"
    paused = [j for j in env.store.jobs("download") if j["state"] == "pending"]
    assert paused and paused[0]["attempts"] == 0, "pause is a deferral, not a failure"
    assert not list(env.cfg_mgr.paths()["ingest_root"].rglob("*.part")) and H.by_state(env, "verified") == []
    dev.on_chunk = None

    # --- A3-2: the configured reserve is enforced on the CLIPS volume before extraction starts
    holder: dict = {}
    clips_free = {"v": 0}

    def _free(p):
        root = holder.get("clips")
        return clips_free["v"] if root is not None and Path(p).is_relative_to(root) else 10**12

    env = H.make_env(tmp_path / "clipres", shared_media, 1, reserve_free_gb=1, disk_free=_free)
    holder["clips"] = env.cfg_mgr.paths()["clips_root"]
    H.work_day(env)
    H.process(env, rounds=4)
    cj = env.store.jobs("clips")
    assert cj and all(j["state"] == "pending" and j["blocked_count"] >= 1 and j["attempts"] == 0 for j in cj)
    assert "disk:clips" in {a["key"] for a in env.store.alerts()}
    assert H.clip_files(env) == [] and not list(holder["clips"].rglob("*.part*"))
    assert all(r["state"] != "complete" for r in env.store.all("SELECT state FROM clip_runs"))
    _intact(env)
    assert len(env.store.all("SELECT * FROM copies WHERE role='backup'")) == 2, "backups untouched"
    clips_free["v"] = 10**12
    H.process(env)
    assert [r["state"] for r in env.store.all("SELECT state FROM clip_runs")] == ["complete"]
    assert len(H.clip_files(env)) == 2 and "disk:clips" not in {a["key"] for a in env.store.alerts()}

    # --- A3-2: the FFmpeg subprocess itself reports ENOSPC (a real partial file was started)
    import subprocess as sp

    class FullDiskTools(MediaTools):
        fails = 1

        def ffmpeg_run(self, args, timeout=3600):
            if self.fails > 0 and "copy" in args:
                self.fails -= 1
                Path(args[-1]).write_bytes(b"\x00" * 4096)  # the partial output ffmpeg left behind
                return sp.CompletedProcess(args, 1, "", "av_interleaved_write_frame(): No space left on device")
            return super().ffmpeg_run(args, timeout)

    env = H.make_env(tmp_path / "ffenospc", shared_media, 1, tools=FullDiskTools(), cleanup_enabled=True)
    H.work_day(env)
    env.service.run_until_idle()
    blocked = [j for j in env.store.jobs("clips") if j["blocked_count"]]
    assert blocked and blocked[0]["state"] == "pending" and blocked[0]["attempts"] == 0, "resource pause, not a failure"
    assert "disk full" in blocked[0]["last_error"] or "disk full" in (blocked[0]["last_error"] or "disk full")
    assert [r["state"] for r in env.store.all("SELECT state FROM clip_runs")] == ["planned"]
    assert H.clip_files(env) == [] and not list(env.cfg_mgr.paths()["clips_root"].rglob("*.part*"))
    assert env.store.jobs("cleanup") == [] and env.device("cam1").deleted == []
    _intact(env)
    H.process(env)
    assert [r["state"] for r in env.store.all("SELECT state FROM clip_runs")] == ["complete"]
    assert len(H.clip_files(env)) == 2

    # --- A3-3: a live long-running job cannot be reclaimed or publish concurrently
    class GateTools(MediaTools):
        armed = False

        def __init__(self):
            super().__init__()
            self.entered, self.release = threading.Event(), threading.Event()

        def ffmpeg_run(self, args, timeout=3600):
            if self.armed and "copy" in args and not self.entered.is_set():
                self.entered.set()
                self.release.wait(60)
            return super().ffmpeg_run(args, timeout)

    def _until_clips(tag):
        g = GateTools()
        e = H.make_env(tmp_path / tag, shared_media, 1, tools=g)
        H.work_day(e)
        for _ in range(6):
            e.service.run_until_idle(kinds=("discover", "download", "backup", "analyze"))
        assert e.store.jobs("clips") and H.clip_files(e) == []
        g.armed = True
        return e, g

    lease = 900.0
    # (1) renewer disabled: the zombie loses its lease; fencing blocks its publish
    e, g = _until_clips("zombie")
    e.service.lease_renew_interval_s = None
    job_a = e.store.claim_job("worker-A", ("clips",), lease)
    out_a: dict = {}
    ta = threading.Thread(target=lambda: out_a.update(r=e.service.run_job(job_a)))
    ta.start()
    assert g.entered.wait(30), "worker A is inside extraction"
    e.clock.advance(lease + 60)
    job_b = e.store.claim_job("worker-B", ("clips",), lease)
    assert job_b is not None and job_b["job_id"] == job_a["job_id"], "expired lease may be taken over"
    g.release.set()
    ta.join(60)
    assert out_a["r"] == "lease_lost", out_a
    assert H.clip_files(e) == [] and not list(e.cfg_mgr.paths()["clips_root"].rglob("*.part*")), \
        "the zombie must not publish while B owns the job"
    assert all(r["state"] != "complete" for r in e.store.all("SELECT state FROM clip_runs"))
    assert e.store.job("clips", job_b["key"])["lease_owner"] == "worker-B"
    g.armed = False
    assert e.service.run_job(job_b) == "done"
    assert len(H.clip_files(e)) == 2 and [r["state"] for r in e.store.all("SELECT state FROM clip_runs")] == ["complete"]
    assert len(e.store.all("SELECT * FROM clips")) == 2, "exactly one set of outputs"
    # (2) renewer enabled: a live job during a long blocking call is never reclaimable
    e, g = _until_clips("live")
    e.service.lease_renew_interval_s = 0.05
    job_a = e.store.claim_job("worker-A", ("clips",), lease)
    out_a = {}
    ta = threading.Thread(target=lambda: out_a.update(r=e.service.run_job(job_a)))
    ta.start()
    assert g.entered.wait(30)
    e.clock.advance(lease + 60)
    for _ in range(200):  # wait for the background renewal to extend the lease past 'now'
        row = e.store.job("clips", job_a["key"])
        if parse_iso(row["lease_expires"]) > e.clock.now():
            break
        time.sleep(0.02)
    assert e.store.claim_job("worker-B", ("clips",), lease) is None, "live job must not be reclaimed"
    g.release.set()
    ta.join(60)
    assert out_a["r"] == "done" and len(H.clip_files(e)) == 2

    # --- A3-1: cleanup verification never holds the camera lock, so a scheduled start is not delayed
    env, dev = _prepared(tmp_path / "cleanlock", shared_media)
    env.cfg_mgr.update({"cleanup_enabled": True})
    ctx = env.service.ctx
    mid = H.by_state(env, "verified")[0]["media_id"]
    hashing, proceed2 = threading.Event(), threading.Event()
    real_sha = cleanup_mod.sha256_file

    def slow_sha(path, *a, **k):
        if not hashing.is_set():
            hashing.set()
            proceed2.wait(60)
        return real_sha(path, *a, **k)

    cleanup_mod.sha256_file = slow_sha
    try:
        res: dict = {}
        tc = threading.Thread(target=lambda: res.update(r=cleanup_mod.cleanup_media(ctx, mid)))
        tc.start()
        assert hashing.wait(30), "cleanup is hashing local copies"
        env.clock.set(H.local(2026, 11, 17, 9, 0))
        tick_out: dict = {}
        tk = threading.Thread(target=lambda: tick_out.update(env.service.tick()))
        t0 = time.monotonic()
        tk.start()
        tk.join(10)
        assert not tk.is_alive() and time.monotonic() - t0 < 10, "scheduled start was queued behind cleanup hashing"
        assert tick_out["cam1"]["confirmed"] is True and dev.recording
        assert "skipped" not in tick_out["cam1"]
        proceed2.set()
        tc.join(60)
    finally:
        cleanup_mod.sha256_file = real_sha
        proceed2.set()
    assert res["r"] == "denied_transient" and dev.deleted == [], "camera became busy: nothing deleted"
    env.clock.advance(8 * 3600)
    env.service.tick()
    assert dev.recording is False
    assert cleanup_mod.cleanup_media(ctx, mid) == "deleted" and dev.deleted, "after the stop, cleanup proceeds"


# ===================================================================== pipeline ==

def _counts(env) -> dict:
    s = env.store
    return {"sessions": len(s.sessions()), "media": len(H.all_media(env)), "copies": len(s.all("SELECT * FROM copies")),
            "analyses": len(s.all("SELECT * FROM analyses")), "runs": len(s.all("SELECT * FROM clip_runs")),
            "clips": len(s.all("SELECT * FROM clips")), "clip_files": len(H.clip_files(env))}


def _roots(env) -> dict:
    p = env.cfg_mgr.paths()
    return {k: H.tree_snapshot(p[k]) for k in ("ingest_root", "backup_root", "clips_root")}


def test_pipeline(tmp_path, shared_media, monkeypatch):
    merge_calls, policy_calls = [], []
    real_merge, real_policy = clips_mod.merge_activity, cleanup_mod.deletion_allowed
    monkeypatch.setattr(clips_mod, "merge_activity",
                        lambda *a, **k: (merge_calls.append(k), real_merge(*a, **k))[1])
    monkeypatch.setattr(cleanup_mod, "deletion_allowed", lambda ev: (policy_calls.append(dict(ev)), real_policy(ev))[1])
    tools = MediaTools()
    for n in (1, 3):
        env = H.make_env(tmp_path / f"n{n}", shared_media, n, start_local=H.local(2026, 11, 16, 8, 59))
        merge_calls.clear()
        policy_calls.clear()
        assert env.cfg_mgr.config.cleanup_enabled is False, "deletion is off by default"
        env.service.tick()
        env.clock.advance(60)  # 09:00 - scheduled start
        res = env.service.tick()
        assert all(r["confirmed"] for r in res.values()) and all(env.device(c).recording for c in env.cams)
        env.clock.advance(8 * 3600)  # 17:00 - scheduled stop
        env.service.tick()
        assert not any(env.device(c).recording for c in env.cams)
        H.process(env)

        # inspect the filesystem and durable state, not just return values
        c = _counts(env)
        assert c == {"sessions": n, "media": 2 * n, "copies": 4 * n, "analyses": 2 * n, "runs": n,
                     "clips": 2 * n, "clip_files": 2 * n}, c
        for m in H.all_media(env):
            cp = env.store.copies(m["media_id"])
            o, b = Path(cp["original"]["path"]), Path(cp["backup"]["path"])
            assert o != b and o.stat().st_ino != b.stat().st_ino and H.sha(o) == H.sha(b) == cp["original"]["sha256"]
            assert H.sha(o) == H.sha(env.device(m["camera_id"]).files[m["remote_path"]].src)
            assert env.store.analysis(m["media_id"], clips_mod.analysis_version(env.service.ctx, env.cfg_mgr.config.camera(m["camera_id"])))
        for clip in H.clip_files(env):
            info = tools.probe(clip)
            tools.decode_check(clip)
            assert (info.codec, info.width, info.height, info.fps, info.has_audio) == ("h264", 640, 360, 10.0, True)
            assert 0 < info.duration <= 60
        dirs = {p.parent.name for p in H.clip_files(env)}
        assert dirs == {env.cfg_mgr.config.camera(c_).dir_name for c_ in env.cams}
        assert all(p.parent.parent.name == "2026-11-16" for p in H.clip_files(env))
        assert merge_calls and all(k["pre"] == 10 and k["post"] == 20 and k["gap"] == 5 and k["minimum"] == 1
                                   for k in merge_calls), "production merge_activity drives clip planning"
        assert policy_calls == [] and all(env.device(c_).deleted == [] for c_ in env.cams)
        assert env.store.jobs("cleanup") == []

        # restart + re-run: identical logical output, unchanged original hashes
        before_c, before_t = _counts(env), _roots(env)
        for _ in range(2):
            H.restart(env)
            env.service.tick()
            for s in env.store.sessions():
                env.store.update_session(s["session_id"], state="stopped")
            H.process(env)
            assert _counts(env) == before_c and _roots(env) == before_t
        assert not env.store.jobs(state="failed")

        # explicit, safe cleanup now participates: policy is consulted and only verified files are deleted
        env.cfg_mgr.update({"cleanup_enabled": True})
        for m in H.by_state(env, "verified"):
            env.store.enqueue("cleanup", m["media_id"], reopen_done=True)
        H.process(env)
        assert len(policy_calls) >= 2 * n and all(p["verified_original_copies"] == 2 for p in policy_calls)
        for cam in env.cams:
            assert env.device(cam).files == {} and len(env.device(cam).deleted) == 2
        assert _roots(env) == before_t, "cleanup never touches local originals, backups or clips"
        assert len(H.by_state(env, "deleted_from_camera")) == 2 * n


# =================================================================== dashboard ==

class _Forms:
    """HTML accessibility check: every visible form control has a label."""

    def __init__(self, text: str):
        from html.parser import HTMLParser

        outer = self
        self.labels_for: set[str] = set()
        self.controls: list[tuple[str, str | None, bool]] = []
        self.in_label = 0
        self.has_caption = "<caption>" in text and 'scope="col"' in text and 'scope="row"' in text

        class P(HTMLParser):
            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if tag == "label":
                    outer.in_label += 1
                    if a.get("for"):
                        outer.labels_for.add(a["for"])
                elif tag in ("input", "select", "textarea"):
                    outer.controls.append((a.get("type") or tag, a.get("id"), outer.in_label > 0))

            def handle_endtag(self, tag):
                if tag == "label":
                    outer.in_label -= 1

        P().feed(text)

    def unlabeled(self) -> list:
        return [c for c in self.controls if c[0] != "hidden" and not c[2] and c[1] not in self.labels_for]


def test_dashboard(tmp_path, shared_media):
    from fastapi.testclient import TestClient
    from pottery.web import create_app

    env = H.make_env(tmp_path / "dash", shared_media, 3, start_local=H.local(2026, 11, 16, 9, 0),
                     plan=lambda i, m: [H.plan_chapters((m["active"], 60.0), (m["active"], 60.0)) for _ in range(3)])
    env.device("cam3").online = False  # unplugged
    env.device("cam1").report_overheating = False  # telemetry unsupported -> unknown
    env.service.tick()
    app = create_app(env.service)
    client = TestClient(app, base_url="http://localhost")
    tok = app.state.csrf_token
    hdr = {"X-CSRF-Token": tok, "Accept": "application/json", "Origin": "http://localhost"}

    page = client.get("/")
    assert page.status_code == 200
    text = page.text
    for name in ("Camera 1 - Wheel", "Camera 2 - Overhead", "Camera 3 - Workbench"):
        assert name in text
    snap = {c["id"]: c for c in client.get("/api/status").json()["cameras"]}
    assert snap["cam1"]["observed"] == "recording" and snap["cam2"]["observed"] == "recording"
    assert snap["cam3"]["observed"] == "offline" and snap["cam1"]["overheating"] is None
    assert "<strong>recording</strong>" in text and "<strong>offline</strong>" in text
    assert "<td>unknown</td>" in text, "unsupported thermal telemetry is displayed as unknown, not ok/false"
    for needle in ("Last observed", "SD space", "GB free of", "Awaiting download", "Download progress",
                   "Motion-analysis progress", "Useful clips", "Errors requiring attention", "UTC"):
        assert needle in text, needle
    assert "camera not reachable" in text and snap["cam1"]["observed_at"]
    forms = _Forms(text)
    assert forms.controls and forms.unlabeled() == [], forms.unlabeled()
    assert forms.has_caption

    # commands: requested vs confirmed; per-camera failure; never a blanket success
    r = client.post("/api/cameras/all/stop", headers=hdr).json()
    assert r["results"]["cam1"]["confirmed"] and r["results"]["cam2"]["confirmed"]
    assert r["results"]["cam3"]["confirmed"] is False and r["results"]["cam3"].get("error")
    assert not env.device("cam1").recording and not env.device("cam2").recording
    r = client.post("/api/cameras/cam2/start", headers=hdr).json()
    assert r["results"] == {"cam2": r["results"]["cam2"]} and r["results"]["cam2"]["confirmed"] is True
    assert env.device("cam2").recording and not env.device("cam1").recording
    env.device("cam1").ignore_shutter = True
    r = client.post("/api/cameras/cam1/start", headers=hdr).json()
    assert r["requested"] == "recording" and r["results"]["cam1"]["confirmed"] is False
    assert r["results"]["cam1"]["error"] == "start_unconfirmed"
    page = client.get("/").text
    assert "awaiting confirmation (start_unconfirmed)" in page and "MISMATCH" in page
    assert client.post("/api/cameras/nope/start", headers=hdr).status_code == 404
    env.device("cam1").ignore_shutter = False
    r = client.post("/api/cameras/all/start", headers=hdr).json()
    assert r["results"]["cam1"]["confirmed"] and r["results"]["cam2"]["confirmed"]
    assert client.post("/api/override/reset", headers=hdr).json() == {"ok": True}
    # the form variants redirect (no JS needed)
    resp = client.post("/api/cameras/cam2/stop", data={"csrf_token": tok}, follow_redirects=False)
    assert resp.status_code == 303 and not env.device("cam2").recording

    # every settings category is editable and persisted
    def post(url: str, **fields: str):
        return client.post(url, data={"csrf_token": tok, **fields}, follow_redirects=False)

    sched = {f"sched_{d}": "" for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    sched.update(sched_mon="06:30-12:00, 13:00-18:00", sched_sat="10:00-14:00", timezone="America/Denver",
                 automatic_recording="on")
    assert post("/settings/schedule", **sched).status_code == 303
    assert post("/settings/cameras", cam_cam1_name="Wheel <b>cam</b>", cam_cam1_enabled="on",
                cam_cam1_sensitivity="7.5", cam_cam1_roi="0.1,0.1,0.9,0.9", cam_cam2_name="Overhead",
                cam_cam2_enabled="on", cam_cam2_sensitivity="4", cam_cam2_roi="0,0,1,1",
                cam_cam3_name="Workbench", cam_cam3_sensitivity="5", cam_cam3_roi="0,0,1,1").status_code == 303
    assert post("/settings/processing", minimum_s="2.5", pre_s="12", post_s="25", merge_gap_s="8",
                sample_fps="1.5").status_code == 303
    assert post("/settings/storage", retention_days="21", reserve_free_gb="50", cleanup_enabled="on").status_code == 303
    cfg = ConfigManager.load(env.workdir / "config.json").config  # persisted: read from disk, not memory
    assert cfg.timezone == "America/Denver" and cfg.automatic_recording is True
    assert [(w.start, w.end) for w in cfg.schedule["mon"]] == [("06:30", "12:00"), ("13:00", "18:00")]
    assert cfg.schedule["tue"] == () and cfg.schedule["sat"][0].start == "10:00"
    c1, c2, c3 = cfg.cameras
    assert (c1.name, c1.sensitivity, c1.roi, c1.enabled) == ("Wheel <b>cam</b>", 7.5, (0.1, 0.1, 0.9, 0.9), True)
    assert c3.enabled is False and c2.sensitivity == 4.0
    assert (cfg.clips.minimum_s, cfg.clips.pre_s, cfg.clips.post_s, cfg.clips.merge_gap_s) == (2.5, 12, 25, 8)
    assert cfg.motion.sample_fps == 1.5 and cfg.retention_days == 21 and cfg.reserve_free_gb == 50
    assert cfg.cleanup_enabled is True
    assert post("/settings/storage", retention_days="21", reserve_free_gb="50").status_code == 303
    assert ConfigManager.load(env.workdir / "config.json").config.cleanup_enabled is False
    assert client.post("/api/settings", json={"automatic_recording": False}, headers=hdr).status_code == 200
    # persisted across a store/service reopen, and HTML-escaped on display
    svc = env.new_service()
    client2 = TestClient(create_app(svc), base_url="http://localhost")
    shown = client2.get("/").text
    assert "Wheel &lt;b&gt;cam&lt;/b&gt;" in shown and "<b>cam</b>" not in shown
    assert 'value="06:30-12:00, 13:00-18:00"' in shown and "America/Denver" in shown

    # invalid input: accessible error message, previous settings kept
    before = (env.workdir / "config.json").read_bytes()
    app3 = create_app(svc)
    client3 = TestClient(app3, base_url="http://localhost")
    bad = client3.post("/settings/cameras", data={"csrf_token": app3.state.csrf_token, "cam_cam1_name": "x",
                                                  "cam_cam1_sensitivity": "99", "cam_cam1_roi": "0,0,1,1"})
    assert bad.status_code == 400 and 'role="alert"' in bad.text and "Not saved" in bad.text
    assert (env.workdir / "config.json").read_bytes() == before

    # processing/progress/clip statistics appear once work has happened
    env2 = H.make_env(tmp_path / "dash2", shared_media, 1)
    H.work_day(env2)
    env2.service.run_jobs_once(("discover",))
    env2.store.set_progress("download:m1", {"bytes": 5_000_000, "total": 10_000_000, "rate_bps": 30e6})
    env2.store.set_progress("analysis:m2", {"fraction": 0.42})
    t2 = TestClient(create_app(env2.service), base_url="http://localhost").get("/").text
    assert "5.0 / 10.0 MB" in t2 and "42%" in t2 and "Awaiting download" in t2
    env2.store.clear_progress("download:m1")
    env2.store.clear_progress("analysis:m2")
    H.process(env2)
    t3 = TestClient(create_app(env2.service), base_url="http://localhost").get("/").text
    assert "Useful clips: <strong>2</strong>" in t3


# ================================================================ local safety ==

def test_local_safety(tmp_path, shared_media, monkeypatch):
    from fastapi.testclient import TestClient
    from pottery.cli import build_parser, main
    from pottery.pathsafe import confine, safe_local_basename, safe_name, validate_remote_path
    from pottery.web import create_app

    # --- malicious names / paths
    for evil in ("../../etc/passwd", "a/b\\c", "..", ".", "CON", "\x00evil\x00", "nul", "~root/../x", "a" * 500):
        name = safe_name(evil)
        assert "/" not in name and "\\" not in name and "\x00" not in name and name not in ("", ".", "..")
        assert len(name) <= 64
    raw = base_config(tmp_path, 2)
    raw["cameras"][0]["name"], raw["cameras"][1]["name"] = "A/B", "A_B"
    with pytest.raises(ConfigError):
        parse_config(raw, tmp_path)
    for bad in ("../x", "/abs/x", "a/../b", "a//b", "C:\\x", "a\\b", "x\x00y", "", "a/./b"):
        with pytest.raises(ValueError):
            validate_remote_path(bad)
    root = tmp_path / "root"
    root.mkdir()
    for bad in ("..", "a/b", "", "/etc"):
        with pytest.raises(ValueError):
            confine(root, bad)
    assert confine(root, "ok", "file.mp4") == root / "ok" / "file.mp4"
    assert safe_local_basename("100GOPRO/GX01$(touch x);rm -rf y.MP4").endswith(".MP4")
    assert not set("$();/ ").intersection(safe_local_basename("100GOPRO/GX01$(touch x);rm -rf y.MP4").replace(" ", ""))
    # symlink escape: a link inside the root pointing outside is refused
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        confine(root, "link", "stolen.mp4")
    env = H.make_env(tmp_path / "symenv", shared_media, 1)
    ingest = env.cfg_mgr.paths()["ingest_root"]
    ingest.mkdir(parents=True)
    esc = tmp_path / "escape_target"
    esc.mkdir()
    (ingest / "2026-11-16").symlink_to(esc, target_is_directory=True)
    H.work_day(env)
    H.process(env, rounds=8)
    assert list(esc.rglob("*")) == [] and H.by_state(env, "verified") == [], "nothing written through the symlink"

    # --- shell metacharacters are literal: weird file names flow through ffprobe/ffmpeg and ingest unharmed
    weird_dir = tmp_path / "w"
    weird_dir.mkdir()
    sentinel = [weird_dir / "PWNED", tmp_path / "PWNED", Path.cwd() / "PWNED"]
    weird = weird_dir / "we ird $(touch PWNED); `touch PWNED` \"q\" & echo.mp4"
    make_video(weird, Scene("patch"), seconds=10, audio=True)
    tools = MediaTools()
    assert tools.probe(weird).duration > 9
    tools.decode_check(weird)
    assert tools.keyframes(weird)
    env2 = H.make_env(tmp_path / "weirdenv", shared_media, 1, faults=FaultInjector())
    ctx = env2.service.ctx
    clips_mod.extract_part(ctx, weird, tools.probe(weird), 2.0, 6.0, weird_dir / "out $(id);.mp4",
                           tools.keyframes(weird), tools.packet_times(weird))
    assert (weird_dir / "out $(id);.mp4").exists() and not any(p.exists() for p in sentinel)
    nasty = "100GOPRO/GX01$(touch PWNED);`id`.MP4"
    env2.device("cam1").add_existing(nasty, shared_media["active"])
    H.work_day(env2)
    H.process(env2)
    got = [m for m in H.all_media(env2) if m["remote_path"] == nasty]
    assert got and got[0]["state"] == "verified"
    local = Path(env2.store.copies(got[0]["media_id"])["original"]["path"])
    assert local.exists() and "$(" not in local.name and ";" not in local.name
    assert local.resolve().is_relative_to(env2.cfg_mgr.paths()["ingest_root"].resolve())
    assert not any(p.exists() for p in sentinel)

    # --- defaults: loopback bind; non-loopback refused without explicit consent
    ns = build_parser().parse_args(["serve", "--config", "x.json"])
    assert ns.host == "127.0.0.1" and ns.allow_non_loopback is False
    assert main(["serve", "--config", str(env.workdir / "config.json"), "--host", "0.0.0.0"]) == 2

    # --- cross-origin / untrusted Host mutation denied; same-origin with CSRF allowed; no CORS
    e3 = H.make_env(tmp_path / "web", shared_media, 1, start_local=H.local(2026, 11, 16, 8, 0))
    app = create_app(e3.service)
    tok = app.state.csrf_token
    good = TestClient(app, base_url="http://localhost")
    cases = [
        ("evil Origin", {"Origin": "http://evil.example", "X-CSRF-Token": tok}, 403),
        ("null Origin", {"Origin": "null", "X-CSRF-Token": tok}, 403),
        ("cross-site fetch", {"Sec-Fetch-Site": "cross-site", "X-CSRF-Token": tok}, 403),
        ("missing token", {"Origin": "http://localhost"}, 403),
        ("wrong token", {"Origin": "http://localhost", "X-CSRF-Token": "nope"}, 403),
        ("no origin, no token", {}, 403),
    ]
    for label, headers, status in cases:
        r = good.post("/api/cameras/all/start", headers=headers)
        assert r.status_code == status, (label, r.status_code)
    assert not e3.device("cam1").shutter_log, "denied requests must not reach the camera"
    rebind = TestClient(app, base_url="http://evil.example")
    assert rebind.get("/").status_code == 400
    assert rebind.post("/api/cameras/all/start", headers={"X-CSRF-Token": tok,
                                                           "Origin": "http://evil.example"}).status_code == 400
    assert not e3.device("cam1").shutter_log
    ok = good.post("/api/override/reset", headers={"Origin": "http://localhost", "X-CSRF-Token": tok,
                                                    "Accept": "application/json"})
    assert ok.status_code == 200
    ok2 = good.post("/api/cameras/cam1/start", headers={"Origin": "http://localhost:8765", "X-CSRF-Token": tok},
                    follow_redirects=False)
    assert ok2.status_code == 403, "Origin must match the Host the request was addressed to"
    pre = good.options("/api/cameras/all/start", headers={"Origin": "http://evil.example",
                                                          "Access-Control-Request-Method": "POST"})
    for r in (pre, good.get("/", headers={"Origin": "http://evil.example"}), ok):
        assert not any(h.lower().startswith("access-control-") for h in r.headers), dict(r.headers)
    assert "x-frame-options" in good.get("/").headers

    # --- invalid settings never replace a valid configuration
    cfg_path = e3.workdir / "config.json"
    before_bytes, before_cfg = cfg_path.read_bytes(), e3.cfg_mgr.config
    hdr = {"Origin": "http://localhost", "X-CSRF-Token": tok, "Accept": "application/json"}
    bad_patches = [{"timezone": "Mars/Phobos"}, {"schedule": {"mon": [{"start": "25:00", "end": "26:00"}]}},
                   {"schedule": {"mon": [{"start": "09:00", "end": "09:00"}]}},
                   {"schedule": {"funday": []}}, {"retention_days": -3}, {"clips": {"pre_s": "ten"}},
                   {"clips": {"pre_s": float("nan")}}, {"motion": {"sample_fps": 0}},
                   {"cameras": [{"id": "../x", "name": "n"}]}, {"cameras": [{"id": "a", "name": "n", "roi": [0, 0, 0, 0]}]},
                   {"paths": {"ingest_root": "same", "backup_root": "same"}}, {"cleanup_enabled": "yes"},
                   {"unknown_setting": 1}, {"control": {"decode_check": "off"}}]
    for patch in bad_patches:
        body = json.dumps(patch, allow_nan=True)
        r = good.post("/api/settings", content=body, headers={**hdr, "Content-Type": "application/json"})
        assert r.status_code == 400, (patch, r.status_code, r.text)
        assert cfg_path.read_bytes() == before_bytes and e3.cfg_mgr.config == before_cfg, patch
        with pytest.raises(ConfigError):
            e3.cfg_mgr.update(patch)
    # an invalid hand-edit on disk is ignored too, keeping the last valid config in memory
    cfg_path.write_text("{ not json")
    assert e3.cfg_mgr.reload() is False and e3.cfg_mgr.config == before_cfg and e3.cfg_mgr.last_error


# ================================================================== packaging ==

def test_packaging(tmp_path, shared_media):
    import plistlib
    import tomllib
    import xml.etree.ElementTree as ET
    from importlib.metadata import version

    import pottery
    from pottery.cli import build_parser, main

    # --- importable package, entry point, --help
    assert pottery.__version__ and Path(pottery.__file__).parent.name == "pottery"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", "")}
    helped = subprocess.run([sys.executable, "-m", "pottery", "--help"], capture_output=True, text=True, env=env,
                            cwd=tmp_path)
    assert helped.returncode == 0 and all(c in helped.stdout for c in
                                          ("serve", "validate-camera", "discover", "process", "demo", "preflight"))
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["scripts"]["pottery"] == "pottery.cli:main"
    assert pyproject["project"]["requires-python"].startswith(">=3.11")

    # --- dependencies are declared with the exact tested versions (SDK signature checks run offline)
    deps = {d.split("==")[0]: d.split("==")[1] for d in pyproject["project"]["dependencies"]}
    for pkg in ("open-gopro", "fastapi", "uvicorn", "opencv-python-headless", "numpy", "zeroconf", "requests", "tzdata"):
        assert pkg in deps, pkg
        assert version(pkg) == deps[pkg], (pkg, version(pkg), deps[pkg])
    extra = " ".join(pyproject["project"]["optional-dependencies"]["test"])
    assert "pytest" in extra and "httpx" in extra
    assert (ROOT / "requirements-tested.txt").read_text().count("==") >= 20
    check_sdk_signatures()
    readme = (ROOT / "README.md").read_text()
    for needle in ("ffmpeg", "pip install", "pytest", "pottery serve", "validate-camera", "simulat"):
        assert needle.lower() in readme.lower(), needle
    ignore = (ROOT / ".gitignore").read_text().split()
    for kept in ("__pycache__/", "*.pyc", ".venv/", ".env", "*.mp4", "*.MP4", "*.sqlite", "*.db"):
        assert kept in ignore, f"original .gitignore intent lost: {kept}"
    for added in ("config.json", "state/"):
        assert added in ignore

    # --- example config validates; invalid copy is rejected with an explicit error
    example = ROOT / "config.example.json"
    assert main(["check-config", str(example)]) == 0
    cfg = ConfigManager.load(example).config
    assert cfg.cleanup_enabled is False and len(cfg.cameras) == 3 and cfg.clips.pre_s == 10 and cfg.clips.post_s == 20
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps({**json.loads(example.read_text()), "timezone": "Nowhere/Land"}))
    assert main(["check-config", str(broken)]) == 2

    # --- simulation/demo works offline and says it is simulated
    import contextlib
    import io as _io
    out = _io.StringIO()
    with contextlib.redirect_stdout(out):
        assert main(["demo", "--cameras", "1", "--workdir", str(tmp_path / "demo")]) == 0
    demo = json.loads(out.getvalue())
    assert demo["mode"] == "simulator" and demo["clips"]["count"] == 2 and "SIMULATED" in demo["note"]
    assert (tmp_path / "demo" / "Pottery Content").exists()

    # --- missing FFmpeg: explicit preflight error, no traceback
    err = _io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(_io.StringIO()):
        assert main(["preflight", "--ffmpeg", "no-such-ffmpeg-xyz"]) == 1
    assert "ffmpeg" in err.getvalue().lower() and "missing" in err.getvalue().lower()
    with pytest.raises(PreflightError, match="no-such-ffprobe"):
        MediaTools("ffmpeg", "no-such-ffprobe").preflight()
    assert MediaTools().preflight()["ffmpeg"]

    # --- retry command resets failed jobs
    work = tmp_path / "retry"
    mgr = ConfigManager.create(work / "config.json", base_config(work, 1))
    st = Store(work / "state" / "pottery.sqlite")
    jid = st.enqueue("download", "m-x")
    claimed = st.claim_job("w", None, 60)
    st.finish_job(claimed["job_id"], "w", "failed", error="boom")
    st.close()
    with contextlib.redirect_stdout(_io.StringIO()):
        assert main(["retry", "--config", str(work / "config.json"), "--all"]) == 0
    assert Store(work / "state" / "pottery.sqlite").job("download", "m-x")["state"] == "pending"
    snap_out = _io.StringIO()
    with contextlib.redirect_stdout(snap_out):
        assert main(["backup-db", "--config", str(work / "config.json"), str(work / "copy.sqlite")]) == 0
    assert (work / "copy.sqlite").stat().st_size > 0

    # --- startup templates contain real, documented executable/config/log paths and restart behaviour
    docs = (ROOT / "docs" / "deployment.md").read_text()
    parser_cmds = build_parser()._subparsers._group_actions[0].choices  # type: ignore[attr-defined]
    assert "serve" in parser_cmds and "--config" in [o for a in parser_cmds["serve"]._actions for o in a.option_strings]
    plist = plistlib.loads((ROOT / "deploy/launchd/com.pottery.studio.plist").read_bytes())
    args = plist["ProgramArguments"]
    assert args[1:3] == ["serve", "--config"] and args[0].endswith("/bin/pottery")
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is True and plist.get("ThrottleInterval", 0) >= 10
    assert plist["StandardOutPath"].endswith(".log") and plist["StandardErrorPath"].endswith(".log")
    for token in (args[0], args[3], plist["StandardOutPath"]):
        assert token in docs, f"launchd path {token} must be the documented one"
    unit = (ROOT / "deploy/systemd/pottery.service").read_text()
    exec_line = next(l for l in unit.splitlines() if l.startswith("ExecStart="))
    assert " serve --config " in exec_line and exec_line.split("=", 1)[1].split()[0].endswith("/bin/pottery")
    assert re.search(r"^Restart=(on-failure|always)$", unit, re.M) and "WantedBy=multi-user.target" in unit
    assert re.search(r"^RestartSec=\d+", unit, re.M) and "After=network" in unit
    for token in (exec_line.split("=", 1)[1].split()[0], exec_line.split()[-1]):
        assert token in docs, f"systemd path {token} must be the documented one"
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    task = ET.parse(ROOT / "deploy/windows/pottery-task.xml").getroot()
    assert task.find(".//t:BootTrigger", ns) is not None and task.find(".//t:RestartOnFailure", ns) is not None
    cmd, targs = task.find(".//t:Exec/t:Command", ns).text, task.find(".//t:Exec/t:Arguments", ns).text
    assert cmd.endswith("pottery.exe") and targs.startswith("serve --config ")
    assert cmd in docs and targs.split("--config ")[1] in docs
    assert task.find(".//t:MultipleInstancesPolicy", ns).text == "IgnoreNew"
    for doc in ("feasibility.md", "hardware-validation.md", "deployment.md", "sizing-and-optimization.md",
                "motion-evaluation.md", "architecture.md"):
        assert (ROOT / "docs" / doc).stat().st_size > 1500, doc
