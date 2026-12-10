# Hardware validation runbook

**Status: NOT EXECUTED.** Nothing in this file has been run against a physical camera. The software ships with the
tools below; the stages are deployment checks for you. Stop at the first failed or unknown stage, keep all media, and
do not proceed to the next stage. No stage may be marked passed on the strength of a simulator run.

All commands assume the virtualenv is active and your config is `config.json` (see
[`deployment.md`](deployment.md)). Reports are JSON; the `mode` field says `simulator` or `hardware`, and only
`"result": "hardware_pass"` with `"hardware_validated": true` counts. `hardware_not_run` means no camera was reachable
and is never a pass.

## Stage 1 – one camera, direct USB, no splitter

```bash
pottery preflight
pottery discover --timeout 10                       # note serial, interface address, expected_usb_ip
pottery validate-camera --serial <SERIAL> --seconds 30 --out-dir validation/stage1 \
        --report validation/stage1/report.json
```

Pass criteria in the report: `stages.identity` (serial, model HERO11, firmware recorded), `baseline` (camera idle,
existing SD files listed), `start_confirmed`, `recording_observed` (every 5 s sample reports encoding),
`stop_confirmed`, `listing_settled`, `new_media_found`, `download_verified` (bytes equal the camera-reported size,
ffprobe + full decode clean, SHA-256 recorded, `throughput_MBps`), `existing_media_unchanged`, `deletions_issued = 0`.
The command never deletes anything and never modifies files that were already on the card.

## Stage 2 – through the purchased splitter, full cable run, external power

Repeat Stage 1 with the splitter and the longest cable, camera on its external supply, battery out if the camera allows.
Additionally record: whether the camera charges/stays powered during the run, USB re-enumeration events, and
`discover` before/after. Pass = Stage 1 criteria still hold *and* the camera stayed powered.

## Stage 3 – chapters, workday soak, heat and throughput

1. Choose the recording preset (see [`sizing-and-optimization.md`](sizing-and-optimization.md)); start with 4K30.
2. `pottery serve --config config.json` with one camera and an 8-hour window; leave the dashboard open on
   `http://127.0.0.1:8765/`.
3. Every hour note: dashboard Observed state, SD free space, temperature (or `unknown`), and copy
   `pottery status --config config.json > validation/stage3/status-<hour>.json`.
4. After the window: confirm chapter continuity (`Clip_*.json` → `continuity_group`, group manifest `breaks` empty),
   that all chapters were verified, and read `download:` rates in the log (`state/logs/pottery.log`) for measured
   throughput per USB bus. Analysis time is in `analysis_complete` events (`pottery.log`, events table).
5. Pass = no premature stop, no thermal alert, every chapter verified, throughput measured and recorded.

## Stage 4 – disturbance and recovery

Each test: run `pottery serve`, perform the action, record what the dashboard and `state/logs/pottery.log` showed.

| action | expected software behaviour |
|---|---|
| unplug the USB data cable for 60 s mid-recording, replug | camera keeps recording on its SD card; dashboard shows offline then recovers; no duplicate session |
| unplug during a download | `.part` discarded, job retried from zero, no partial published |
| kill the process (`kill -9`) mid-session, restart | recording continues on the camera; on restart the session is reconciled, pending jobs resume |
| reboot the computer inside the window | service starts at boot (launchd/systemd/Task Scheduler), reconciles to *recording* |
| reboot after the window | no replay of the window |
| cut camera power, restore power | camera may stay off → dashboard says wake required; document what actually happens on your firmware |

## Stage 5 – sleep / wake / power-return behaviour

Disable auto-power-off in the camera, record the camera's behaviour after (a) leaving it idle overnight on external
power, (b) power loss and return. The software does **not** claim USB wake; record the observed result and decide
whether a Labs power-trigger or smart-plug arrangement is needed (optional, not implemented).

## Stage 6 – second and third camera, isolation and load

Add cameras one at a time with their **full serials** in the config (never enumeration order). Verify: each dashboard
row maps to the right physical camera (cover a lens and watch the clip), identical filenames on all cards do not
collide (`ingest/<date>/<camera>/<session>/`), start-all with one camera unplugged still records the other two,
simultaneous download time per camera is measured, thermal behaviour with all three recording.
Cameras whose serials share the last three digits would share a USB-ethernet address; use distinct ones.

## Stage 7 (optional, destructive) – deletion on sacrificial media only

Only after Stages 1–6, with a *spare SD card or a dedicated test recording you do not need*, never your real
footage:

1. Record a 2-minute test (multiple chapters if possible: record at high bitrate until it chapters).
2. Run `pottery serve` with `cleanup_enabled: false`, let ingest + backup + clips complete (check
   `deleted_from_camera` is 0 and both copies exist).
3. Set `"cleanup_enabled": true` (dashboard Storage form or config). Watch events `cleanup_denied` /
   `camera_file_deleted`.
4. Record what the camera did to sibling chapters of the deleted file. If deleting one chapter removed others, the
   current conservative group-scope rule (all chapters must be verified first) is correct; if not, document it.
5. Leave cleanup **off** for the studio until this has been observed.

## Report template

```text
Stage / date / operator
Camera serial, firmware, interface, USB hub/splitter model, cable length
Preset (resolution, fps, lens, bitrate, stabilisation), room lighting frequency
Result: hardware_pass | hardware_fail | hardware_not_run
Observed throughput (MB/s per camera, per bus), temperature notes, chapters (count/size/duration)
Surprises / deviations from docs
```
