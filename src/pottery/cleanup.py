"""Conservative SD-card cleanup and raw retention.

Every observation handed to :func:`pottery.policy.deletion_allowed` is derived
*here, now* from the filesystem and the camera -- database "success" flags
alone never authorise a delete.  The only remote delete is a single-file
``delete`` preceded by a durable intent; lost responses are settled by
exact-identity listing reconciliation, so a re-used file name is never deleted.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path
from typing import Any

from .camera import CameraAdapter, RemoteFile, compare_generation
from .clips import analysis_version, group_key_of, group_members, verify_clip_run
from .clock import iso, parse_iso
from .config import CameraConfig
from .ctx import Context
from .errors import CameraError
from .ingest import validate_distinct_copies
from .media import sha256_file
from .motion import settings_version
from .policy import deletion_allowed


def _remote(m: dict[str, Any]) -> RemoteFile:
    return RemoteFile(m["remote_path"], m["size"], m["created"], m["modified"], m["gumi"], m["group_id"])


def _file_matches(path: str, sha: str, size: int) -> bool:
    p = Path(path)
    try:
        if not p.is_file():
            return False
        digest, n = sha256_file(p)
        return digest == sha and n == size
    except OSError:
        return False


class _NeedLocal(Exception):
    """Strict (camera-locked) evaluation reached a member whose local evidence
    was not gathered yet; the caller must gather it *outside* the camera lock."""

    def __init__(self, row: dict[str, Any]) -> None:
        super().__init__(row["media_id"])
        self.row = row


class _Memo(dict):
    """Per-evaluation cache so a recording's chapters are hashed once.

    ``strict`` memos (used while the camera lock is held) never hash or decode:
    a missing entry raises :class:`_NeedLocal` instead.
    """

    strict = False


def _stat_sig(path: Path | str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def _evidence_paths(ctx: Context, m: dict[str, Any]) -> list[Path]:
    """Every local file the verdict for ``m`` depends on (copies + clips)."""
    paths: list[Path] = []
    for c in ctx.store.copies(m["media_id"]).values():
        paths.append(Path(c["path"]))
    gk = group_key_of(m)
    for run in ctx.store.clip_runs_for_group(gk):
        if run["state"] != "complete":
            continue
        out_dir = Path(run["out_dir"] or ".")
        if run["manifest_path"]:
            paths.append(Path(run["manifest_path"]))
        for clip in ctx.store.clips_for_run(run["run_id"]):
            if clip["manifest_path"]:
                paths.append(Path(clip["manifest_path"]))
            paths.extend(out_dir / f for f in clip["files"])
    return paths


def _fingerprint(ctx: Context, rows: list[dict[str, Any]]) -> dict[str, tuple[int, int, int] | None]:
    sig: dict[str, tuple[int, int, int] | None] = {}
    for r in rows:
        for p in _evidence_paths(ctx, r):
            sig[str(p)] = _stat_sig(p)
    return sig


def local_copy_evidence(ctx: Context, m: dict[str, Any], memo: _Memo) -> dict[str, Any]:
    key = ("copies", m["media_id"])
    if key in memo:
        return memo[key]
    if memo.strict:
        raise _NeedLocal(m)
    copies = ctx.store.copies(m["media_id"])
    paths = ctx.paths
    orig, bak = copies.get("original"), copies.get("backup")
    ev = {"download_verified": False, "backup_verified": False, "copies": 0, "retention_protected": False}
    if m["state"] == "verified" and orig and orig["state"] == "verified":
        ev["download_verified"] = _file_matches(orig["path"], orig["sha256"], orig["size"])
    if ev["download_verified"] and bak and bak["state"] == "verified":
        distinct = validate_distinct_copies(Path(orig["path"]), Path(bak["path"]),
                                            paths["ingest_root"], paths["backup_root"]) is None
        same_content = bak["sha256"] == orig["sha256"] and bak["size"] == orig["size"]
        ev["backup_verified"] = distinct and same_content and _file_matches(bak["path"], bak["sha256"], bak["size"])
    ev["copies"] = int(ev["download_verified"]) + int(ev["backup_verified"])
    days = timedelta(days=ctx.cfg.retention_days)
    ev["retention_protected"] = bool(orig and bak and all(
        c["retain_until"] and parse_iso(c["retain_until"]) >= parse_iso(c["verified_at"]) + days
        for c in (orig, bak)))
    memo[key] = ev
    return ev


def clips_evidence(ctx: Context, m: dict[str, Any], memo: _Memo) -> bool:
    key = ("clips", group_key_of(m))
    if key not in memo:
        if memo.strict:
            raise _NeedLocal(m)
        cam = ctx.cfg.camera(m["camera_id"])
        version = analysis_version(ctx, cam)
        run_version = settings_version({"analysis": version, "clips": ctx.cfg.clip_settings()})
        members = ctx.store.all("SELECT * FROM media WHERE session_id IS ? AND recording_key IS ? AND camera_id=?",
                                m["session_id"], m["recording_key"], m["camera_id"])
        analysed = all(ctx.store.analysis(x["media_id"], version) for x in members)
        memo[key] = analysed and verify_clip_run(ctx, f"{group_key_of(m)}:{run_version}", decode=True)
    return memo[key]


def prefetch_local_evidence(ctx: Context, m: dict[str, Any], memo: _Memo) -> list[dict[str, Any]]:
    """Hash both copies and decode the clips for ``m``'s whole recording.  This
    is the slow part; it runs with *no camera lock held* so scheduled control
    is never queued behind it.  Returns the rows covered."""
    rows = group_members(ctx, m) or [m]
    for r in rows:
        local_copy_evidence(ctx, r, memo)
        ctx.heartbeat()
    clips_evidence(ctx, m, memo)
    return rows


def gather_evidence(ctx: Context, m: dict[str, Any], adapter: CameraAdapter,
                    listing: list[RemoteFile], memo: _Memo | None = None,
                    ) -> tuple[dict[str, Any], list[str]]:
    """Fresh evidence for deleting camera file ``m``; second value lists why not.

    With a ``memo`` the local (hash/decode) evidence comes from it; without one
    everything is computed here (offline use and tests of this function)."""
    memo = memo if memo is not None else _Memo()
    remote = _remote(m)
    local = local_copy_evidence(ctx, m, memo)
    st = adapter.status()
    cam = ctx.cfg.camera(m["camera_id"])
    current = next((f for f in listing if f.path == remote.path), None)
    scope = adapter.delete_scope(remote)
    group_safe = scope is not None and remote.path in scope
    scope_reasons: list[str] = []
    if group_safe:
        for path in scope:  # type: ignore[union-attr]
            entry = next((f for f in listing if f.path == path), None)
            row = None
            if entry is not None:
                for cand in ctx.store.all("SELECT * FROM media WHERE camera_id=? AND remote_path=?",
                                          m["camera_id"], path):
                    if compare_generation(_remote(cand), entry) == "same":
                        row = cand
                        break
            if row is None:
                group_safe = False
                scope_reasons.append(f"scope member {path} is not a known, identical verified file")
                break
            le = local_copy_evidence(ctx, row, memo)
            if not (le["download_verified"] and le["backup_verified"] and le["retention_protected"]
                    and clips_evidence(ctx, row, memo)):
                group_safe = False
                scope_reasons.append(f"scope member {path} lacks verified copies/clips")
                break
    ev: dict[str, Any] = {
        "enabled": ctx.cfg.cleanup_enabled is True,
        "download_verified": local["download_verified"],
        "backup_verified": local["backup_verified"],
        "clips_verified": clips_evidence(ctx, m, memo),
        "identity_matches": current is not None and compare_generation(remote, current) == "same",
        "camera_idle": st.encoding is False and st.busy is not True and ctx.desired(cam).state != "recording",
        "group_safe": group_safe,
        "retention_protected": local["retention_protected"],
        "verified_original_copies": local["copies"],
    }
    reasons = [k for k, v in ev.items() if k != "verified_original_copies" and v is not True]
    if ev["verified_original_copies"] < 2:
        reasons.append("verified_original_copies<2")
    return ev, reasons + scope_reasons


def reconcile_intents(ctx: Context, cam: CameraConfig, listing: list[RemoteFile]) -> int:
    """Settle intents left by a lost response/crash using *exact identity*."""
    store = ctx.store
    settled = 0
    for it in store.intents("intent", "sent"):
        if it["camera_id"] != cam.id:
            continue
        gen = it["remote_gen"]
        ours = RemoteFile(gen["path"], gen.get("size"), gen.get("created"), None, gen.get("gumi"))
        entry = next((f for f in listing if f.path == it["remote_path"]), None)
        if entry is None:
            outcome = "reconciled"
        else:
            verdict = compare_generation(ours, entry)
            if verdict == "same":
                store.update_intent(it["intent_id"], "abandoned_present",
                                    "file still present with identical generation; delete did not happen")
                store.event("delete_intent_not_executed", camera_id=cam.id, media_id=it["media_id"])
                continue
            if verdict == "ambiguous":
                store.raise_alert(f"delete:{it['intent_id']}:pending", "warning",
                                  f"{cam.name}: cannot tell whether {it['remote_path']} was deleted "
                                  "(generation evidence ambiguous)", cam.id)
                continue
            outcome = "reconciled_replaced"  # our generation is gone; a *different* file reuses the name
        store.update_intent(it["intent_id"], outcome)
        store.set_media_state(it["media_id"], "deleted_from_camera", "absent_after_delete_intent")
        store.resolve_alert(f"delete:{it['intent_id']}:pending")
        store.event("delete_reconciled", camera_id=cam.id, media_id=it["media_id"], reason=outcome)
        settled += 1
    return settled


def reconcile_all(ctx: Context) -> int:
    """Startup/periodic: settle pending intents for every camera (no deletes)."""
    total = 0
    pending = {i["camera_id"] for i in ctx.store.intents("intent", "sent")}
    for cam in ctx.cfg.cameras:
        if cam.id not in pending:
            continue
        try:
            with ctx.pool.exclusive(cam, timeout=10) as adapter:
                total += reconcile_intents(ctx, cam, adapter.list_media())
        except CameraError as exc:
            ctx.store.raise_alert(f"delete:{cam.id}:pending_unknown", "warning",
                                  f"{cam.name}: camera listing unavailable ({exc.reason}); deletion intents stay "
                                  "pending and are NOT assumed complete", cam.id)
    return total


def cleanup_media(ctx: Context, media_id: str) -> str:
    """Evaluate and, only if every prerequisite holds *now*, delete one camera file."""
    store = ctx.store
    m = store.media(media_id)
    if m is None or m["state"] != "verified":
        return "not_eligible"
    if not ctx.cfg.cleanup_enabled:
        return "disabled"
    cam = ctx.cfg.camera(m["camera_id"])
    # Phase 1 -- NO camera lock: hash originals/backups and decode clips.  Scheduled
    # control can take the camera at any moment while this runs.
    memo = _Memo()
    sig = _fingerprint(ctx, group_members(ctx, m) or [m])
    prefetch_local_evidence(ctx, m, memo)
    for _ in range(4):
        # Phase 2 -- camera lock, short: re-read remote identity, scope, idle state
        # and desired state, re-check that no local file changed since phase 1,
        # then (and only then) ask the policy and delete.
        strict = _Memo(memo)
        strict.strict = True
        wanted: list[dict[str, Any]] | None = None
        with ctx.pool.exclusive(cam, timeout=30) as adapter:
            listing = adapter.list_media()
            reconcile_intents(ctx, cam, listing)
            m = store.media(media_id) or m
            if m["state"] != "verified":
                return "already_deleted"
            try:
                ev, reasons = gather_evidence(ctx, m, adapter, listing, strict)
            except _NeedLocal as need:
                wanted = [need.row]
            else:
                now_sig = _fingerprint(ctx, group_members(ctx, m) or [m])
                if any(sig.get(k) != v for k, v in now_sig.items()):
                    store.event("cleanup_denied", camera_id=cam.id, media_id=media_id,
                                reason="local_files_changed_during_verification")
                    return "denied_transient"
                ctx.faults.check("cleanup.after_evidence")
                if not deletion_allowed(ev):
                    store.event("cleanup_denied", camera_id=cam.id, media_id=media_id, reason=",".join(reasons))
                    return "denied_transient" if set(reasons) <= {"camera_idle"} else "denied"
                return _delete_locked(ctx, cam, adapter, m, listing, media_id)
        # a scope member outside the recording group: gather its evidence unlocked, then retry
        for r in wanted or []:
            extra = group_members(ctx, r) or [r]
            sig.update(_fingerprint(ctx, extra))  # fingerprint BEFORE hashing
            for x in extra:
                local_copy_evidence(ctx, x, memo)
            clips_evidence(ctx, r, memo)
    return "denied_transient"


def _delete_locked(ctx: Context, cam: CameraConfig, adapter: CameraAdapter, m: dict[str, Any],
                   listing: list[RemoteFile], media_id: str) -> str:
    """The destructive step; the caller holds the camera lock and just obtained
    a positive :func:`deletion_allowed` verdict from fresh evidence."""
    store = ctx.store
    remote = _remote(m)
    scope = adapter.delete_scope(remote) or [remote.path]
    members = []
    for path in scope:
        entry = next(f for f in listing if f.path == path)
        for cand in store.all("SELECT * FROM media WHERE camera_id=? AND remote_path=?", cam.id, path):
            if compare_generation(_remote(cand), entry) == "same":
                members.append(cand)
    intents = {c["media_id"]: store.add_intent(c["media_id"], cam.id, c["remote_path"],
                                               _remote(c).generation()) for c in members}
    ctx.faults.check("delete.after_intent")
    try:
        adapter.delete(remote)
    except CameraError as exc:
        store.event("delete_response_lost", level="warning", camera_id=cam.id, media_id=media_id,
                    reason=exc.reason)
    for iid in intents.values():
        store.update_intent(iid, "sent")
    ctx.faults.check("delete.after_send")
    after = adapter.list_media()  # a failing listing leaves intents pending (never 'confirmed')
    reconcile_intents(ctx, cam, after)
    final = store.media(media_id)
    if final and final["state"] == "deleted_from_camera":
        store.event("camera_file_deleted", camera_id=cam.id, media_id=media_id, detail=m["remote_path"])
        return "deleted"
    return "pending"


def retention_sweep(ctx: Context) -> dict[str, int]:
    """Extend recorded retention if config grew; purge a *redundant backup* after
    its deadline only when the surviving original re-verifies.  The last
    verified original is never removed."""
    store = ctx.store
    now = ctx.clock.now()
    days = timedelta(days=ctx.cfg.retention_days)
    out = {"extended": 0, "purged_backups": 0, "blocked": 0}
    backup_root = ctx.paths["backup_root"]
    for m in store.all("SELECT * FROM media WHERE state IN ('verified','deleted_from_camera')"):
        copies = store.copies(m["media_id"])
        for role, c in copies.items():
            want = parse_iso(c["verified_at"]) + days
            if c["state"] == "verified" and (not c["retain_until"] or parse_iso(c["retain_until"]) < want):
                store.run("UPDATE copies SET retain_until=? WHERE media_id=? AND role=?",
                          iso(want), m["media_id"], role)
                c["retain_until"] = iso(want)  # the purge check below must see the extended deadline
                out["extended"] += 1
        orig, bak = copies.get("original"), copies.get("backup")
        if not (orig and bak and orig["state"] == "verified" and bak["state"] == "verified"):
            continue
        if parse_iso(bak["retain_until"] or iso(now + days)) > now:
            continue
        if not _file_matches(orig["path"], orig["sha256"], orig["size"]):
            store.raise_alert(f"media:{m['media_id']}:survivor_bad", "error",
                              f"{m['remote_path']}: original missing/corrupt - backup retained", m["camera_id"])
            out["blocked"] += 1
            continue
        bpath = Path(bak["path"])
        if bpath.resolve() == Path(orig["path"]).resolve():
            out["blocked"] += 1
            continue
        try:
            bpath.resolve().relative_to(backup_root.resolve())
        except ValueError:
            out["blocked"] += 1
            continue
        bpath.unlink(missing_ok=True)
        store.set_copy_state(m["media_id"], "backup", "purged")
        store.event("backup_purged", camera_id=m["camera_id"], media_id=m["media_id"],
                    reason="retention_expired", detail=str(bpath))
        out["purged_backups"] += 1
    return out
