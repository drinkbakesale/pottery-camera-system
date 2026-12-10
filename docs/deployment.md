# Deployment and operations

**No operating system is claimed field-tested by these templates.** The core is portable; the templates are starting
points to adapt and verify on your machine (Stage 4 of [`hardware-validation.md`](hardware-validation.md) includes the
reboot tests).

## 1. Install (tested dependency set)

```bash
# FFmpeg + ffprobe must be on PATH
brew install ffmpeg            # macOS      |  sudo apt install ffmpeg   # Debian/Ubuntu  |  winget install ffmpeg   # Windows
python3.11 -m venv /opt/pottery/venv       # Windows: py -3.11 -m venv C:\pottery\venv
/opt/pottery/venv/bin/pip install /path/to/this/repo        # or: pip install -e ".[test]" for development
/opt/pottery/venv/bin/pip install -r requirements-tested.txt   # optional: reproduce the exact tested versions
/opt/pottery/venv/bin/pottery preflight
```

Python 3.11+ is required. Nothing needs network access at run time. Offline test run:
`python -m pytest -q tests/test_acceptance.py` (needs the `test` extra: pytest + httpx).

Put the **backup root on a different physical volume** than the ingest root. The dashboard warns when both are on the
same volume; a same-disk backup does not protect against disk failure.

## 2. Configuration reference (`config.json`, validated as a whole)

Invalid edits (dashboard or hand-edit) are rejected or ignored and the previous valid config stays in force. Relative
paths resolve against the config file's folder. Unknown keys are errors.

| key | meaning |
|---|---|
| `timezone` | IANA studio timezone; all schedule windows are local wall time |
| `automatic_recording` | schedule on/off (manual controls always work) |
| `cameras[]` | up to 3: `id` (stable slug), `name` (display + folder name, sanitised), **`serial`** (use the full serial; a suffix is accepted only if unique), `interface` (optional USB address), `enabled`, `sensitivity` (1–10, higher = subtler/smaller motion), `roi` `[x0,y0,x1,y1]` fractions |
| `schedule.mon…sun[]` | `{"start":"HH:MM","end":"HH:MM"}`; `end <= start` ⇒ overnight; no overlaps |
| `motion` | `sample_fps` (2.0), `analysis_width` (320), `blur_kernel`, `min_on_samples`, `hold_samples` (hysteresis) |
| `clips` | `pre_s` 10, `post_s` 20, `merge_gap_s` 5, `minimum_s` 1, `mode` `copy` (lossless) or `reencode` (explicit), `chapter_gap_tolerance_s` |
| `paths` | `state_dir`, `ingest_root`, `backup_root`, `clips_root` (distinct, non-nested) |
| `retry` | `max_attempts`, `base_s`, `max_s` — persisted exponential backoff, then escalation |
| `control` | polling/confirmation counts, `keep_ready_interval_s`, `tick_interval_s`, `max_premature_stops`, `telemetry_stale_s`, `sync_camera_clock` (default false), tool names, `lease_s`; `decode_check` must stay `full` |
| `reserve_free_gb` | free space that must remain; below it transfers/extraction pause (nothing is purged) |
| `retention_days` | both local copies are protected this long; afterwards only the redundant backup may be purged |
| `cleanup_enabled` | **default false**; automatic camera deletion, only after hardware validation |

The dashboard edits schedule, timezone, automatic recording, camera names/enable/sensitivity/ROI, minimum duration,
padding, merge gap, sample rate, retention, reserve and the cleanup switch. Paths and retry/control tuning are
intentionally edited in the file (shown read-only on the page).

## 3. Run, stop, retry, recover, back up

```bash
pottery serve --config /opt/pottery/config/config.json      # service + dashboard on 127.0.0.1:8765 (Ctrl-C / SIGTERM to stop)
pottery status --config ...                                  # JSON snapshot
pottery process --config ... --wait 600                      # offline: run pending jobs (service stopped)
pottery retry --config ... --all                             # failed jobs -> pending after fixing the cause
pottery backup-db --config ... /backups/pottery-$(date +%F).sqlite   # consistent online SQLite copy
```

