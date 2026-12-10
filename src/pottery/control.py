"""Desired-state reconciliation of camera recording.

Each tick computes the desired state from the schedule/overrides, *observes*
the camera, and only then acts.  A shutter acknowledgement is never treated as
success: the camera must be observed encoding.  Failures use persisted,
exponentially backed-off, bounded retries and then escalate to an alert and
stop sending commands (until the next schedule boundary or a manual command).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

from .camera import CameraAdapter, CameraStatus
from .clock import iso, parse_iso
from .config import CameraConfig
from .ctx import Context
from .errors import AmbiguousIdentity, CameraError, Deferred, WakeRequired
from .schedule import Desired, override_expiry

BAD_SD = {"full", "removed", "format_error"}
#: failures that only mean "could not reach the camera"; they clear once it answers again
CONNECTIVITY = {"timeout", "disconnected", "wake_required", "sdk_error"}


class Controller:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx

    # ------------------------------------------------------------- utilities
    def backoff(self, attempts: int) -> float:
        r = self.ctx.cfg.retry
        return min(r.max_s, r.base_s * (2 ** max(0, attempts - 1)))

    def _alert(self, cam: CameraConfig, kind: str, severity: str, message: str) -> None:
        self.ctx.store.raise_alert(f"camera:{cam.id}:{kind}", severity, f"{cam.name}: {message}", cam.id)

    def _clear(self, cam: CameraConfig, *kinds: str) -> None:
        for k in kinds:
            self.ctx.store.resolve_alert(f"camera:{cam.id}:{k}")

    def _fail(self, cam: CameraConfig, reason: str, message: str, *, command: bool,
              retryable: bool = True) -> None:
        ctx, store = self.ctx, self.ctx.store
        row = store.camera(cam.id)
        attempts = row["attempts"] + 1
        now = ctx.clock.now()
        escalate = (command and attempts >= ctx.cfg.retry.max_attempts) or not retryable
        # once escalated, only probe at the slowest cadence
        delay = ctx.cfg.retry.max_s if (escalate or row["escalated"]) else self.backoff(attempts)
        fields: dict[str, Any] = {"attempts": attempts, "last_error": f"{reason}: {message}",
                                  "last_error_at": iso(now),
                                  "next_attempt_at": iso(now + timedelta(seconds=delay))}
        if escalate and not row["escalated"]:
            fields.update(escalated=1, escalation_reason=reason)
            self._alert(cam, "escalated", "error",
                        f"automatic recovery gave up after {attempts} attempt(s): {reason} - {message}. "
                        "Commands are paused until the next schedule boundary or a manual command.")
        store.update_camera(cam.id, **fields)
        store.event("camera_failure", level="warning", camera_id=cam.id, attempt=attempts, reason=reason,
                    detail=message)
        self._alert(cam, reason, "warning", message)

    def _reset(self, cam: CameraConfig) -> None:
        self.ctx.store.update_camera(cam.id, attempts=0, next_attempt_at=None, escalated=0,
                                     escalation_reason=None, last_error=None)
        self.ctx.store.resolve_alerts_prefix(f"camera:{cam.id}:")

    # ------------------------------------------------------------------ tick
    def tick(self, parallel: bool = False) -> dict[str, dict[str, Any]]:
        cams = self.ctx.cfg.enabled_cameras
        if parallel and len(cams) > 1:
            with ThreadPoolExecutor(max_workers=len(cams)) as pool:
                return dict(zip([c.id for c in cams], pool.map(self.reconcile, cams)))
        return {c.id: self.reconcile(c) for c in cams}

    def reconcile(self, cam: CameraConfig) -> dict[str, Any]:
        """One camera, fully isolated: an exception here never touches others."""
        ctx = self.ctx
        try:
            return self._reconcile(cam)
        except Deferred as exc:  # lock busy with a transfer we are not allowed to interrupt
            return {"camera": cam.id, "skipped": exc.reason}
        except Exception as exc:  # noqa: BLE001 - isolate cameras from each other
            ctx.store.event("reconcile_error", level="error", camera_id=cam.id, reason=type(exc).__name__,
                            detail=str(exc))
            return {"camera": cam.id, "error": f"{type(exc).__name__}: {exc}"}

    def _reconcile(self, cam: CameraConfig) -> dict[str, Any]:
        ctx, store = self.ctx, self.ctx.store
        now = ctx.clock.now()
        d = ctx.desired(cam)
        row = store.camera(cam.id)
        key = d.window_key if d.reason == "schedule" else f"{d.reason}:{d.state}:{d.override_expires}"
        if row["window_key"] != key:  # a schedule/override boundary: forget old failures
            self._reset(cam)
            store.update_camera(cam.id, window_key=key, premature_stops=0)
            row = store.camera(cam.id)
        store.update_camera(cam.id, desired=d.state, desired_reason=d.reason, desired_at=iso(now))
        if row["next_attempt_at"] and now < parse_iso(row["next_attempt_at"]):
            return {"camera": cam.id, "desired": d.state, "skipped": "backoff"}
        try:
            with ctx.pool.exclusive(cam, timeout=15, interrupt_transfer=d.state == "recording") as adapter:
                try:
                    st = adapter.status()
                except CameraError:
                    ctx.pool.invalidate(cam.id)
                    raise
                self._record_observation(cam, adapter, st)
                if row["escalated"] and row["escalation_reason"] in CONNECTIVITY:
                    self._reset(cam)  # it answers again: connectivity escalations are not sticky
                    row = store.camera(cam.id)
                if d.state == "recording":
                    return self._ensure_recording(cam, adapter, st, d, row)
                return self._ensure_idle(cam, adapter, st, d, row)
        except AmbiguousIdentity as exc:
            self._observed_offline(cam, exc)
            self._fail(cam, exc.reason, str(exc), command=False, retryable=False)
        except CameraError as exc:
            self._observed_offline(cam, exc)
            self._fail(cam, exc.reason, str(exc), command=d.state == "recording" and not isinstance(exc, WakeRequired),
                       retryable=exc.retryable)
        return {"camera": cam.id, "desired": d.state, "confirmed": False,
                "error": store.camera(cam.id)["last_error"]}

    # --------------------------------------------------------- observations
    def _observed_offline(self, cam: CameraConfig, exc: CameraError) -> None:
        now = self.ctx.clock.now()
        st = CameraStatus(observed_at=now, reachable=False, error=f"{exc.reason}: {exc}")
        self.ctx.store.update_camera(cam.id, observed=st.to_json(), observed_at=iso(now))
        hint = (" (USB cannot wake a sleeping camera - check power, cable and wake it manually)"
                if isinstance(exc, WakeRequired) else "")
        self._alert(cam, "offline", "error" if isinstance(exc, (WakeRequired, AmbiguousIdentity)) else "warning",
                    f"camera not reachable: {exc.reason}{hint}")

    def _record_observation(self, cam: CameraConfig, adapter: CameraAdapter, st: CameraStatus) -> None:
        store = self.ctx.store
        ident = adapter.identity()
        store.update_camera(cam.id, observed=st.to_json(), observed_at=iso(st.observed_at),
                            identity=(ident.__dict__ if ident else None))
        self._clear(cam, "offline", "wake_required", "disconnected", "timeout", "status_unknown")
        if st.overheating is True:
            self._alert(cam, "overheating", "error", "camera reports overheating; recording paused until it cools")
        else:
            self._clear(cam, "overheating")
        if st.sd_status in BAD_SD or st.sd_remaining_kb == 0:
            self._alert(cam, "sd_full", "error",
                        f"SD card cannot record (status={st.sd_status}, remaining_kb={st.sd_remaining_kb}); "
                        "free space or insert a card - nothing is deleted automatically")
        else:
            self._clear(cam, "sd_full")

    # ------------------------------------------------------------- recording
    def _ensure_recording(self, cam: CameraConfig, adapter: CameraAdapter, st: CameraStatus,
                          d: Desired, row: dict[str, Any]) -> dict[str, Any]:
        ctx, store = self.ctx, self.ctx.store
        if st.encoding is True:
            self._open_session(cam, adapter, d)
            if row["attempts"] or row["escalated"]:
                self._reset(cam)
            store.update_camera(cam.id, confirmed_recording=1, confirmed_at=iso(ctx.clock.now()))
            self._finish(cam, d, True, None)
            return {"camera": cam.id, "desired": "recording", "confirmed": True}
        if st.encoding is None:
            self._fail(cam, "status_unknown", "camera did not report encoding state; not sending commands",
                       command=False)
            return {"camera": cam.id, "desired": "recording", "confirmed": False, "error": "status_unknown"}
        if row["confirmed_recording"] and store.open_session(cam.id):  # we saw it recording, now it is not
            stops = row["premature_stops"] + 1
            store.update_camera(cam.id, premature_stops=stops, confirmed_recording=0)
            store.event("premature_stop", level="warning", camera_id=cam.id, attempt=stops,
                        reason="recording ended while the schedule wants recording")
            self._alert(cam, "premature_stop", "warning",
                        f"recording ended prematurely ({stops}x in this window)")
            row = store.camera(cam.id)
            if stops > ctx.cfg.control.max_premature_stops:
                self._fail(cam, "premature_stop_limit",
                           f"{stops} premature stops; not restarting automatically", command=False,
                           retryable=False)
                return {"camera": cam.id, "desired": "recording", "confirmed": False, "error": "premature_stop_limit"}
        if row["escalated"]:
            return {"camera": cam.id, "desired": "recording", "confirmed": False, "error": "escalated"}
        if st.overheating is True:
            self._fail(cam, "overheating", "camera reports overheating; waiting before retrying", command=True)
            return {"camera": cam.id, "desired": "recording", "confirmed": False, "error": "overheating"}
        if st.sd_status in BAD_SD or st.sd_remaining_kb == 0:
            self._fail(cam, "sd_full", "SD card is full or unusable; recording cannot start", command=False,
                       retryable=False)
            return {"camera": cam.id, "desired": "recording", "confirmed": False, "error": "sd_full"}
        if st.busy is True:
            return {"camera": cam.id, "desired": "recording", "confirmed": False, "skipped": "busy"}
        try:
            adapter.start_recording()
        except CameraError as exc:
            self._fail(cam, exc.reason, str(exc), command=True, retryable=exc.retryable)
            return {"camera": cam.id, "desired": "recording", "confirmed": False, "error": exc.reason}
        ctl = ctx.cfg.control
        for _ in range(ctl.confirm_polls):
            ctx.clock.sleep(ctl.poll_interval_s)
            try:
                now_st = adapter.status()
            except CameraError:
                continue
            if now_st.encoding is True:
                self._record_observation(cam, adapter, now_st)
                self._open_session(cam, adapter, d)
                self._reset(cam)
                store.update_camera(cam.id, confirmed_recording=1, confirmed_at=iso(ctx.clock.now()))
                self._finish(cam, d, True, None)
                return {"camera": cam.id, "desired": "recording", "confirmed": True}
        self._fail(cam, "start_unconfirmed",
                   "shutter was acknowledged but the camera never reported encoding", command=True)
        self._finish(cam, d, False, "start_unconfirmed")
        return {"camera": cam.id, "desired": "recording", "confirmed": False, "error": "start_unconfirmed"}

    def _finish(self, cam: CameraConfig, d: Desired, confirmed: bool, error: str | None) -> None:
        self.ctx.store.update_camera(cam.id, command_result={
            "at": iso(self.ctx.clock.now()), "desired": d.state, "confirmed": confirmed, "error": error})

    # ------------------------------------------------------------------ idle
    def _ensure_idle(self, cam: CameraConfig, adapter: CameraAdapter, st: CameraStatus,
                     d: Desired, row: dict[str, Any]) -> dict[str, Any]:
        ctx, store = self.ctx, self.ctx.store
        if st.encoding is True:
            if row["escalated"]:
                return {"camera": cam.id, "desired": "idle", "confirmed": False, "error": "escalated"}
            try:
                adapter.stop_recording()
            except CameraError as exc:
                self._fail(cam, exc.reason, str(exc), command=True, retryable=exc.retryable)
                return {"camera": cam.id, "desired": "idle", "confirmed": False, "error": exc.reason}
            ctl = ctx.cfg.control
            stopped = False
            for _ in range(ctl.confirm_polls):
                ctx.clock.sleep(ctl.poll_interval_s)
                try:
                    now_st = adapter.status()
                except CameraError:
                    continue
                if now_st.encoding is False:
                    stopped, st = True, now_st
                    break
            if not stopped:
                self._fail(cam, "stop_unconfirmed", "camera still reports encoding after stop", command=True)
                self._finish(cam, d, False, "stop_unconfirmed")
                return {"camera": cam.id, "desired": "idle", "confirmed": False, "error": "stop_unconfirmed"}
            self._record_observation(cam, adapter, st)
        if st.encoding is False:
            sess = store.open_session(cam.id)
            if sess:
                self._close_session(cam, sess)
            if row["attempts"] or row["escalated"]:
                self._reset(cam)
            store.update_camera(cam.id, confirmed_recording=0)
            self._keep_ready(cam, adapter, row)
            self._finish(cam, d, True, None)
            return {"camera": cam.id, "desired": "idle", "confirmed": True}
        return {"camera": cam.id, "desired": "idle", "confirmed": False, "error": "status_unknown"}

    def _keep_ready(self, cam: CameraConfig, adapter: CameraAdapter, row: dict[str, Any]) -> None:
        ctx = self.ctx
        now = ctx.clock.now()
        last = row["keep_ready_at"]
        if last and (now - parse_iso(last)).total_seconds() < ctx.cfg.control.keep_ready_interval_s:
            return
        try:
            adapter.keep_ready()
            ctx.store.update_camera(cam.id, keep_ready_at=iso(now))
            self._clear(cam, "keep_ready_failed")
        except CameraError as exc:
            self._alert(cam, "keep_ready_failed", "warning", f"keep-ready failed: {exc.reason}")

    # -------------------------------------------------------------- sessions
    def _open_session(self, cam: CameraConfig, adapter: CameraAdapter, d: Desired) -> None:
        ctx, store = self.ctx, self.ctx.store
        if store.open_session(cam.id):
            return
        now = ctx.clock.now()
        offset: tuple[float | None, str, float | None] = (None, "unavailable", None)
        try:
            if ctx.cfg.control.sync_camera_clock:
                adapter.sync_clock(now)
            t0 = ctx.clock.now()
            cam_time = adapter.camera_time()
            t1 = ctx.clock.now()
            if cam_time is not None:
                host_mid = (t0.timestamp() + t1.timestamp()) / 2
                offset = (cam_time.timestamp() - host_mid, "camera_get_date_time",
                          (t1 - t0).total_seconds() / 2 + 1.0)
        except CameraError:
            pass
        sid = f"{cam.id}-{now.strftime('%Y%m%dT%H%M%SZ')}"
        store.create_session(sid, cam.id, now.astimezone(ctx.cfg.tz).date().isoformat(), ctx.cfg.timezone,
                             now, d.window_key, d.reason, offset)
        store.event("session_started", camera_id=cam.id, detail=sid)

    def _close_session(self, cam: CameraConfig, sess: dict[str, Any]) -> None:
        store = self.ctx.store
        store.update_session(sess["session_id"], state="stopped", stop_utc=iso(self.ctx.clock.now()))
        store.enqueue("discover", sess["session_id"])
        store.event("session_stopped", camera_id=cam.id, detail=sess["session_id"])

    # --------------------------------------------------------------- manual
    def manual(self, camera_ids: list[str] | None, state: str) -> dict[str, dict[str, Any]]:
        """Manual start/stop.  The override lasts until the next schedule
        boundary (or reset) and works with automatic recording disabled.  The
        result reports what was *confirmed*, not what was requested."""
        if state not in ("recording", "idle"):
            raise ValueError("state must be 'recording' or 'idle'")
        ctx = self.ctx
        cams = [c for c in ctx.cfg.enabled_cameras if camera_ids is None or c.id in camera_ids]
        expiry = override_expiry(ctx.cfg, ctx.clock.now())
        out = {}
        for cam in cams:
            ctx.store.set_override(cam.id, state, expiry)
            self._reset(cam)
            out[cam.id] = self.reconcile(cam)
        return out

    def reset_override(self, camera_id: str | None = None) -> None:
        self.ctx.store.clear_override(camera_id)
