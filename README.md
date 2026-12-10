# Pottery studio recording system

Unattended, wired, three-camera GoPro HERO11 recording for a pottery studio:

1. cameras start/stop on a weekday schedule over USB (Open GoPro API),
2. after the session every chapter is downloaded, **verified** (byte count + ffprobe + full decode + SHA-256),
   copied to a second, separate backup location and only then analysed,
3. low-resolution motion analysis finds the periods with activity, `merge_activity` pads (10 s before / 20 s after)
   and merges them, and FFmpeg cuts **lossless stream-copy clips** from the original files,
4. optionally (off by default) the verified camera files are deleted one at a time so the SD cards are ready for
   tomorrow,
5. a small local dashboard shows status, progress and errors and edits all settings.

> **Status, stated plainly.** The software is complete and tested against a simulated camera, the real Open GoPro SDK
> with a faked HTTP transport, and real FFmpeg on generated video. **No physical camera has been used.** USB power+data
> through your splitters and 30 ft cables, firmware behaviour, thermal limits, throughput and the accuracy of the
> motion detector on real pottery are **unverified** until you run the checklist in
> [`docs/hardware-validation.md`](docs/hardware-validation.md). Simulator results are never hardware validation, and the
> tools label them so.

## Install on your computer

How it works, so there are no surprises: the cameras are **not** triggered by motion. They record continuously during
the scheduled hours, and afterwards the computer finds the parts with movement and cuts those into clips.

Internet is needed only for installing. Pick your system.

**Mac** (open *Terminal*; if `brew` is not found, install it first from <https://brew.sh>):

```bash
brew install git python@3.11 ffmpeg
git clone https://github.com/drinkbakesale/pottery-camera-system.git
cd pottery-camera-system
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[test]"
```

**Windows** (open *PowerShell*; this has **not been tried on Windows yet**):

```powershell
winget install Git.Git Python.Python.3.11 Gyan.FFmpeg
# close PowerShell, open it again, then:
git clone https://github.com/drinkbakesale/pottery-camera-system.git
cd pottery-camera-system
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1      # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -e ".[test]"
```

**Check that it works** (no camera needed):

```bash
pottery preflight                  # should list ffmpeg, ffprobe and open_gopro
pottery demo --cameras 3           # simulated recording day; ends with a list of clip files
```

Every time you open a new terminal, go back into the `pottery-camera-system` folder and run the "activate" line again
before using `pottery`. To get later updates: `git pull`.

Developers: `python -m pytest -q tests/test_acceptance.py` runs the offline test suite (a few minutes).

`requirements-tested.txt` lists every package version the suite was run with
(`pip install -r requirements-tested.txt` reproduces that environment).

## Rolling out on real hardware (one camera first)

Plug one camera into the computer by USB and turn it on. In `config.json`, set `timezone` (for example
`America/Denver`), your recording hours under `schedule`, and each camera's `serial`.

```bash
pottery init-config config.json            # then edit it; or copy config.example.json
pottery discover                           # which cameras answer mDNS over USB (put serials into config.json)
pottery validate-camera --serial <SERIAL> --seconds 30 --out-dir validation   # bounded, never deletes
pottery check-config config.json
pottery serve --config config.json         # service + dashboard on http://127.0.0.1:8765/
```

Do **not** enable three cameras, long soaks or `cleanup_enabled` until the stages in
[`docs/hardware-validation.md`](docs/hardware-validation.md) have passed on your equipment.

## Commands

| command | purpose |
|---|---|
| `pottery preflight` | verify FFmpeg/ffprobe/SDK; explicit error if a tool is missing |
| `pottery discover [--simulate]` | list USB cameras found via mDNS |
| `pottery validate-camera [--simulate]` | bounded one-camera discover → record → stop → settle → download → verify; JSON report distinguishing `simulator_*`, `hardware_pass`, `hardware_fail`, `hardware_not_run` |
| `pottery serve --config C` | run control loop, workers and the loopback-only dashboard |
| `pottery process --config C [--wait S]` | offline processing / retry of pending jobs |
| `pottery retry --config C --all` | reset failed jobs to pending |
| `pottery status --config C` | dashboard snapshot as JSON |
| `pottery backup-db --config C DEST` | consistent online copy of the SQLite state |
| `pottery capabilities` | the capability matrix (documented vs implemented vs physically unverified) |
| `pottery demo [--cameras N]` | accelerated simulation of a recording day |

## Output layout

```text
Pottery Content/2026-11-18/Camera 1 - Wheel/Clip_001.mp4        # copy-mode clips, importable in Resolve/Premiere/CapCut
Pottery Content/2026-11-18/Camera 1 - Wheel/_manifests/Clip_001.json   # sources, hashes, ranges, capture-time estimate
ingest/2026-11-18/Camera 1 - Wheel/<session>/GX010001.MP4       # verified originals
backup/2026-11-18/Camera 1 - Wheel/<session>/GX010001.MP4       # separately verified backup (use ANOTHER volume)
state/pottery.sqlite, state/logs/pottery.log                    # durable job state and rotating logs
```

A clip that crosses a chapter boundary is one logical clip stored as `Clip_003_p1.mp4`, `Clip_003_p2.mp4` linked by
`Clip_003.json`. Copy-mode cuts start on the preceding keyframe, so clips contain a little extra footage; the manifest
reports the surplus. Exact cuts need the explicit `clips.mode = "reencode"` option.

## Safety rules the code enforces

* Nothing is deleted from a camera unless **fresh** checks pass: both local copies re-hashed and distinct (no
  alias/symlink/hardlink), clips present and decodable, exact remote identity matches, camera idle, every affected
  chapter qualifies. Zero-activity recordings are held. Cleanup defaults to **off**.
* There is no delete-all or format code path. Camera deletion is single-file, preceded by a durable intent, and lost
  responses are settled by exact-identity listing, never by re-sending blindly.
* At least one verified original is kept indefinitely; only a redundant backup can be purged after retention, and only
  if the surviving original re-verifies.
* Disk shortage pauses work and raises an alert; nothing is purged to make room.
* The dashboard is loopback-only, rejects untrusted `Host`/`Origin`, requires a CSRF token, and emits no CORS headers.

## Documentation

* [`docs/architecture.md`](docs/architecture.md) – layout, data flow, milestones, job/state model
* [`docs/feasibility.md`](docs/feasibility.md) – what is documented, implemented and physically unverified; sources
* [`docs/hardware-validation.md`](docs/hardware-validation.md) – exact hardware-in-the-loop commands and checklist
* [`docs/deployment.md`](docs/deployment.md) – install, configuration reference, launchd/systemd/Task Scheduler, runbook
* [`docs/sizing-and-optimization.md`](docs/sizing-and-optimization.md) – storage/transfer/processing estimates, recording settings
* [`docs/motion-evaluation.md`](docs/motion-evaluation.md) – synthetic detector evaluation and the field-evaluation protocol
