"""The production service: control ticks + bounded background job workers.

Control (scheduling/recording) and processing never share a thread or a lock:
a stuck analysis or a long download cannot delay a scheduled start/stop, and
a transfer is interrupted on request when its camera must record.
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import timedelta
from typing import Any, Callable

from . import cleanup, clips, ingest
from .clock import Clock, SystemClock, iso, parse_iso
from .config import ConfigManager
from .control import Controller
from .ctx import AdapterFactory, CameraPool, Context, default_disk_free
from .errors import Deferred, LeaseLost, ResourceExhausted
from .faults import NO_FAULTS, FaultInjector
from .media import MediaTools
from .store import Store

log = logging.getLogger("pottery.service")

IO_KINDS = ("discover", "download", "backup", "cleanup", "retention")
CPU_KINDS = ("analyze", "clips")
MAINTENANCE_INTERVAL_S = 3600


class Service:
    def __init__(self, cfg_mgr: ConfigManager, store: Store, adapter_factory: AdapterFactory, *,
                 clock: Clock | None = None, faults: FaultInjector = NO_FAULTS,
                 tools: MediaTools | None = None, disk_free: Callable[..., int] = default_disk_free) -> None:
        self.clock = clock or SystemClock()
        store.clock = self.clock
        ctl = cfg_mgr.config.control
        self.ctx = Context(cfg_mgr=cfg_mgr, store=store, clock=self.clock, pool=CameraPool(adapter_factory),
                           tools=tools or MediaTools(ctl.ffmpeg_bin, ctl.ffprobe_bin), faults=faults,
                           disk_free=disk_free, owner=f"svc-{uuid.uuid4().hex[:6]}")
        self.ctx.heartbeat = self._heartbeat
        self.ctx.job_token = lambda: (getattr(self._tls, "job", None) or {}).get("lease_owner") or "local"
        #: real-time seconds between background lease renewals (None disables the renewer; tests use that
        #: to prove the fencing path independently).
        self.lease_renew_interval_s: float | None = min(30.0, max(0.05, self.ctx.cfg.control.lease_s / 3))
        self.controller = Controller(self.ctx)
        self._tls = threading.local()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.store = store

    # --------------------------------------------------------------- startup
    def start(self) -> None:
        """Restart recovery: orphaned jobs go back to pending, pending delete
        intents are settled against the camera (never re-sent blindly)."""
        n = self.store.recover_running_jobs()
        for cam in self.ctx.cfg.cameras:
            self.store.ensure_camera(cam.id)
        for s in self.store.sessions():
            if s["state"] == "stopped":
                self.store.enqueue("discover", s["session_id"])
        for m in self.store.media_in_state("discovered", "downloading", "failed"):
            self.store.enqueue("download", m["media_id"])
        self.store.event("service_started", detail=f"recovered {n} orphaned job(s)")
        cleanup.reconcile_all(self.ctx)

    # ----------------------------------------------------------------- jobs
    def _heartbeat(self) -> None:
        """Renew the lease and fence: raises :class:`LeaseLost` once another
        worker owns the job.  Called before every externally visible publish."""
        job = getattr(self._tls, "job", None)
        if not job:
            return
        lost = getattr(self._tls, "lost", None)
        if (lost is not None and lost.is_set()) or \
                not self.store.renew_lease(job["job_id"], job["lease_owner"], self.ctx.cfg.control.lease_s):
            raise LeaseLost(f"lost lease on job {job['job_id']}")

    def _renew_loop(self, job: dict[str, Any], stop: threading.Event, lost: threading.Event) -> None:
        """Keep a live job's lease fresh during blocking work (ffmpeg, hashing)
        that cannot call the heartbeat itself."""
        interval = self.lease_renew_interval_s
        if interval is None:
            return
        while not stop.wait(interval):
            try:
                if not self.store.renew_lease(job["job_id"], job["lease_owner"], self.ctx.cfg.control.lease_s):
                    lost.set()
                    return
            except Exception:  # noqa: BLE001 - transient DB trouble: try again next beat
                log.exception("lease renewal failed")

    def _dispatch(self, job: dict[str, Any]) -> None:
        kind, key, ctx = job["kind"], job["key"], self.ctx
        if kind == "discover":
            ingest.discover_session(ctx, key)
        elif kind == "download":
            ingest.download_media(ctx, key)
        elif kind == "backup":
            ingest.backup_media(ctx, key)
        elif kind == "analyze":
            clips.analyze_media(ctx, key)
        elif kind == "clips":
            group, _, run_version = key.rpartition("|")
            clips.run_clips(ctx, group, run_version)
        elif kind == "cleanup":
            outcome = cleanup.cleanup_media(ctx, key)
            if outcome in ("denied_transient", "pending"):
                raise Deferred(f"cleanup {outcome}", 1800)
        elif kind == "retention":
            cleanup.retention_sweep(ctx)
        else:
            raise ValueError(f"unknown job kind {kind}")

    def run_job(self, job: dict[str, Any]) -> str:
        store, cfg = self.store, self.ctx.cfg
        self._tls.job = job
        jid, owner = job["job_id"], job["lease_owner"]
        stop_renew, lost = threading.Event(), threading.Event()
        self._tls.lost = lost
        renewer = threading.Thread(target=self._renew_loop, args=(job, stop_renew, lost),
                                   name=f"lease-{jid}", daemon=True)
        renewer.start()
        try:
            self._dispatch(job)
        except Deferred as d:
            store.finish_job(jid, owner, "pending", retry_in_s=d.delay_s, count_attempt=False)
            store.event("job_deferred", camera_id=None, job_id=jid, reason=d.reason, detail=job["key"])
            return "deferred"
        except ResourceExhausted as exc:
            delay = min(cfg.retry.max_s, cfg.retry.base_s * (2 ** min(job["blocked_count"], 10)))
            store.finish_job(jid, owner, "pending", error=str(exc), retry_in_s=delay, count_attempt=False,
                             blocked=True)
            store.raise_alert(f"disk:{job['kind']}", "error",
                              f"{job['kind']} paused: {exc}. Free disk space; nothing is deleted to make room.")
            store.event("job_blocked_disk", level="error", job_id=jid, reason="disk_reserve", detail=str(exc))
            return "blocked"
        except LeaseLost:
            store.event("job_lease_lost", level="warning", job_id=jid)
            return "lease_lost"
        except Exception as exc:  # noqa: BLE001 - bounded retry bookkeeping
            attempts = job["attempts"]
            reason = getattr(exc, "reason", type(exc).__name__)
            msg = f"{type(exc).__name__}: {exc}"
            if attempts >= cfg.retry.max_attempts:
                store.finish_job(jid, owner, "failed", error=msg)
                store.raise_alert(f"job:{job['kind']}:{job['key']}", "error",
                                  f"{job['kind']} gave up after {attempts} attempts: {msg}")
                store.event("job_failed", level="error", job_id=jid, attempt=attempts, reason=reason, detail=msg)
                return "failed"
            delay = min(cfg.retry.max_s, cfg.retry.base_s * (2 ** (attempts - 1)))
            store.finish_job(jid, owner, "pending", error=msg, retry_in_s=delay)
            store.event("job_retry", level="warning", job_id=jid, attempt=attempts, reason=reason, detail=msg)
            return "retry"
        finally:
            stop_renew.set()
            renewer.join(timeout=5)
            self._tls.job = None
            self._tls.lost = None
        store.finish_job(jid, owner, "done")
        store.resolve_alert(f"job:{job['kind']}:{job['key']}")
        store.resolve_alert(f"disk:{job['kind']}")
        return "done"

    def run_jobs_once(self, kinds: tuple[str, ...] | None = None) -> str | None:
        owner = f"{self.ctx.owner}-{uuid.uuid4().hex[:8]}"
        job = self.store.claim_job(owner, kinds, self.ctx.cfg.control.lease_s)
        if job is None:
            return None
        return self.run_job(job)

    def run_until_idle(self, max_jobs: int = 10_000, kinds: tuple[str, ...] | None = None) -> int:
        n = 0
        while n < max_jobs and self.run_jobs_once(kinds) is not None:
            n += 1
        return n

    # ------------------------------------------------------------ maintenance
    def maintenance(self) -> None:
        store, ctx = self.store, self.ctx
        now = self.clock.now()
        for s in store.sessions():
            if s["state"] == "stopped":
                store.enqueue("discover", s["session_id"])
        last = store.get_meta("maintenance_at")
        if last and (now - parse_iso(last)).total_seconds() < MAINTENANCE_INTERVAL_S:
            return
        store.set_meta("maintenance_at", iso(now))
        store.enqueue("retention", "sweep", reopen_done=True)
        if ctx.cfg.cleanup_enabled:
            for m in store.media_in_state("verified"):
                store.enqueue("cleanup", m["media_id"], reopen_done=True)

    def tick(self, parallel: bool = False) -> dict[str, dict[str, Any]]:
        self.ctx.cfg_mgr.reload()
        result = self.controller.tick(parallel=parallel)
        self.maintenance()
        return result

    # ------------------------------------------------------------------ run
    def serve(self, io_workers: int = 1, cpu_workers: int = 1) -> None:
        """Run until :meth:`shutdown`.  Control gets its own thread."""
        self.start()
        interval = self.ctx.cfg.control.tick_interval_s

        def control() -> None:
            while not self._stop.is_set():
                try:
                    self.tick(parallel=True)
                except Exception:  # noqa: BLE001
                    log.exception("control tick failed")
                self._stop.wait(interval)

        def worker(kinds: tuple[str, ...]) -> None:
            while not self._stop.is_set():
                try:
                    if self.run_jobs_once(kinds) is None:
                        self._stop.wait(2.0)
                except Exception:  # noqa: BLE001
                    log.exception("worker failed")
                    self._stop.wait(5.0)

        specs = [("control", control, ())] + [(f"io-{i}", worker, (IO_KINDS,)) for i in range(io_workers)] \
            + [(f"cpu-{i}", worker, (CPU_KINDS,)) for i in range(cpu_workers)]
        for name, fn, args in specs:
            t = threading.Thread(target=fn, args=args, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def shutdown(self, *, stop_recording: bool = False) -> None:
        """Stop loops, abort transfers, checkpoint.  Cameras are left as they
        are by default (recording continues on the camera's own SD card); pass
        ``stop_recording`` to stop them cleanly."""
        self._stop.set()
        for cam in self.ctx.cfg.cameras:
            self.ctx.pool.pause_event(cam.id).set()
        for t in self._threads:
            t.join(timeout=10)
        if stop_recording:
            self.controller.manual(None, "idle")
        self.ctx.pool.close()
        self.store.event("service_stopped", detail=f"stop_recording={stop_recording}")

    # -------------------------------------------------------------- snapshot
    def snapshot(self) -> dict[str, Any]:
        """Everything the dashboard shows, from persisted state."""
        ctx, store = self.ctx, self.store
        now = self.clock.now()
        cfg = ctx.cfg
        prog = store.progress()
        cams = []
        for cam in cfg.cameras:
            row = store.camera(cam.id)
            obs = row["observed"] or {}
            age = None
            if row["observed_at"]:
                age = (now - parse_iso(row["observed_at"])).total_seconds()
            pend = store.one("SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM media WHERE camera_id=? AND state IN "
                             "('discovered','downloading')", cam.id)
            cams.append({
                "id": cam.id, "name": cam.name, "enabled": cam.enabled,
                "requested": row["desired"], "requested_reason": row["desired_reason"],
                "observed": obs.get("label", "unknown") if obs else "unknown",
                "observed_at": row["observed_at"], "age_s": age,
                "stale": age is None or age > cfg.control.telemetry_stale_s,
                "overheating": obs.get("overheating"), "sd_remaining_kb": obs.get("sd_remaining_kb"),
                "sd_capacity_kb": obs.get("sd_capacity_kb"), "sd_status": obs.get("sd_status"),
                "error": row["last_error"], "escalated": bool(row["escalated"]),
                "command_result": row["command_result"], "pending_downloads": pend["n"],
                "pending_bytes": pend["b"],
                "confirmed_recording": bool(row["confirmed_recording"]),
            })
        totals = store.clip_totals()
        counts = {r["state"]: r["n"] for r in store.all("SELECT state, COUNT(*) n FROM media GROUP BY state")}
        return {
            "now": iso(now), "automatic_recording": cfg.automatic_recording, "timezone": cfg.timezone,
            "cameras": cams, "alerts": store.alerts(),
            "downloads": {k: v for k, v in prog.items() if k.startswith("download:")},
            "analysis": {k: v for k, v in prog.items() if k.startswith("analysis:")},
            "media_counts": counts, "clips": totals,
            "jobs": {r["state"]: r["n"] for r in store.all("SELECT state, COUNT(*) n FROM jobs GROUP BY state")},
            "cleanup_enabled": cfg.cleanup_enabled,
            "backup_same_volume_warning": _same_volume(ctx),
        }


def _same_volume(ctx: Context) -> bool:
    import os
    p = ctx.paths
    try:
        a = os.stat(p["ingest_root"]).st_dev if p["ingest_root"].exists() else None
        b = os.stat(p["backup_root"]).st_dev if p["backup_root"].exists() else None
        return a is not None and a == b
    except OSError:
        return False
