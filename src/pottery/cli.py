"""Command line: ``pottery <command>``.

``serve`` binds loopback by default and refuses other addresses unless
``--allow-non-loopback`` is given (the dashboard has no authentication).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import __version__
from .config import ConfigError, ConfigManager, default_schedule
from .errors import PotteryError

EXAMPLE_CONFIG = "config.example.json"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _out(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _load(path: str) -> ConfigManager:
    return ConfigManager.load(path)  # ConfigError is reported by main() with exit status 2


def _real_service(cfg_mgr: ConfigManager) -> Any:
    from .gopro_adapter import GoProWiredAdapter
    from .service import Service
    from .store import Store

    paths = cfg_mgr.paths()
    store = Store(paths["state_dir"] / "pottery.sqlite")
    return Service(cfg_mgr, store, lambda cam: GoProWiredAdapter(cam.id, cam.serial, cam.interface))


# ------------------------------------------------------------------ commands

def cmd_preflight(args: argparse.Namespace) -> int:
    from .media import MediaTools, PreflightError

    result: dict[str, Any] = {"python": sys.version.split()[0], "pottery": __version__}
    ok = True
    try:
        result["tools"] = MediaTools(args.ffmpeg, args.ffprobe).preflight()
    except PreflightError as exc:
        result["error"] = str(exc)
        ok = False
    try:
        import open_gopro
        from importlib.metadata import version
        result["open_gopro"] = version("open-gopro")
        assert open_gopro
    except Exception as exc:  # noqa: BLE001
        result["open_gopro_error"] = str(exc)
        ok = False
    _out(result)
    if not ok:
        print("preflight FAILED: " + result.get("error", "missing dependency"), file=sys.stderr)
    return 0 if ok else 1


def cmd_check_config(args: argparse.Namespace) -> int:
    mgr = _load(args.config)
    cfg = mgr.config
    _out({"valid": True, "cameras": [c.name for c in cfg.cameras], "timezone": cfg.timezone,
          "cleanup_enabled": cfg.cleanup_enabled, "paths": {k: str(v) for k, v in mgr.paths().items()}})
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    if args.simulate:
        from .demo import SERIALS
        _out({"mode": "simulator", "cameras": [{"serial": s, "source": "simulated"} for s in SERIALS[:1]]})
        return 0
    from .gopro_adapter import mdns_discover, usb_ip_for_serial

    found = mdns_discover(args.timeout)
    _out({"mode": "hardware", "cameras": [{"serial": d.serial, "interface": d.interface,
                                           "expected_usb_ip": usb_ip_for_serial(d.serial)} for d in found],
          "note": "an empty list means nothing answered mDNS - NOT proof of a fault or of a sleeping camera"})
    return 0 if found else 3


def cmd_validate_camera(args: argparse.Namespace) -> int:
    from .clock import ManualClock, SystemClock
    from .media import MediaTools
    from .validate import run_validation

    out_dir = Path(args.out_dir)
    report = Path(args.report) if args.report else out_dir / "validation-report.json"
    tools = MediaTools()
    if args.simulate:
        from datetime import datetime, timezone
        from .demo import SERIALS, make_media
        from .simulator import SimAdapter, SimBus, SimDevice, SimRecording

        work = Path(tempfile.mkdtemp(prefix="pottery-sim-"))
        clock = ManualClock(datetime.now(timezone.utc))
        media = make_media(work, ("active",), seconds=min(60, max(10, int(args.seconds))))
        bus = SimBus()
        bus.attach(SimDevice(SERIALS[0], clock, plan=[SimRecording([(media["active"], float(args.seconds))])]))
        dev = bus.devices[SERIALS[0]]
        dev.add_existing("100GOPRO/GX010999.MP4", media["active"])  # pre-existing footage must stay untouched
        adapter = SimAdapter("cam1", bus, args.serial or SERIALS[0])
        data = run_validation(adapter, mode="simulator", out_dir=out_dir, seconds=args.seconds, tools=tools,
                              clock=clock, report_path=report)
    else:
        from .gopro_adapter import GoProWiredAdapter

        adapter = GoProWiredAdapter("cam1", args.serial, args.interface)
        data = run_validation(adapter, mode="hardware", out_dir=out_dir, seconds=args.seconds, tools=tools,
                              clock=SystemClock(), report_path=report)
    _out({"result": data["result"], "report": str(report)})
    return 0 if data["result"].endswith("_pass") else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import signal
    import uvicorn

    from .logs import setup_logging
    from .web import create_app

    if args.host not in LOOPBACK and not args.allow_non_loopback:
        print(f"refusing to bind {args.host!r}: the dashboard has no authentication. "
              "Use 127.0.0.1, or pass --allow-non-loopback to accept the risk.", file=sys.stderr)
        return 2
    mgr = _load(args.config)
    from .media import MediaTools, PreflightError
    try:
        MediaTools(mgr.config.control.ffmpeg_bin, mgr.config.control.ffprobe_bin).preflight()
    except PreflightError as exc:
        print(f"preflight failed: {exc}", file=sys.stderr)
        return 1
    from .lock import instance_lock

    with instance_lock(mgr.paths()["state_dir"]):
        log_path = setup_logging(mgr.paths()["state_dir"] / "logs")
        service = _real_service(mgr)
        service.serve(io_workers=1, cpu_workers=args.cpu_workers)
        app = create_app(service)
        server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning"))

        def stop(*_: Any) -> None:
            server.should_exit = True

        signal.signal(signal.SIGTERM, stop)
        print(f"pottery dashboard on http://{args.host}:{args.port}/  (log: {log_path})", flush=True)
        try:
            server.run()
        finally:
            service.shutdown(stop_recording=False)
    return 0


def cmd_process(args: argparse.Namespace) -> int:
    from .lock import instance_lock

    mgr = _load(args.config)
    with instance_lock(mgr.paths()["state_dir"]):
        return _process_locked(mgr, args)


def _process_locked(mgr: ConfigManager, args: argparse.Namespace) -> int:
    from .logs import setup_logging
    setup_logging(mgr.paths()["state_dir"] / "logs", console=False)
    service = _real_service(mgr)
    service.start()
    done = 0
    deadline = time.monotonic() + args.wait
    while True:
        done += service.run_until_idle(max_jobs=args.max_jobs)
        pending = [j for j in service.store.jobs() if j["state"] == "pending"]
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(min(5.0, max(0.5, deadline - time.monotonic())))
    _out({"jobs_run": done, "pending": len(pending), "failed": len(service.store.jobs(state="failed")),
          "alerts": [a["message"] for a in service.store.alerts()]})
    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    mgr = _load(args.config)
    service = _real_service(mgr)
    n = service.store.run("UPDATE jobs SET state='pending', attempts=0, next_attempt_at=?, last_error=NULL "
                          "WHERE state='failed'" + ("" if args.all else " AND job_id=?"),
                          service.store.clock.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                          *([] if args.all else [args.job]))
    service.store.resolve_alerts_prefix("job:")
    _out({"reset_jobs": n})
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    _out(_real_service(_load(args.config)).snapshot())
    return 0


def cmd_backup_db(args: argparse.Namespace) -> int:
    service = _real_service(_load(args.config))
    service.store.backup_to(args.dest)
    _out({"backup": str(Path(args.dest).resolve())})
    return 0


def cmd_capabilities(_: argparse.Namespace) -> int:
    from .gopro_adapter import CAPABILITY_MATRIX
    _out(CAPABILITY_MATRIX)
    return 0


def cmd_init_config(args: argparse.Namespace) -> int:
    dest = Path(args.path)
    if dest.exists() and not args.force:
        print(f"{dest} exists; pass --force to overwrite", file=sys.stderr)
        return 2
    raw = {
        "timezone": args.timezone, "automatic_recording": True,
        "cameras": [{"id": "cam1", "name": "Camera 1 - Wheel", "serial": None, "sensitivity": 5.0}],
        "schedule": default_schedule(),
        "paths": {"state_dir": "state", "ingest_root": "ingest", "backup_root": "backup",
                  "clips_root": "Pottery Content"},
        "cleanup_enabled": False,
    }
    ConfigManager.create(dest, raw)
    print(f"wrote {dest}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import build_env, run_recording_day, summarize

    work = Path(args.workdir or tempfile.mkdtemp(prefix="pottery-demo-"))
    env = build_env(work, args.cameras)
    env.service.tick()
    env.clock.advance(60)
    run_recording_day(env, hours=8)
    env.service.run_until_idle()
    out = summarize(env)
    out.update(mode="simulator", workdir=str(work),
               note="SIMULATED cameras and generated video: this demonstrates the software path only")
    _out(out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pottery", description="Pottery studio recording system")
    p.add_argument("--version", action="version", version=f"pottery {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("preflight", help="check FFmpeg/ffprobe and the Open GoPro SDK")
    s.add_argument("--ffmpeg", default="ffmpeg")
    s.add_argument("--ffprobe", default="ffprobe")
    s.set_defaults(fn=cmd_preflight)

    s = sub.add_parser("check-config", help="validate a config file")
    s.add_argument("config")
    s.set_defaults(fn=cmd_check_config)

    s = sub.add_parser("init-config", help="write a minimal valid config")
    s.add_argument("path")
    s.add_argument("--timezone", default="America/Boise")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_init_config)

    s = sub.add_parser("discover", help="list USB-attached HERO cameras (mDNS)")
    s.add_argument("--timeout", type=float, default=5.0)
    s.add_argument("--simulate", action="store_true")
    s.set_defaults(fn=cmd_discover)

    s = sub.add_parser("validate-camera", help="bounded one-camera record/stop/download check (never deletes)")
    s.add_argument("--serial")
    s.add_argument("--interface")
    s.add_argument("--seconds", type=float, default=30.0)
    s.add_argument("--out-dir", default="validation")
    s.add_argument("--report")
    s.add_argument("--simulate", action="store_true", help="use the simulator (never counts as hardware validation)")
    s.set_defaults(fn=cmd_validate_camera)

    s = sub.add_parser("serve", help="run the service and the local dashboard")
    s.add_argument("--config", required=True)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--allow-non-loopback", action="store_true")
    s.add_argument("--cpu-workers", type=int, default=1, help="parallel motion-analysis/extraction workers")
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("process", help="offline processing: run pending jobs (download, analysis, clips, cleanup)")
    s.add_argument("--config", required=True)
    s.add_argument("--max-jobs", type=int, default=100000)
    s.add_argument("--wait", type=float, default=0.0, help="seconds to keep waiting for delayed retries")
    s.set_defaults(fn=cmd_process)

    s = sub.add_parser("retry", help="reset failed jobs to pending")
    s.add_argument("--config", required=True)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true")
    g.add_argument("--job", type=int)
    s.set_defaults(fn=cmd_retry)

    s = sub.add_parser("status", help="print the dashboard snapshot as JSON")
    s.add_argument("--config", required=True)
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("backup-db", help="consistent online copy of the SQLite state")
    s.add_argument("--config", required=True)
    s.add_argument("dest")
    s.set_defaults(fn=cmd_backup_db)

    s = sub.add_parser("capabilities", help="print the capability matrix")
    s.set_defaults(fn=cmd_capabilities)

    s = sub.add_parser("demo", help="accelerated simulation of a recording day (SIMULATED hardware)")
    s.add_argument("--cameras", type=int, choices=(1, 2, 3), default=3)
    s.add_argument("--workdir")
    s.set_defaults(fn=cmd_demo)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except PotteryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
