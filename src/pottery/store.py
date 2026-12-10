"""SQLite persistence: sessions, media identities, copies, jobs, analyses,
clip runs, delete intents, events and alerts.

Design rules
------------
* Every state transition that other components rely on is one transaction.
* Job claiming is an atomic ``UPDATE`` with a lease so two workers (or a
  restarted service plus a zombie) cannot both own a job.
* There is *no* cross-resource transaction illusion: filesystem publishes are
  atomic renames and are revalidated after restart before the DB is trusted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from .camera import RemoteFile, compare_generation
from .clock import Clock, SystemClock, iso

log = logging.getLogger("pottery.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS cameras(
  camera_id TEXT PRIMARY KEY, desired TEXT, desired_reason TEXT, desired_at TEXT,
  window_key TEXT, observed TEXT, observed_at TEXT, identity TEXT,
  last_error TEXT, last_error_at TEXT, attempts INTEGER DEFAULT 0, next_attempt_at TEXT,
  escalated INTEGER DEFAULT 0, escalation_reason TEXT, premature_stops INTEGER DEFAULT 0,
  keep_ready_at TEXT, confirmed_recording INTEGER DEFAULT 0, confirmed_at TEXT, command_result TEXT);
CREATE TABLE IF NOT EXISTS overrides(
  scope TEXT PRIMARY KEY, state TEXT NOT NULL, set_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  session_id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, local_date TEXT NOT NULL, tz TEXT NOT NULL,
  start_utc TEXT NOT NULL, stop_utc TEXT, state TEXT NOT NULL, window_key TEXT, reason TEXT,
  clock_offset_s REAL, clock_source TEXT, clock_uncertainty_s REAL);
CREATE TABLE IF NOT EXISTS media(
  media_id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, session_id TEXT, remote_path TEXT NOT NULL,
  size INTEGER, created INTEGER, modified INTEGER, gumi TEXT, group_id TEXT,
  recording_key TEXT, chapter INTEGER, state TEXT NOT NULL, state_reason TEXT,
  dest_rel TEXT, first_seen TEXT, last_seen TEXT, probe TEXT, duration REAL);
CREATE INDEX IF NOT EXISTS media_path ON media(camera_id, remote_path);
CREATE INDEX IF NOT EXISTS media_session ON media(session_id);
CREATE TABLE IF NOT EXISTS copies(
  media_id TEXT NOT NULL, role TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL,
  sha256 TEXT NOT NULL, verified_at TEXT NOT NULL, retain_until TEXT, state TEXT NOT NULL DEFAULT 'verified',
  PRIMARY KEY(media_id, role));
CREATE TABLE IF NOT EXISTS jobs(
  job_id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, key TEXT NOT NULL, payload TEXT,
  state TEXT NOT NULL, attempts INTEGER DEFAULT 0, next_attempt_at TEXT, lease_owner TEXT,
  lease_expires TEXT, last_error TEXT, blocked_count INTEGER DEFAULT 0, created TEXT, updated TEXT,
  UNIQUE(kind, key));
CREATE TABLE IF NOT EXISTS analyses(
  media_id TEXT NOT NULL, version TEXT NOT NULL, state TEXT NOT NULL, intervals TEXT, duration REAL,
  samples INTEGER, elapsed_s REAL, settings TEXT, completed_at TEXT, PRIMARY KEY(media_id, version));
CREATE TABLE IF NOT EXISTS clip_runs(
  run_id TEXT PRIMARY KEY, group_key TEXT NOT NULL, camera_id TEXT NOT NULL, local_date TEXT NOT NULL,
  version TEXT NOT NULL, state TEXT NOT NULL, out_dir TEXT, manifest_path TEXT,
  clip_count INTEGER DEFAULT 0, total_duration REAL DEFAULT 0, plan TEXT, created TEXT, completed_at TEXT);
CREATE TABLE IF NOT EXISTS clips(
  clip_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, idx INTEGER NOT NULL, state TEXT NOT NULL,
  manifest_path TEXT, files TEXT, start_s REAL, end_s REAL, duration REAL);
CREATE TABLE IF NOT EXISTS delete_intents(
  intent_id INTEGER PRIMARY KEY AUTOINCREMENT, media_id TEXT NOT NULL, camera_id TEXT NOT NULL,
  remote_path TEXT NOT NULL, remote_gen TEXT NOT NULL, state TEXT NOT NULL, created TEXT,
  updated TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, level TEXT NOT NULL, kind TEXT NOT NULL,
  camera_id TEXT, media_id TEXT, job_id INTEGER, attempt INTEGER, reason TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS alerts(
  key TEXT PRIMARY KEY, severity TEXT, camera_id TEXT, message TEXT, first_seen TEXT,
  last_seen TEXT, resolved_at TEXT, count INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS progress(key TEXT PRIMARY KEY, value TEXT, updated TEXT);
"""

