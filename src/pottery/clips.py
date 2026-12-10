"""Analysis jobs, clip planning (through :func:`pottery.policy.merge_activity`),
GOP-aware lossless extraction and manifests.

Planning happens on a *continuity group* timeline: chapters of one recording
that follow each other without a genuine time gap are laid end to end, so
activity near a chapter boundary keeps its pre/post padding across the boundary
and becomes one logical clip with ordered per-chapter parts.  A real gap
(by camera timestamps) splits the timeline; nothing is ever bridged.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .clock import iso
from .config import CameraConfig
from .ctx import Context, translate_oserror
from .errors import Deferred, MediaInvalid, ResourceExhausted
from .media import ProbeInfo, fsync_dir, publish, sha256_file
from .motion import MotionSettings, analyze_video, settings_version
from .pathsafe import confine, safe_name
from .policy import merge_activity

EPS = 1e-6


def motion_settings(ctx: Context, cam: CameraConfig) -> MotionSettings:
    m = ctx.cfg.motion
    return MotionSettings(sensitivity=cam.sensitivity, roi=cam.roi, sample_fps=m.sample_fps,
                          analysis_width=m.analysis_width, blur_kernel=m.blur_kernel,
                          min_on_samples=m.min_on_samples, hold_samples=m.hold_samples)


def analysis_version(ctx: Context, cam: CameraConfig) -> str:
    return settings_version(ctx.cfg.analysis_settings(cam))


def group_key_of(m: dict[str, Any]) -> str:
    return f"{m['session_id']}|{m['recording_key']}"


def group_members(ctx: Context, m: dict[str, Any]) -> list[dict[str, Any]]:
    rows = ctx.store.all("SELECT * FROM media WHERE session_id IS ? AND recording_key IS ? AND camera_id=? "
                         "ORDER BY chapter, created", m["session_id"], m["recording_key"], m["camera_id"])
    return rows


# ------------------------------------------------------------------ analysis

def analyze_media(ctx: Context, media_id: str) -> None:
    store = ctx.store
    m = store.media(media_id)
    copies = store.copies(media_id)
    if m is None or m["state"] != "verified" or "original" not in copies:
        raise MediaInvalid(f"{media_id}: nothing verified to analyze", reason="no_original")
    cam = ctx.cfg.camera(m["camera_id"])
    version = analysis_version(ctx, cam)
    if store.analysis(media_id, version) is None:
        src = Path(copies["original"]["path"])
        if not src.exists() or src.stat().st_size != copies["original"]["size"]:
            raise MediaInvalid("original missing or resized since verification", reason="original_corrupt")

        def progress(frac: float) -> None:
            store.set_progress(f"analysis:{media_id}", {"fraction": round(frac, 3), "path": m["remote_path"]})
            ctx.heartbeat()

        res = analyze_video(src, motion_settings(ctx, cam), duration=m["duration"], progress=progress,
                            faults=ctx.faults)
        store.put_analysis(media_id, version, res.intervals, res.duration, res.samples, res.elapsed_s,
                           res.settings)
        store.clear_progress(f"analysis:{media_id}")
        store.event("analysis_complete", camera_id=cam.id, media_id=media_id,
                    detail=f"{len(res.intervals)} raw intervals, {res.samples} samples, {res.elapsed_s:.2f}s")
    enqueue_group_if_ready(ctx, m)


def enqueue_group_if_ready(ctx: Context, m: dict[str, Any]) -> bool:
    cam = ctx.cfg.camera(m["camera_id"])
    version = analysis_version(ctx, cam)
    members = group_members(ctx, m)
    ready = all(x["state"] == "verified" and ctx.store.analysis(x["media_id"], version) for x in members)
    if not ready:
        return False
    run_version = settings_version({"analysis": version, "clips": ctx.cfg.clip_settings()})
    ctx.store.enqueue("clips", f"{group_key_of(m)}|{run_version}", {"group": group_key_of(m)})
    return True


# ------------------------------------------------------------------ planning

@dataclass
class Chapter:
    media: dict[str, Any]
    duration: float
    offset: float = 0.0


def continuity_groups(members: list[dict[str, Any]], tolerance_s: float) -> tuple[list[list[Chapter]], list[dict]]:
    """Split ordered chapters wherever footage is not contiguous."""
    groups: list[list[Chapter]] = []
    breaks: list[dict] = []
    prev: dict[str, Any] | None = None
    for m in members:
        ch = Chapter(m, float(m["duration"]))
        if prev is not None:
            reason = None
            pc, cc = prev["chapter"], m["chapter"]
            if pc is not None and cc is not None and cc != pc + 1:
                reason = f"missing chapter between {pc} and {cc}"
            elif prev["created"] is not None and m["created"] is not None:
                gap = m["created"] - (prev["created"] + float(prev["duration"]))
                if gap > tolerance_s:
                    reason = f"time gap of {gap:.0f}s between chapters"
                elif gap < -tolerance_s:
                    reason = f"chapter timestamps contradict chapter order ({gap:.0f}s)"
            if reason:
                breaks.append({"after_media": prev["media_id"], "before_media": m["media_id"], "reason": reason})
                groups.append([])
        if not groups:
            groups.append([])
        grp = groups[-1]
        ch.offset = sum(c.duration for c in grp)
        grp.append(ch)
        prev = m
    return [g for g in groups if g], breaks


def _capture_estimate(session: dict[str, Any], created: int | None) -> dict[str, Any]:
    offset = session.get("clock_offset_s")
    uncertain = created is None or offset is None
    est = None if created is None else datetime.fromtimestamp(created - (offset or 0.0), tz=timezone.utc)
    reason = []
    if created is None:
        reason.append("camera did not report a creation time")
    if offset is None:
        reason.append("camera clock offset was not measured; creation time taken as UTC")
    return {"chapter_start_utc": iso(est) if est else None, "uncertain": uncertain,
            "offset_s": offset, "offset_source": session.get("clock_source"),
            "uncertainty_s": session.get("clock_uncertainty_s"), "note": "; ".join(reason) or None}


def build_plan(ctx: Context, members: list[dict[str, Any]], version: str) -> dict[str, Any]:
    cc = ctx.cfg.clips
    groups, breaks = continuity_groups(members, cc.chapter_gap_tolerance_s)
    clips: list[dict[str, Any]] = []
    for gi, grp in enumerate(groups):
        total = sum(c.duration for c in grp)
        raw: list[tuple[float, float]] = []
        for c in grp:
            a = ctx.store.analysis(c.media["media_id"], version)
            assert a is not None
            for s, e in a["intervals"]:
                s2, e2 = c.offset + s, min(c.offset + e, total)
                if e2 > s2:
                    raw.append((s2, e2))
        for start, end in merge_activity(raw, duration=total, pre=cc.pre_s, post=cc.post_s,
                                         gap=cc.merge_gap_s, minimum=cc.minimum_s):
            parts = []
            for c in grp:
                ps, pe = max(start, c.offset), min(end, c.offset + c.duration)
                if pe - ps > 1e-3:
                    parts.append({"media_id": c.media["media_id"], "chapter": c.media["chapter"],
                                  "start": ps - c.offset, "end": pe - c.offset})
            clips.append({"group": gi, "start": start, "end": end, "parts": parts})
    return {"clips": clips, "breaks": breaks,
            "groups": [[{"media_id": c.media["media_id"], "offset": c.offset, "duration": c.duration}
                        for c in g] for g in groups]}


def _next_clip_number(ctx: Context, out_dir: Path) -> int:
    best = 0
    for r in ctx.store.all("SELECT plan FROM clip_runs WHERE out_dir=?", str(out_dir)):
        for c in (json.loads(r["plan"]) if r["plan"] else {}).get("clips", []):
            best = max(best, c.get("number", 0))
    return best + 1


# ---------------------------------------------------------------- extraction

def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def extract_part(ctx: Context, src: Path, src_info: ProbeInfo, req_start: float, req_end: float,
                 final: Path, keyframes: list[float], packets: list[float]) -> dict[str, Any]:
    """Cut ``[req_start, req_end]`` from ``src`` into ``final`` (published
    atomically only after probe + full decode + coverage checks)."""
    tools = ctx.tools
    mode = ctx.cfg.clips.mode
    fps = src_info.fps or 30.0
    frame = 1.0 / fps
    if mode == "copy":
        starts = [k for k in keyframes if k <= req_start + EPS]
        actual_start = starts[-1] if starts else 0.0
        later = [p for p in packets if p >= req_end - EPS]
        actual_end = min(later[0] if later else src_info.duration, src_info.duration)
        seek = actual_start + 0.5 * frame
        cmd = ["-ss", f"{seek:.6f}", "-i", str(src), "-t", f"{actual_end - actual_start:.6f}",
               "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-avoid_negative_ts", "make_zero",
               "-movflags", "+faststart"]
    else:
        actual_start, actual_end = req_start, min(req_end, src_info.duration)
        cmd = ["-ss", f"{actual_start:.6f}", "-i", str(src), "-t", f"{actual_end - actual_start:.6f}",
               "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-crf", "14", "-preset", "medium",
               "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    # unique per lease owner so a reclaimed zombie can never share a temp file with its successor
    token = safe_name(ctx.job_token(), "x")[-24:]
    tmp = final.with_name(final.stem + f".part-{token}" + final.suffix)
    final.parent.mkdir(parents=True, exist_ok=True)
    for stale in final.parent.glob(f"{final.stem}.part*{final.suffix}"):  # crashed/superseded attempts
        if stale != tmp:
            stale.unlink(missing_ok=True)
    tmp.unlink(missing_ok=True)
    # reserve check on the *clips* volume, before any bytes are written (nothing is purged to make room)
    src_size = src.stat().st_size
    fraction = min(1.0, (actual_end - actual_start + 2.0) / max(src_info.duration, 1e-3))
    ctx.ensure_space(final.parent, int(src_size * fraction * 1.1) + 1_000_000, f"clip extraction {final.name}")
    ctx.faults.check("clips.before_extract")
    try:
        proc = tools.ffmpeg_run([*cmd, str(tmp)], timeout=3600)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if proc.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        low = (proc.stderr or "").lower()
        if "no space left" in low or "disk quota" in low or "not enough space" in low:
            raise ResourceExhausted(f"clip extraction {final.name}: ffmpeg reported disk full")
        raise MediaInvalid(f"ffmpeg extraction failed ({proc.returncode}): {proc.stderr.strip()[:300]}",
                           reason="extract_failed")
    try:
        info = tools.probe(tmp)
        tools.decode_check(tmp)
        if mode == "copy":
            if (info.codec, info.width, info.height) != (src_info.codec, src_info.width, src_info.height) \
                    or abs(info.fps - src_info.fps) > 0.01 or info.has_audio != src_info.has_audio:
                raise MediaInvalid("stream copy changed codec/resolution/frame rate/audio", reason="copy_mismatch")
        out_end = actual_start + info.duration
        if actual_start > req_start + frame + EPS or out_end < req_end - 2 * frame - EPS:
            raise MediaInvalid(f"output [{actual_start:.2f},{out_end:.2f}] does not cover "
                               f"[{req_start:.2f},{req_end:.2f}]", reason="coverage")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:
        ctx.heartbeat()  # fence: a job whose lease was lost must not publish
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    publish(tmp, final)
    ctx.faults.check("clips.after_part_publish")
    sha, size = sha256_file(final)
    return {"file": final.name, "sha256": sha, "size": size, "codec": info.codec, "width": info.width,
            "height": info.height, "fps": info.fps, "has_audio": info.has_audio, "duration": info.duration,
            "requested": [req_start, req_end], "actual": [actual_start, out_end],
            "surplus_before_s": max(0.0, req_start - actual_start), "surplus_after_s": max(0.0, out_end - req_end)}


def _clip_files_ok(clip_manifest: Path, out_dir: Path) -> bool:
    try:
        data = json.loads(clip_manifest.read_text(encoding="utf-8"))
        return all((out_dir / p["file"]).exists() and sha256_file(out_dir / p["file"])[0] == p["sha256"]
                   for p in data["parts"])
    except (OSError, ValueError, KeyError):
        return False


def run_clips(ctx: Context, group_key: str, run_version: str) -> None:
    store = ctx.store
    session_id, _, rec_key = group_key.partition("|")
    first = store.one("SELECT * FROM media WHERE session_id IS ? AND recording_key IS ? LIMIT 1", session_id, rec_key)
    if first is None:
        raise MediaInvalid(f"unknown group {group_key}", reason="no_group")
    cam = ctx.cfg.camera(first["camera_id"])
    version = analysis_version(ctx, cam)
    if settings_version({"analysis": version, "clips": ctx.cfg.clip_settings()}) != run_version:
        store.event("clips_job_superseded", camera_id=cam.id, reason="settings_changed", detail=group_key)
        return  # a newer-version job is (or will be) queued by the analysis path
    members = group_members(ctx, first)
    if not all(x["state"] == "verified" and store.analysis(x["media_id"], version) for x in members):
        raise Deferred("group not fully verified and analysed yet", 120)
    session = store.session(session_id) or {}
    run_id = f"{group_key}:{run_version}"
    run = store.clip_run(run_id)
    clips_root = ctx.paths["clips_root"]
    if run and run["state"] == "complete" and verify_clip_run(ctx, run_id):
        enqueue_cleanups(ctx, members)
        return

    base = confine(clips_root, session["local_date"], cam.dir_name)
    if run is None:
        prior = [r for r in store.clip_runs_for_group(group_key) if r["run_id"] != run_id]
        out_dir = base / f"rev-{run_version}" if prior else base
        plan = build_plan(ctx, members, version)
        number = _next_clip_number(ctx, out_dir)
        for c in plan["clips"]:
            c["number"] = number
            number += 1
            c["name"] = f"Clip_{c['number']:03d}"
        store.upsert_clip_run(run_id, group_key=group_key, camera_id=cam.id, local_date=session["local_date"],
                              version=run_version, state="planned", out_dir=str(out_dir), plan=plan)
        run = store.clip_run(run_id)
    assert run is not None
    out_dir = Path(run["out_dir"])
    plan = run["plan"]
    mdir = out_dir / "_manifests"
    mine = f".part-{safe_name(ctx.job_token(), 'x')[-24:]}"
    if out_dir.is_dir():  # temp files of a crashed/superseded owner (only the lease holder runs this)
        for stale in out_dir.glob("*.part-*"):
            if mine not in stale.name:
                stale.unlink(missing_ok=True)
    by_id = {x["media_id"]: x for x in members}
    cache: dict[str, tuple[ProbeInfo, list[float], list[float]]] = {}
    done: list[dict[str, Any]] = []
    for idx, clip in enumerate(plan["clips"], start=1):
        name = clip["name"]
        manifest = mdir / f"{name}.json"
        if manifest.exists() and _clip_files_ok(manifest, out_dir):
            adopted = json.loads(manifest.read_text(encoding="utf-8"))  # crash after publish: revalidated, kept
            store.put_clip(f"{run_id}#{idx}", run_id, idx, "complete", str(manifest),
                           [p["file"] for p in adopted["parts"]], clip["start"], clip["end"])
            done.append(adopted)
            continue
        files: list[dict[str, Any]] = []
        multi = len(clip["parts"]) > 1
        for pi, part in enumerate(clip["parts"], start=1):
            med = by_id[part["media_id"]]
            orig = store.copies(med["media_id"])["original"]
            src = Path(orig["path"])
            if not src.exists():
                raise MediaInvalid(f"original missing for {med['remote_path']}", reason="original_missing")
            if med["media_id"] not in cache:
                info = ProbeInfo.from_json(json.loads(med["probe"]))
                cache[med["media_id"]] = (info, ctx.tools.keyframes(src), ctx.tools.packet_times(src))
            info, kfs, pkts = cache[med["media_id"]]
            final = out_dir / (f"{name}_p{pi}.mp4" if multi else f"{name}.mp4")
            try:
                rec = extract_part(ctx, src, info, part["start"], part["end"], final, kfs, pkts)
            except OSError as exc:
                raise translate_oserror(exc, f"clip {name}") from exc
            rec.update({"source_media_id": med["media_id"], "source_remote_path": med["remote_path"],
                        "source_chapter": med["chapter"], "source_original_sha256": orig["sha256"]})
            cap = _capture_estimate(session, med["created"])
            if cap["chapter_start_utc"]:
                chapter_start = datetime.strptime(cap["chapter_start_utc"], "%Y-%m-%dT%H:%M:%S.%fZ")
                rec["capture_start_utc_estimate"] = iso((chapter_start + timedelta(seconds=rec["actual"][0]))
                                                       .replace(tzinfo=timezone.utc))
            else:
                rec["capture_start_utc_estimate"] = None
            files.append(rec)
        cap0 = _capture_estimate(session, by_id[clip["parts"][0]["media_id"]]["created"])
        manifest_data = {
            "schema": 1, "clip": name, "logical_clip": True, "camera_id": cam.id, "camera_name": cam.name,
            "camera_serial": (store.camera(cam.id).get("identity") or {}).get("serial") or cam.serial,
            "session_id": session_id, "local_date": session["local_date"], "timezone": session["tz"],
            "run_version": run_version, "settings": {"analysis": ctx.cfg.analysis_settings(cam),
                                                     "clips": ctx.cfg.clip_settings()},
            "mode": ctx.cfg.clips.mode, "requested_range_in_group_s": [clip["start"], clip["end"]],
            "continuity_group": clip["group"], "parts": files,
            "capture": {"start_utc_estimate": files[0]["capture_start_utc_estimate"],
                        "uncertain": cap0["uncertain"], "offset_s": cap0["offset_s"],
                        "offset_source": cap0["offset_source"], "uncertainty_s": cap0["uncertainty_s"],
                        "note": cap0["note"] or "camera clocks are not frame-synchronised; "
                                               "align multi-angle clips by capture time then by eye"},
            "created_utc": iso(ctx.clock.now()),
        }
        ctx.faults.check("clips.before_manifest")
        ctx.heartbeat()
        try:
            _write_json_atomic(manifest, manifest_data)
        except OSError as exc:
            raise translate_oserror(exc, f"clip manifest {name}") from exc
        ctx.faults.check("clips.after_publish")  # crash window: files + manifest on disk, DB not yet updated
        store.put_clip(f"{run_id}#{idx}", run_id, idx, "complete", str(manifest), [f["file"] for f in files],
                       clip["start"], clip["end"])
        done.append(manifest_data)

    ctx.heartbeat()
    group_manifest = mdir / f"group_{safe_name(session_id)}_{safe_name(rec_key.replace('/', '_'))}_{run_version}.json"
    try:
        _write_json_atomic(group_manifest, {
            "schema": 1, "run_id": run_id, "camera_id": cam.id, "session_id": session_id,
            "recording": rec_key, "local_date": session["local_date"], "run_version": run_version,
            "chapters": [{"media_id": x["media_id"], "remote_path": x["remote_path"], "chapter": x["chapter"],
                          "duration": x["duration"], "created": x["created"],
                          "original_sha256": store.copies(x["media_id"])["original"]["sha256"],
                          "raw_activity_intervals": store.analysis(x["media_id"], version)["intervals"]}
                         for x in members],
            "breaks": plan["breaks"], "clips": [c["clip"] for c in done],
            "result": "clips_extracted" if done else "no_activity_detected",
            "note": "an empty clip list is a valid result; the originals are kept and the camera files are not eligible "
                    "for automatic deletion",
        })
    except OSError as exc:
        raise translate_oserror(exc, "group manifest") from exc
    ctx.heartbeat()  # fence again right before the completion commit
    total = sum(c["requested_range_in_group_s"][1] - c["requested_range_in_group_s"][0] for c in done)
    store.upsert_clip_run(run_id, state="complete", manifest_path=str(group_manifest), clip_count=len(done),
                          total_duration=total, completed_at=iso(ctx.clock.now()))
    store.event("clips_complete", camera_id=cam.id, detail=f"{run_id} {len(done)} clips")
    enqueue_cleanups(ctx, members)


def enqueue_cleanups(ctx: Context, members: list[dict[str, Any]]) -> None:
    if not ctx.cfg.cleanup_enabled:
        return
    for x in members:
        if x["state"] == "verified":
            ctx.store.enqueue("cleanup", x["media_id"])


def verify_clip_run(ctx: Context, run_id: str, *, decode: bool = False) -> bool:
    """Fresh check that a completed run's manifest, clip files and hashes are
    all present and (optionally) decodable.  Zero clips => False."""
    run = ctx.store.clip_run(run_id)
    if not run or run["state"] != "complete" or not run["clip_count"]:
        return False
    out_dir = Path(run["out_dir"])
    clips = ctx.store.clips_for_run(run_id)
    if len(clips) != run["clip_count"] or not Path(run["manifest_path"] or "").exists():
        return False
    for c in clips:
        mpath = Path(c["manifest_path"] or "")
        if c["state"] != "complete" or not mpath.exists():
            return False
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
            for p in data["parts"]:
                f = out_dir / p["file"]
                if not f.exists() or sha256_file(f)[0] != p["sha256"]:
                    return False
                if decode:
                    ctx.tools.probe(f)
                    ctx.tools.decode_check(f)
        except (OSError, ValueError, KeyError, MediaInvalid):
            return False
    return True
