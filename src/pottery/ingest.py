"""Settled enumeration, verified download and verified backup.

Nothing is certified without: a camera-reported byte count equal to the bytes
received, a clean ffprobe, a full decode with zero decoder complaints and a
SHA-256.  Files are written as ``.part`` and atomically published; a crash
between publish and the DB commit is repaired by revalidation on restart.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from .camera import CameraAdapter, RemoteFile, compare_generation, parse_chapter
from .clock import iso, parse_iso
from .config import CameraConfig
from .ctx import Context, translate_oserror
from .errors import CameraError, CameraNotReady, Deferred, MediaInvalid, ResourceExhausted, TransferPaused
from .media import ProbeInfo, fsync_path, publish, sha256_file, verify_local_file
from .pathsafe import confine, is_within, safe_local_basename

SLACK_S = 600  # attribution slack around a session window


# ----------------------------------------------------------------- discovery

def settle_listing(adapter: CameraAdapter, clock: Any, poll_interval_s: float, polls: int,
                   label: str = "camera") -> list[RemoteFile]:
    """Poll until the camera reports not-encoding/not-busy *and* two successive
    listings are identical.  A listing that fails raises (never 'empty')."""
    previous: list[tuple[Any, ...]] | None = None
    for _ in range(polls):
        st = adapter.status()
        if st.encoding is not False or st.busy is True:
            previous = None
            clock.sleep(poll_interval_s)
            continue
        listing = adapter.list_media()
        signature = sorted((f.path, f.size, f.created, f.gumi) for f in listing)
        if previous is not None and signature == previous:
            return listing
        previous = signature
        clock.sleep(poll_interval_s)
    raise CameraNotReady(f"{label}: camera did not settle (encoding or listing still changing)")


def wait_settled(ctx: Context, cam: CameraConfig, adapter: CameraAdapter) -> list[RemoteFile]:
    ctl = ctx.cfg.control
    return settle_listing(adapter, ctx.clock, ctl.poll_interval_s, ctl.settle_polls, cam.id)


def _capture_utc(created: int | None, session: dict[str, Any]) -> float | None:
    if created is None:
        return None
    offset = session.get("clock_offset_s")
    return created - (offset or 0.0)


def discover_session(ctx: Context, session_id: str) -> dict[str, int]:
    """Enumerate a stopped session's media after the camera has settled and
    queue downloads for identities not seen before."""
    store = ctx.store
    session = store.session(session_id)
    if session is None:
        raise KeyError(session_id)
    cam = ctx.cfg.camera(session["camera_id"])
    if ctx.desired(cam).state == "recording":
        raise Deferred("camera is scheduled to record; enumeration postponed", 60)
    with ctx.pool.exclusive(cam, timeout=30) as adapter:
        listing = wait_settled(ctx, cam, adapter)
    stop = parse_iso(session["stop_utc"]).timestamp() if session["stop_utc"] else None
    start = parse_iso(session["start_utc"]).timestamp()
    others = [s for s in store.sessions() if s["camera_id"] == cam.id and s["session_id"] != session_id]
    counts = {"new": 0, "existing": 0, "quarantined": 0, "skipped_other_session": 0}
    for f in sorted(listing, key=lambda x: (parse_chapter(x.path)[0] or x.path, parse_chapter(x.path)[1] or 0)):
        cap = _capture_utc(f.created, session)
        if cap is not None and stop is not None and not (start - SLACK_S <= cap <= stop + SLACK_S):
            if any(_in_window(cap, o) for o in others):
                counts["skipped_other_session"] += 1
                continue
        key, chapter = parse_chapter(f.path)
        dest_rel = "/".join([session["local_date"], cam.dir_name, session_id, safe_local_basename(f.path)])
        media_id, outcome = store.register_media(cam.id, session_id, f, key or f"file:{f.path}", chapter, dest_rel)
        counts[outcome] += 1
        if outcome == "new":
            store.enqueue("download", media_id)
        elif outcome == "quarantined":
            store.raise_alert(f"media:{media_id}:quarantined", "error",
                              f"{cam.name}: {f.path} reappeared with ambiguous generation evidence; "
                              "left untouched on the camera and not downloaded", cam.id)
        elif outcome == "existing":
            m = store.media(media_id)
            if m and m["state"] in ("discovered", "failed") and not store.job("download", media_id):
                store.enqueue("download", media_id)
    store.update_session(session_id, state="completed_empty" if not listing else "enumerated")
    store.event("session_enumerated", camera_id=cam.id, detail=f"{session_id} {counts}")
    return counts


def _in_window(cap: float, s: dict[str, Any]) -> bool:
    if not s["stop_utc"]:
        return False
    return parse_iso(s["start_utc"]).timestamp() - SLACK_S <= cap <= parse_iso(s["stop_utc"]).timestamp() + SLACK_S


# ------------------------------------------------------------------ download

def _remote_of(m: dict[str, Any]) -> RemoteFile:
    return RemoteFile(m["remote_path"], m["size"], m["created"], m["modified"], m["gumi"], m["group_id"])


def _commit_original(ctx: Context, m: dict[str, Any], dest: Path, info: ProbeInfo, sha: str, size: int) -> None:
    now = ctx.clock.now()
    retain = now + timedelta(days=ctx.cfg.retention_days)
    with ctx.store.tx() as c:
        c.execute("INSERT INTO copies(media_id,role,path,size,sha256,verified_at,retain_until,state) "
                  "VALUES(?,?,?,?,?,?,?, 'verified') ON CONFLICT(media_id,role) DO UPDATE SET "
                  "path=excluded.path,size=excluded.size,sha256=excluded.sha256,"
                  "verified_at=excluded.verified_at,retain_until=excluded.retain_until,state='verified'",
                  (m["media_id"], "original", str(dest), size, sha, iso(now), iso(retain)))
        c.execute("UPDATE media SET state='verified', state_reason=NULL, probe=?, duration=? WHERE media_id=?",
                  (json.dumps(info.to_json()), info.duration, m["media_id"]))
    ctx.store.enqueue("backup", m["media_id"])
    ctx.store.clear_progress(f"download:{m['media_id']}")
    ctx.store.resolve_alert(f"media:{m['media_id']}:download")
    ctx.store.event("original_verified", camera_id=m["camera_id"], media_id=m["media_id"],
                    detail=f"{size} bytes sha256={sha[:12]}")


def download_media(ctx: Context, media_id: str) -> None:
    store = ctx.store
    m = store.media(media_id)
    if m is None:
        raise KeyError(media_id)
    if m["state"] in ("verified", "quarantined", "deleted_from_camera"):
        return
    cam = ctx.cfg.camera(m["camera_id"])
    ingest = ctx.paths["ingest_root"]
    dest = confine(ingest, *m["dest_rel"].split("/"))
    part = dest.with_name(dest.name + ".part")

    # Crash recovery: a published file without a DB commit is revalidated, not trusted.
    if dest.exists():
        try:
            info = verify_local_file(ctx.tools, dest, m["size"])
            sha, size = sha256_file(dest)
            _commit_original(ctx, m, dest, info, sha, size)
            store.event("original_recovered", camera_id=cam.id, media_id=media_id,
                        reason="published_file_revalidated")
            return
        except MediaInvalid as exc:
            stamp = ctx.clock.now().strftime("%Y%m%dT%H%M%S")
            os.replace(dest, dest.with_name(f"{dest.name}.rejected-{stamp}"))
            store.event("published_file_rejected", level="warning", camera_id=cam.id, media_id=media_id,
                        reason=exc.reason, detail=str(exc))
    if part.exists():
        part.unlink()  # restart from zero: Range support is never assumed

    if ctx.desired(cam).state == "recording":
        raise Deferred("camera must record; transfer paused", 60)
    if m["size"] is None:
        store.set_media_state(media_id, "unverifiable", "size_unknown")
        store.raise_alert(f"media:{media_id}:download", "error",
                          f"{cam.name}: {m['remote_path']} has no byte size; it cannot be certified "
                          "and will never be deleted", cam.id)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    ctx.ensure_space(dest.parent, int(m["size"]), f"download {m['remote_path']}")

    pause = ctx.pool.pause_event(cam.id)
    remote = _remote_of(m)
    store.set_media_state(media_id, "downloading")
    last = [0.0]
    started = time.monotonic()

    def on_progress(n: int) -> None:
        now = time.monotonic()
        if now - last[0] >= 0.5:
            last[0] = now
            store.set_progress(f"download:{media_id}", {"bytes": n, "total": m["size"], "path": m["remote_path"],
                                                        "rate_bps": n / max(now - started, 1e-6)})
            ctx.heartbeat()
        ctx.faults.check("download.mid_write")

    try:
        with ctx.pool.exclusive(cam, timeout=30) as adapter:
            st = adapter.status()
            if st.encoding is not False or st.busy is True:
                raise CameraNotReady(f"{cam.id}: busy/encoding")
            current = next((f for f in adapter.list_media() if f.path == remote.path), None)
            if current is None or compare_generation(remote, current) != "same":
                store.set_media_state(media_id, "stale", "remote_identity_changed")
                store.event("stale_identity", level="warning", camera_id=cam.id, media_id=media_id,
                            reason="file replaced or removed on camera before download")
                return
            try:
                with open(part, "wb") as fh:
                    adapter.download(remote, fh, progress=on_progress, should_abort=pause.is_set)
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError as exc:
                part.unlink(missing_ok=True)
                raise translate_oserror(exc, f"download {remote.path}") from exc
    except TransferPaused:
        part.unlink(missing_ok=True)
        store.set_media_state(media_id, "discovered", "transfer_paused")
        raise Deferred("transfer paused for camera control", 30)
    except (CameraError, ResourceExhausted, Deferred) as exc:
        part.unlink(missing_ok=True)
        store.set_media_state(media_id, "discovered", f"transfer_interrupted:{getattr(exc, 'reason', 'error')}")
        raise

    try:
        info = verify_local_file(ctx.tools, part, m["size"])
    except MediaInvalid as exc:
        part.unlink(missing_ok=True)
        store.set_media_state(media_id, "discovered", f"verification_failed:{exc.reason}")
        store.raise_alert(f"media:{media_id}:download", "warning",
                          f"{cam.name}: {m['remote_path']} failed verification ({exc.reason}); will retry", cam.id)
        raise
    sha, size = sha256_file(part)
    ctx.faults.check("download.before_publish")
    ctx.heartbeat()  # fence: only the current lease holder may publish
    publish(part, dest)
    ctx.faults.check("download.after_publish")  # crash window: file published, DB not yet committed
    _commit_original(ctx, m, dest, info, sha, size)


# -------------------------------------------------------------------- backup

def validate_distinct_copies(orig: Path, backup: Path, ingest_root: Path, backup_root: Path) -> str | None:
    """Return a reason string if ``backup`` is not a genuinely separate copy."""
    try:
        if orig.is_symlink() or backup.is_symlink():
            return "symlink_copy"
        if not is_within(ingest_root, orig) or not is_within(backup_root, backup):
            return "copy_outside_root"
        if ingest_root.resolve() == backup_root.resolve() or is_within(ingest_root, backup_root) \
                or is_within(backup_root, ingest_root):
            return "roots_overlap"
        a, b = orig.stat(), backup.stat()
        if (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino) and a.st_ino != 0:
            return "same_file"
        if a.st_nlink > 1 or b.st_nlink > 1:
            return "hardlinked_copy"
    except OSError as exc:
        return f"copy_unreadable:{exc.errno}"
    return None


def backup_media(ctx: Context, media_id: str) -> None:
    store = ctx.store
    m = store.media(media_id)
    copies = store.copies(media_id)
    orig = copies.get("original")
    if m is None or orig is None or m["state"] != "verified":
        raise MediaInvalid(f"{media_id}: no verified original to back up", reason="no_original")
    cam = ctx.cfg.camera(m["camera_id"])
    paths = ctx.paths
    src = Path(orig["path"])
    final = confine(paths["backup_root"], *m["dest_rel"].split("/"))
    existing = copies.get("backup")
    if existing and existing["state"] == "verified" and final.exists():
        if validate_distinct_copies(src, final, paths["ingest_root"], paths["backup_root"]) is None \
                and sha256_file(final)[0] == existing["sha256"]:
            _after_backup(ctx, m)
            return
    # fresh evidence that the source we copy from is still the verified original
    sha_src, size_src = sha256_file(src)
    if sha_src != orig["sha256"] or size_src != orig["size"]:
        store.raise_alert(f"media:{media_id}:original_corrupt", "error",
                          f"{cam.name}: original of {m['remote_path']} no longer matches its verified hash", cam.id)
        raise MediaInvalid("original changed after verification", reason="original_corrupt")
    final.parent.mkdir(parents=True, exist_ok=True)
    ctx.ensure_space(final.parent, size_src, f"backup {m['remote_path']}")
    tmp = final.with_name(final.name + ".part")
    try:
        h = hashlib.sha256()
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while chunk := fi.read(4 * 1024 * 1024):
                fo.write(chunk)
                h.update(chunk)
                ctx.faults.check("backup.mid_write")
            fo.flush()
            os.fsync(fo.fileno())
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise translate_oserror(exc, f"backup {m['remote_path']}") from exc
    except BaseException:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise
    if h.hexdigest() != sha_src:
        tmp.unlink(missing_ok=True)
        raise MediaInvalid("backup hash differs from source while copying", reason="backup_mismatch")
    ctx.heartbeat()
    publish(tmp, final)
    reason = validate_distinct_copies(src, final, paths["ingest_root"], paths["backup_root"])
    if reason is not None:
        raise MediaInvalid(f"backup is not an independent copy: {reason}", reason=reason)
    again, size = sha256_file(final)  # re-read from disk, not from the copy buffer
    if again != sha_src or size != size_src:
        raise MediaInvalid("backup failed read-back verification", reason="backup_mismatch")
    now = ctx.clock.now()
    store.put_copy(media_id, "backup", str(final), size, again, now, now + timedelta(days=ctx.cfg.retention_days))
    store.event("backup_verified", camera_id=m["camera_id"], media_id=media_id, detail=str(final))
    _after_backup(ctx, m)


def _after_backup(ctx: Context, m: dict[str, Any]) -> None:
    ctx.store.enqueue("analyze", m["media_id"])