JOB_PRIORITY = {"discover": 0, "download": 1, "backup": 2, "analyze": 3, "clips": 4,
                "cleanup": 5, "retention": 6}


def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(r) if r is not None else None


class Store:
    def __init__(self, path: Path | str, clock: Clock | None = None):
        self.path = str(path)
        self.clock = clock or SystemClock()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------------------------------------------------------------- basics
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def one(self, sql: str, *args: Any) -> dict[str, Any] | None:
        with self._lock:
            return _row(self._conn.execute(sql, args).fetchone())

    def all(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def run(self, sql: str, *args: Any) -> int:
        with self._lock:
            return self._conn.execute(sql, args).rowcount

    def now(self) -> datetime:
        return self.clock.now()

    def backup_to(self, dest: Path | str) -> None:
        """Consistent online copy of the database (safe while running)."""
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(str(dest))
            try:
                self._conn.backup(target)
            finally:
                target.close()

    # ----------------------------------------------------------------- meta
    def get_meta(self, key: str, default: Any = None) -> Any:
        r = self.one("SELECT value FROM meta WHERE key=?", key)
        return json.loads(r["value"]) if r else default

    def set_meta(self, key: str, value: Any) -> None:
        self.run("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 key, json.dumps(value))

    # -------------------------------------------------------------- cameras
    def ensure_camera(self, camera_id: str) -> None:
        self.run("INSERT OR IGNORE INTO cameras(camera_id, desired) VALUES(?, 'idle')", camera_id)

    def camera(self, camera_id: str) -> dict[str, Any]:
        self.ensure_camera(camera_id)
        row = self.one("SELECT * FROM cameras WHERE camera_id=?", camera_id)
        assert row is not None
        for k in ("observed", "identity", "command_result"):
            row[k] = json.loads(row[k]) if row.get(k) else None
        return row

    def update_camera(self, camera_id: str, **fields: Any) -> None:
        self.ensure_camera(camera_id)
        if not fields:
            return
        cols = []
        vals: list[Any] = []
        for k, v in fields.items():
            cols.append(f"{k}=?")
            vals.append(json.dumps(v) if k in ("observed", "identity", "command_result") and v is not None else v)
        self.run(f"UPDATE cameras SET {', '.join(cols)} WHERE camera_id=?", *vals, camera_id)

    # ------------------------------------------------------------ overrides
    def set_override(self, scope: str, state: str, expires_at: datetime) -> None:
        self.run("INSERT INTO overrides(scope,state,set_at,expires_at) VALUES(?,?,?,?) "
                 "ON CONFLICT(scope) DO UPDATE SET state=excluded.state,set_at=excluded.set_at,"
                 "expires_at=excluded.expires_at", scope, state, iso(self.now()), iso(expires_at))

    def overrides(self) -> list[dict[str, Any]]:
        return self.all("SELECT * FROM overrides")

    def clear_override(self, scope: str | None = None) -> None:
        if scope is None:
            self.run("DELETE FROM overrides")
        else:
            self.run("DELETE FROM overrides WHERE scope=?", scope)

    # ------------------------------------------------------------- sessions
    def create_session(self, session_id: str, camera_id: str, local_date: str, tz: str,
                       start: datetime, window_key: str | None, reason: str,
                       offset: tuple[float | None, str, float | None]) -> None:
        self.run("INSERT OR IGNORE INTO sessions(session_id,camera_id,local_date,tz,start_utc,state,"
                 "window_key,reason,clock_offset_s,clock_source,clock_uncertainty_s) "
                 "VALUES(?,?,?,?,?,'recording',?,?,?,?,?)",
                 session_id, camera_id, local_date, tz, iso(start), window_key, reason,
                 offset[0], offset[1], offset[2])

    def open_session(self, camera_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM sessions WHERE camera_id=? AND state='recording' "
                        "ORDER BY start_utc DESC LIMIT 1", camera_id)

    def session(self, session_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM sessions WHERE session_id=?", session_id)

    def update_session(self, session_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.run(f"UPDATE sessions SET {cols} WHERE session_id=?", *fields.values(), session_id)

    def sessions(self) -> list[dict[str, Any]]:
        return self.all("SELECT * FROM sessions ORDER BY start_utc")

    # ---------------------------------------------------------------- media
    @staticmethod
    def make_media_id(camera_id: str, f: RemoteFile) -> str:
        raw = f"{camera_id}|{f.path}|{f.size}|{f.created}|{f.gumi}"
        return "m" + hashlib.sha1(raw.encode()).hexdigest()[:16]

    def register_media(self, camera_id: str, session_id: str | None, f: RemoteFile,
                       recording_key: str | None, chapter: int | None,
                       dest_rel: str) -> tuple[str, str]:
        """Record a listed remote file; returns ``(media_id, outcome)``.

        ``outcome`` is ``existing`` (identity known), ``new``, or ``quarantined``
        (same path as a known file but generation evidence cannot decide
        whether it is the same footage -> never downloaded over or deleted).
        """
        now = iso(self.now())
        with self.tx() as c:
            rows = c.execute("SELECT * FROM media WHERE camera_id=? AND remote_path=?",
                             (camera_id, f.path)).fetchall()
            verdicts = []
            for r in rows:
                old = RemoteFile(r["remote_path"], r["size"], r["created"], r["modified"], r["gumi"])
                verdict = compare_generation(old, f)
                if verdict == "same":
                    c.execute("UPDATE media SET last_seen=? WHERE media_id=?", (now, r["media_id"]))
                    return r["media_id"], "existing"
                verdicts.append(verdict)
            media_id = self.make_media_id(camera_id, f)
            quarantine = "ambiguous" in verdicts
            if quarantine:
                n = c.execute("SELECT COUNT(*) FROM media WHERE media_id LIKE ?", (media_id + "-q%",)).fetchone()[0]
                media_id = f"{media_id}-q{n + 1}"
            dup = c.execute("SELECT 1 FROM media WHERE session_id IS ? AND dest_rel=?",
                            (session_id, dest_rel)).fetchone()
            if dup:
                stem, dot, ext = dest_rel.rpartition(".")
                dest_rel = f"{stem}__{media_id[-6:]}.{ext}" if dot else f"{dest_rel}__{media_id[-6:]}"
            c.execute(
                "INSERT INTO media(media_id,camera_id,session_id,remote_path,size,created,modified,gumi,"
                "group_id,recording_key,chapter,state,state_reason,dest_rel,first_seen,last_seen) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (media_id, camera_id, session_id, f.path, f.size, f.created, f.modified, f.gumi,
                 f.group_id, recording_key, chapter,
                 "quarantined" if quarantine else "discovered",
                 "ambiguous_generation_same_filename" if quarantine else None,
                 dest_rel, now, now))
            return media_id, "quarantined" if quarantine else "new"

    def media(self, media_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM media WHERE media_id=?", media_id)

    def media_for_session(self, session_id: str) -> list[dict[str, Any]]:
        return self.all("SELECT * FROM media WHERE session_id=? ORDER BY recording_key, chapter, created",
                        session_id)

    def media_in_state(self, *states: str) -> list[dict[str, Any]]:
        q = ",".join("?" * len(states))
        return self.all(f"SELECT * FROM media WHERE state IN ({q}) ORDER BY first_seen", *states)

    def set_media_state(self, media_id: str, state: str, reason: str | None = None) -> None:
        self.run("UPDATE media SET state=?, state_reason=? WHERE media_id=?", state, reason, media_id)

    # --------------------------------------------------------------- copies
    def put_copy(self, media_id: str, role: str, path: str, size: int, sha256: str,
                 verified_at: datetime, retain_until: datetime | None) -> None:
        self.run("INSERT INTO copies(media_id,role,path,size,sha256,verified_at,retain_until,state) "
                 "VALUES(?,?,?,?,?,?,?, 'verified') ON CONFLICT(media_id,role) DO UPDATE SET "
                 "path=excluded.path,size=excluded.size,sha256=excluded.sha256,"
                 "verified_at=excluded.verified_at,retain_until=excluded.retain_until,state='verified'",
                 media_id, role, path, size, sha256, iso(verified_at),
                 iso(retain_until) if retain_until else None)

    def copies(self, media_id: str) -> dict[str, dict[str, Any]]:
        return {r["role"]: r for r in self.all("SELECT * FROM copies WHERE media_id=?", media_id)}

    def set_copy_state(self, media_id: str, role: str, state: str) -> None:
        self.run("UPDATE copies SET state=? WHERE media_id=? AND role=?", state, media_id, role)

    # ----------------------------------------------------------------- jobs
    def enqueue(self, kind: str, key: str, payload: dict[str, Any] | None = None,
                delay_s: float = 0.0, reopen_done: bool = False) -> int:
        now = self.now()
        with self.tx() as c:
            row = c.execute("SELECT job_id,state FROM jobs WHERE kind=? AND key=?", (kind, key)).fetchone()
            if row:
                if reopen_done and row["state"] in ("done", "failed"):
                    c.execute("UPDATE jobs SET state='pending', attempts=0, last_error=NULL, "
                              "next_attempt_at=?, updated=? WHERE job_id=?",
                              (iso(now + timedelta(seconds=delay_s)), iso(now), row["job_id"]))
                return row["job_id"]
            cur = c.execute("INSERT INTO jobs(kind,key,payload,state,next_attempt_at,created,updated) "
                            "VALUES(?,?,?,'pending',?,?,?)",
                            (kind, key, json.dumps(payload or {}), iso(now + timedelta(seconds=delay_s)),
                             iso(now), iso(now)))
            return int(cur.lastrowid)

    def claim_job(self, owner: str, kinds: tuple[str, ...] | None, lease_s: float) -> dict[str, Any] | None:
        now = self.now()
        with self.tx() as c:
            rows = c.execute(
                "SELECT * FROM jobs WHERE (state='pending' AND next_attempt_at<=?) "
                "OR (state='running' AND lease_expires<?)", (iso(now), iso(now))).fetchall()
            rows = [r for r in rows if kinds is None or r["kind"] in kinds]
            if not rows:
                return None
            rows.sort(key=lambda r: (JOB_PRIORITY.get(r["kind"], 99), r["next_attempt_at"] or "", r["job_id"]))
            r = rows[0]
            c.execute("UPDATE jobs SET state='running', lease_owner=?, lease_expires=?, "
                      "attempts=attempts+1, updated=? WHERE job_id=?",
                      (owner, iso(now + timedelta(seconds=lease_s)), iso(now), r["job_id"]))
            job = dict(c.execute("SELECT * FROM jobs WHERE job_id=?", (r["job_id"],)).fetchone())
        job["payload"] = json.loads(job["payload"] or "{}")
        return job

    def renew_lease(self, job_id: int, owner: str, lease_s: float) -> bool:
        now = self.now()
        n = self.run("UPDATE jobs SET lease_expires=? WHERE job_id=? AND lease_owner=? AND state='running'",
                     iso(now + timedelta(seconds=lease_s)), job_id, owner)
        return n == 1

    def finish_job(self, job_id: int, owner: str, state: str, *, error: str | None = None,
                   retry_in_s: float | None = None, count_attempt: bool = True,
                   blocked: bool = False) -> bool:
        """Fenced completion: only the current lease owner may finish a job."""
        now = self.now()
        nxt = iso(now + timedelta(seconds=retry_in_s)) if retry_in_s is not None else None
        with self.tx() as c:
            row = c.execute("SELECT attempts, blocked_count FROM jobs WHERE job_id=? AND lease_owner=? "
                            "AND state='running'", (job_id, owner)).fetchone()
            if row is None:
                return False
            attempts = row["attempts"] if count_attempt else max(0, row["attempts"] - 1)
            blocked_count = row["blocked_count"] + (1 if blocked else 0)
            c.execute("UPDATE jobs SET state=?, attempts=?, last_error=?, next_attempt_at=COALESCE(?,next_attempt_at),"
                      " lease_owner=NULL, lease_expires=NULL, blocked_count=?, updated=? WHERE job_id=?",
                      (state, attempts, error, nxt, blocked_count, iso(now), job_id))
            return True

    def recover_running_jobs(self) -> int:
        """Single-instance restart: any job still 'running' is orphaned."""
        return self.run("UPDATE jobs SET state='pending', lease_owner=NULL, lease_expires=NULL, "
                        "attempts=MAX(0, attempts-1) WHERE state='running'")

    def jobs(self, kind: str | None = None, state: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM jobs WHERE 1=1", []
        if kind:
            sql += " AND kind=?"; args.append(kind)
        if state:
            sql += " AND state=?"; args.append(state)
        return self.all(sql + " ORDER BY job_id", *args)

    def job(self, kind: str, key: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM jobs WHERE kind=? AND key=?", kind, key)

    # ------------------------------------------------------------- analyses
    def analysis(self, media_id: str, version: str) -> dict[str, Any] | None:
        r = self.one("SELECT * FROM analyses WHERE media_id=? AND version=?", media_id, version)
        if r:
            r["intervals"] = json.loads(r["intervals"] or "[]")
            r["settings"] = json.loads(r["settings"] or "{}")
        return r

    def put_analysis(self, media_id: str, version: str, intervals: list[tuple[float, float]],
                     duration: float, samples: int, elapsed_s: float, settings: dict[str, Any]) -> None:
        self.run("INSERT OR REPLACE INTO analyses(media_id,version,state,intervals,duration,samples,"
                 "elapsed_s,settings,completed_at) VALUES(?,?, 'complete',?,?,?,?,?,?)",
                 media_id, version, json.dumps([list(i) for i in intervals]), duration, samples,
                 elapsed_s, json.dumps(settings), iso(self.now()))

    # ------------------------------------------------------------ clip runs
    def clip_run(self, run_id: str) -> dict[str, Any] | None:
        r = self.one("SELECT * FROM clip_runs WHERE run_id=?", run_id)
        if r:
            r["plan"] = json.loads(r["plan"]) if r["plan"] else None
        return r

    def clip_runs_for_group(self, group_key: str) -> list[dict[str, Any]]:
        return self.all("SELECT * FROM clip_runs WHERE group_key=? ORDER BY created", group_key)

    def upsert_clip_run(self, run_id: str, **fields: Any) -> None:
        if "plan" in fields and fields["plan"] is not None:
            fields["plan"] = json.dumps(fields["plan"])
        existing = self.one("SELECT 1 FROM clip_runs WHERE run_id=?", run_id)
        if existing:
            cols = ", ".join(f"{k}=?" for k in fields)
            self.run(f"UPDATE clip_runs SET {cols} WHERE run_id=?", *fields.values(), run_id)
        else:
            fields.setdefault("created", iso(self.now()))
            cols = ",".join(["run_id", *fields])
            self.run(f"INSERT INTO clip_runs({cols}) VALUES({','.join('?' * (len(fields) + 1))})",
                     run_id, *fields.values())

    def clips_for_run(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.all("SELECT * FROM clips WHERE run_id=? ORDER BY idx", run_id)
        for r in rows:
            r["files"] = json.loads(r["files"] or "[]")
        return rows

    def put_clip(self, clip_id: str, run_id: str, idx: int, state: str, manifest_path: str | None,
                 files: list[str], start_s: float, end_s: float) -> None:
        self.run("INSERT OR REPLACE INTO clips(clip_id,run_id,idx,state,manifest_path,files,start_s,end_s,duration) "
                 "VALUES(?,?,?,?,?,?,?,?,?)", clip_id, run_id, idx, state, manifest_path,
                 json.dumps(files), start_s, end_s, end_s - start_s)

    def clip_totals(self) -> dict[str, Any]:
        r = self.one("SELECT COUNT(*) n, COALESCE(SUM(duration),0) d FROM clips WHERE state='complete'")
        return {"count": r["n"], "duration_s": r["d"]}  # type: ignore[index]

    # -------------------------------------------------------- delete intents
    def add_intent(self, media_id: str, camera_id: str, remote_path: str, gen: dict[str, Any]) -> int:
        now = iso(self.now())
        with self.tx() as c:
            cur = c.execute("INSERT INTO delete_intents(media_id,camera_id,remote_path,remote_gen,state,created,updated)"
                            " VALUES(?,?,?,?, 'intent', ?, ?)",
                            (media_id, camera_id, remote_path, json.dumps(gen), now, now))
            return int(cur.lastrowid)

    def update_intent(self, intent_id: int, state: str, detail: str | None = None) -> None:
        self.run("UPDATE delete_intents SET state=?, detail=COALESCE(?,detail), updated=? WHERE intent_id=?",
                 state, detail, iso(self.now()), intent_id)

    def intents(self, *states: str) -> list[dict[str, Any]]:
        sql = "SELECT * FROM delete_intents"
        args: tuple[Any, ...] = ()
        if states:
            sql += f" WHERE state IN ({','.join('?' * len(states))})"
            args = states
        rows = self.all(sql + " ORDER BY intent_id", *args)
        for r in rows:
            r["remote_gen"] = json.loads(r["remote_gen"])
        return rows

    # --------------------------------------------------------------- events
    def event(self, kind: str, *, level: str = "info", camera_id: str | None = None,
              media_id: str | None = None, job_id: int | None = None, attempt: int | None = None,
              reason: str | None = None, detail: str | None = None) -> None:
        log.log(logging.WARNING if level in ("warning", "error") else logging.INFO,
                "%s camera=%s media=%s job=%s attempt=%s reason=%s %s",
                kind, camera_id, media_id, job_id, attempt, reason, detail or "")
        self.run("INSERT INTO events(ts,level,kind,camera_id,media_id,job_id,attempt,reason,detail) "
                 "VALUES(?,?,?,?,?,?,?,?,?)", iso(self.now()), level, kind, camera_id, media_id, job_id,
                 attempt, reason, detail)

    def events(self, kind: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if kind:
            return self.all("SELECT * FROM events WHERE kind=? ORDER BY id DESC LIMIT ?", kind, limit)
        return self.all("SELECT * FROM events ORDER BY id DESC LIMIT ?", limit)

    # --------------------------------------------------------------- alerts
    def raise_alert(self, key: str, severity: str, message: str, camera_id: str | None = None) -> None:
        now = iso(self.now())
        self.run("INSERT INTO alerts(key,severity,camera_id,message,first_seen,last_seen,count) "
                 "VALUES(?,?,?,?,?,?,1) ON CONFLICT(key) DO UPDATE SET severity=excluded.severity,"
                 "message=excluded.message,last_seen=excluded.last_seen,"
                 "count=CASE WHEN resolved_at IS NULL THEN count+1 ELSE 1 END,"
                 "first_seen=CASE WHEN resolved_at IS NULL THEN first_seen ELSE excluded.first_seen END,"
                 "resolved_at=NULL", key, severity, camera_id, message, now, now)

    def resolve_alert(self, key: str) -> None:
        self.run("UPDATE alerts SET resolved_at=? WHERE key=? AND resolved_at IS NULL", iso(self.now()), key)

    def resolve_alerts_prefix(self, prefix: str) -> None:
        self.run("UPDATE alerts SET resolved_at=? WHERE key LIKE ? AND resolved_at IS NULL",
                 iso(self.now()), prefix + "%")

    def alerts(self, open_only: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM alerts" + (" WHERE resolved_at IS NULL" if open_only else "")
        return self.all(sql + " ORDER BY first_seen")

    # ------------------------------------------------------------- progress
    def set_progress(self, key: str, value: dict[str, Any]) -> None:
        self.run("INSERT INTO progress(key,value,updated) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                 "value=excluded.value, updated=excluded.updated", key, json.dumps(value), iso(self.now()))

    def progress(self, prefix: str = "") -> dict[str, dict[str, Any]]:
        rows = self.all("SELECT * FROM progress WHERE key LIKE ?", prefix + "%")
        return {r["key"]: json.loads(r["value"]) | {"updated": r["updated"]} for r in rows}

    def clear_progress(self, key: str) -> None:
        self.run("DELETE FROM progress WHERE key=?", key)
