# Architecture

One Python service, SQLite, bounded workers, a server-rendered dashboard. No broker, Redis, Kubernetes or frontend
build chain.

## Layout

```text
src/pottery/
  policy.py       merge_activity(), deletion_allowed()   pure production policies (no I/O)
  config.py       validated JSON config, atomic updates, last-valid-config retention
  camera.py       CameraAdapter protocol, RemoteFile + generation comparison, chapter naming, identity resolution
  gopro_adapter.py  real HERO11 adapter over the official Open GoPro SDK (WiredGoPro) + capability matrix
  simulator.py    SimDevice/SimBus/SimAdapter: same protocol, real media, fault knobs (never "hardware")
  schedule.py     desired recording state from (now, config, overrides)
  control.py      desired-state reconciliation, retries, escalation, sessions, manual commands
  store.py        SQLite: sessions, media identities, copies, jobs/leases, analyses, clip runs, intents, events, alerts
  ingest.py       settle + enumerate, download -> verify -> publish, verified backup
  media.py        ffprobe/ffmpeg wrappers (argv lists only), SHA-256, fsync/atomic publish
  motion.py       sampled low-resolution frame-difference analysis (raw activity intervals)
  clips.py        analysis jobs, planning through merge_activity, GOP-aware stream-copy extraction, manifests
  cleanup.py      fresh-evidence deletion executor, intent reconciliation, retention sweep
  service.py      job dispatch, leases, bounded retry, control + worker threads, dashboard snapshot
  web.py          FastAPI dashboard (loopback, CSRF/Origin/Host protection, accessible forms)
  cli.py          pottery <command>;  validate.py bounded one-camera check;  demo.py simulation harness
  synth.py        deterministic synthetic video;  faults.py  fault-injection hooks;  clock.py  injectable clocks
tests/            acceptance suite (real SDK boundary, SQLite, FFmpeg) + fake Open GoPro HTTP transport
docs/  deploy/  config.example.json  pyproject.toml  requirements-tested.txt
```

## Data flow

```text
schedule/manual override ──> Controller.reconcile (per camera, own lock, isolated failures)
   desired recording? ── observe status ── start only if observed idle ── poll until ENCODING observed ── open session
   desired idle?      ── stop ── poll until not encoding ── close session ── enqueue discover(session)

discover   wait until camera not encoding/busy AND two identical listings ── register identities ── enqueue download
download   disk reserve check ── fresh remote identity check ── stream to .part ── bytes == camera size
           ── ffprobe ── full decode (any decoder complaint rejects) ── SHA-256 ── fsync ── atomic rename ── DB commit
backup     re-hash original ── copy to separate root ── read-back verify ── distinctness check ── DB commit
analyze    sampled frames from the ORIGINAL ── raw intervals stored (versioned by settings hash)
clips      when every chapter of the recording is analysed: continuity groups ── merge_activity ── per-chapter parts
           ── ffmpeg -c copy from the preceding keyframe ── probe + decode + coverage check ── atomic publish
           ── manifest ── DB commit ── run complete
cleanup    (only if enabled) fresh evidence ── deletion_allowed() ── durable intent ── delete_file ── list ── reconcile
retention  extend deadlines if config grew; purge a redundant backup after its deadline only if the original re-verifies
```

The control thread never waits for processing; workers never hold a camera lock during CPU work. A running transfer
is aborted on request when its camera must record (the job is deferred, not failed) and restarts from zero later —
no HTTP Range support is assumed.

## State and recovery model

* **Identity** – `media_id = hash(camera, remote path, size, created, gumi)`. A listing for a known path is compared by
  generation evidence: `same`, `new` (different size/time ⇒ filename reuse ⇒ new identity) or `ambiguous` (evidence
  missing ⇒ **quarantined**: never downloaded over, never deleted).
* **Jobs** – `UNIQUE(kind,key)`; claimed by an atomic `UPDATE` with a lease token; completion is fenced by the token
  (a zombie cannot finish a job another worker took). Orphans return to `pending` on start. Retries use persisted
  `next_attempt_at` with exponential backoff, bounded by `retry.max_attempts`, then `failed` + alert; resource
  pauses (disk) do not consume attempts.
* **Atomicity** – every publish is `.part` → fsync → `os.replace` → fsync(dir). There is no cross-resource
  transaction: after a crash the DB is *not* trusted over the filesystem; published-but-uncommitted files are
  revalidated (probe + decode + hash) and adopted, never re-transferred or duplicated.
* **Fault injection** – `faults.check("point")` calls inside production code (`download.mid_write`,
  `download.after_publish`, `analysis.midpoint`, `clips.after_publish`, `delete.after_intent`, `delete.after_send`, …)
  let tests crash the real code at the dangerous moments (`SimulatedCrash` derives from `BaseException`).

## Milestones (implemented in this order; hardware gates stay manual)

| | scope | exit evidence |
|---|---|---|
| A | packaging, config, store, simulator, real one-camera discover → record → download | `test_camera_adapter`, `test_packaging`, `validate-camera --simulate` |
| B | restart-safe ingest and footage protection | `test_ingest`, `test_corrupt_media`, `test_chapter_identity`, `test_crash_recovery` |
| C | motion analysis and clip output | `test_motion_signals`, `test_extraction` |
| D | schedule and three-camera orchestration | `test_schedule`, `test_camera_faults`, `test_camera_identity`, `test_pipeline`, `test_resource_failures` |
| E | dashboard, cleanup safeguards, deployment | `test_dashboard`, `test_local_safety`, `test_cleanup`, `test_deletion_retry`, `test_retention` |

Hardware progression (one camera → splitter/long cable → soak → resilience → three cameras → optional sacrificial
deletion) is a separate, manual gate: [`hardware-validation.md`](hardware-validation.md).

## Scheduling rules

State, not edge triggers: `desired = f(now, config, overrides)`. Windows are `[start, end)` anchored on the start day
(`end <= start` ⇒ ends next day). Membership uses **local wall-clock time**: a window whose start does not exist
(spring-forward gap) is skipped that day and never fires late; in a repeated fall-back hour the window is one
continuous membership, so the session (keyed by window start) is not duplicated. Manual start/stop overrides last until
the next scheduled boundary or an explicit reset and work with automatic recording disabled. A manual start outside any
window therefore ends at the next window boundary.

## Known limits

Not claimed: USB wake of a sleeping camera, frame-accurate multi-camera sync (capture-time estimates carry an
explicit uncertainty), semantic pottery recognition, a validated full-workday 4K run, accuracy on real footage.
