# Feasibility assessment and capability matrix

Research checked 2026-11-18 against the documents below; **no physical camera was available**, so "documented" never
means "verified on your equipment". Sources:

* Open GoPro overview — <https://gopro.github.io/OpenGoPro/docs/> (USB supports power + control; a sleeping camera
  cannot be woken over USB)
* Official Python SDK API — <https://gopro.github.io/OpenGoPro/python_sdk/api.html> and the wired example
  <https://gopro.github.io/OpenGoPro/python_sdk/quickstart.html>
* HTTP specification — <https://gopro.github.io/OpenGoPro/http/>
* GoPro Labs USB power trigger — <https://gopro.github.io/labs/control/usb/>
* GoPro Labs commands — <https://gopro.github.io/labs/control/tech/>
* GoPro Labs walkthrough — <https://gopro.com/en/us/info/gopro-labs/walkthrough-and-features>

The adapter is pinned to `open-gopro==0.22.0`; `tests/test_acceptance.py::test_camera_adapter` verifies every SDK
signature used against the installed package. SDK presence of a method does not establish HERO11 firmware behaviour.

## Classification of the requested capabilities

| capability | class | notes |
|---|---|---|
| Wired USB control, shutter start/stop, status polling | **officially supported** (Open GoPro HTTP over USB) | HERO11 is an Open GoPro camera; physical power+data via your splitters is untested |
| Observe recording / SD / thermal state | **officially supported statuses; availability varies** | absent statuses stay *unknown*; a command timeout is never reported as overheating |
| Keep camera awake while powered and connected | **supported (keep-alive + USB control); behaviour over a full day unverified** | design avoids sleep (no scheduled sleep) |
| Wake a sleeping/unpowered camera over USB | **not possible** | reported as "wake required"; never claimed |
| Media list, per-file metadata, download over USB | **officially supported** | chunk naming `GXccNNNN.MP4`; no Range support assumed |
| Delete one file | **officially supported endpoint; chapter-group effect unverified** | adapter treats every chapter of a recording as one deletion scope |
| Delete all / format | exists in the API; **deliberately not implemented** | no code path |
| Camera clock read/set | **supported** | timezone semantics of file creation times unverified → uncertainty flag in manifests |
| Scheduling start/stop from the laptop | **software-implemented here** | tested with simulator and fake clock only |
| GoPro Labs scheduling / USB power trigger / Labs motion | **experimental, optional, not implemented** | firmware flashing and power cycling are out of scope; laptop analysis stays primary |
| Frame-accurate multi-camera sync | **not offered** | simultaneous shutter requests are not genlock; manifests carry capture-time estimates + uncertainty |
| Motion-based clip selection | **software heuristic, validated only on synthetic signals** | real-pottery accuracy unknown |

## Capability matrix (documented vs implemented vs physical proof)

Generated from `pottery.gopro_adapter.CAPABILITY_MATRIX` (`pottery capabilities` prints it as JSON).

| capability | documented support | adapter implementation | physical validation still needed | failure behaviour |
|---|---|---|---|---|
| discovery | USB cameras advertise `_gopro-web._tcp` via mDNS; address `172.2X.1YZ.51` from the serial digits | `mdns_discover()` + `resolve_serial()`; explicit serial/interface; ambiguity refused | mDNS on your OS/USB-ethernet interface; two cameras with equal last-3 serial digits clash | no match → `WakeRequired`; several matches → `AmbiguousIdentity`, no commands sent |
| wired control | `wired_usb_control` + HTTP over USB-ethernet | handshake performed without `WiredGoPro.open()` (which can block forever while encoding) | splitter + 30 ft cable keep data and power working together | timeouts → `CameraTimeout`/`CameraDisconnected`, bounded retries |
| readiness/status | statuses ENCODING(10), BUSY(8), OVERHEATING(6), SD_CARD_REMAINING(54), PRIMARY_STORAGE(33) | `status()`; absent statuses stay `None` | which statuses this firmware reports | unknown stays unknown |
| shutter start/stop | `gopro/camera/shutter/start|stop` | ack + caller confirms ENCODING by polling | recording really lands on the SD card while wired | ack without ENCODING → `start_unconfirmed`, backoff, escalation after the bound |
| keep-ready / keep-alive | `gopro/camera/keep_alive`; USB control keeps a powered camera awake | `keep_ready()` while connected and idle | stays awake for a full day on external power; behaviour after power loss | unreachable → `wake_required` alert |
| clock | `get_date_time` / `set_date_time` | `camera_time()` / `sync_clock()`; offset + uncertainty per session | clock domain of creation times | unknown offset → `capture.uncertain = true` |
| media list / metadata | `gopro/media/list`, `gopro/media/info` (size, gumi, creation time) | `list_media()` | chapter naming and sizes on your firmware | missing size → never certified or deleted |
| download | `GET videos/DCIM/<path>` | chunked, abortable stream; restart from zero | sustained throughput; behaviour with other clients | busy/encoding → `CameraNotReady`; interruption → partial discarded |
| delete (single file) | `gopro/media/delete/file?path=` | `delete()` calls only this; `delete_scope()` assumes all chapters may go | whether siblings are removed; response behaviour | unknown scope → refused; lost response → exact-identity reconciliation |
| delete all / format | exists | not implemented | n/a | no code path |
| Labs (power trigger, QR timed start, motion) | optional firmware | not implemented | firmware + power-topology tests | n/a |

## Design consequences of the sleep limitation

The system never schedules camera sleep, polls and keep-alives while idle between sessions, and treats an unreachable
camera as `offline / wake required` (alert text says USB cannot wake it). Reconnecting is never treated as powering the
camera on. Power interruptions therefore need a human (or a Labs-based or smart-plug topology that you must validate
yourself); the dashboard shows the failure and the software resumes recording automatically once the camera is
reachable again inside a scheduled window.

## SDK quirks the adapter works around

* `WiredGoPro.open()` waits without a timeout until the camera stops encoding, which would hang a restart in the middle
  of a recording; the adapter performs the same handshake itself and does its own readiness gating.
* The SDK's HTTP layer retries internally and swallows exceptions; every call therefore runs on a private asyncio loop
  with a hard timeout.
* `get_date_time` returns raw JSON in this SDK version; the adapter parses it.

## GoPro Labs

Labs firmware documents USB power-triggered capture, QR-code configuration and a motion trigger. They could reduce
unnecessary recording or restore recording after power loss, but they require installing non-default firmware and a
validated power topology. They are *researched alternatives*, not dependencies: scheduling, recovery and motion
analysis run on the laptop so that no footage is missed because of a camera-side heuristic.

## Unknowns that need the hardware

Splitter behaviour (simultaneous power and data), 30 ft cable signal integrity, USB-ethernet interface naming per OS,
thermal behaviour of 4K/5.3K on external power for 8 hours, chapter split size/timing, deletion semantics of chapters,
real throughput and the real-pottery accuracy of the motion detector. Each has a stage in
[`hardware-validation.md`](hardware-validation.md).