* Stopping the service does **not** stop cameras that are recording; they keep writing to their SD cards. After a
  restart inside a window the service reconciles (observes, never blindly toggles). To stop cameras use the dashboard
  *Stop all* before shutting down.
* After a crash or reboot jobs resume automatically; partial `.part` files are discarded and transfers restart from
  zero; published-but-uncommitted files are revalidated and adopted.
* Disk full: an alert `disk:<job>` appears, jobs pause with backoff; free space (or move data) and they resume. The
  system never deletes originals to make room.
* A failed job after the retry bound shows as an error alert; read `state/logs/pottery.log`, fix the cause, run
  `pottery retry`.
* Back up `state/pottery.sqlite` (use `backup-db`, not a raw copy of a live WAL database) and the `backup_root`.
* The dashboard binds `127.0.0.1` only; `--allow-non-loopback` exists but there is **no authentication**, so do not
  expose it without a separate authenticated reverse-proxy design.

## 4. Start at boot / restart on failure

Install the pottery virtualenv under `/opt/pottery/venv` (macOS/Linux) or `C:\pottery\venv` (Windows), the config at
the path in the template, and create the log directory.

### macOS (launchd) — `deploy/launchd/com.pottery.studio.plist`

Executable `/opt/pottery/venv/bin/pottery`, config `/opt/pottery/config/config.json`, logs
`/opt/pottery/state/logs/launchd.out.log` and `/opt/pottery/state/logs/launchd.err.log`; `RunAtLoad` + `KeepAlive`
restart it after crashes and at login/boot, `ThrottleInterval` 30 s prevents tight crash loops.

```bash
sudo mkdir -p /opt/pottery/state/logs /opt/pottery/config
sudo cp deploy/launchd/com.pottery.studio.plist /Library/LaunchDaemons/   # or ~/Library/LaunchAgents for a login session
sudo launchctl bootstrap system /Library/LaunchDaemons/com.pottery.studio.plist
sudo launchctl print system/com.pottery.studio | head
```

(A LaunchAgent in the logged-in user session is usually simpler for USB-network access; adjust the path.)

### Linux (systemd) — `deploy/systemd/pottery.service`

Executable `/opt/pottery/venv/bin/pottery`, config `/etc/pottery/config.json`, log `/var/log/pottery/service.log`,
`Restart=on-failure` with `RestartSec=30`, `WantedBy=multi-user.target`.

```bash
sudo useradd --system --home /var/lib/pottery --create-home pottery
sudo install -d -o pottery -g pottery /var/log/pottery /etc/pottery
sudo cp config.json /etc/pottery/config.json && sudo cp deploy/systemd/pottery.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now pottery
journalctl -u pottery -f
```

### Windows (Task Scheduler) — `deploy/windows/pottery-task.xml`

Command `C:\pottery\venv\Scripts\pottery.exe`, arguments `serve --config C:\pottery\config\config.json`, boot trigger,
`RestartOnFailure` every minute, `MultipleInstancesPolicy IgnoreNew`.

```powershell
Register-ScheduledTask -TaskName "PotteryStudio" -Xml (Get-Content -Raw deploy\windows\pottery-task.xml)
Start-ScheduledTask -TaskName "PotteryStudio"
```

## 5. Troubleshooting quick reference

| symptom | meaning / action |
|---|---|
| camera "offline", alert mentions *cannot wake* | camera asleep/unpowered/unplugged; USB cannot wake it; wake it, check cable/power |
| `start_unconfirmed` | shutter acknowledged but camera never reported encoding; check SD card, mode, thermal; auto-recovery stops after `retry.max_attempts` |
| "ambiguous identity" | selector matches several cameras or the camera reports another serial; configure full serials |
| media `quarantined` | same file name came back with unverifiable generation evidence; nothing was overwritten or deleted; inspect on the camera |
| media `unverifiable` | camera did not report a size; never certified, never deleted |
| clip run `complete` with 0 clips | valid "no activity detected"; the camera files are held (not auto-deleted) |
