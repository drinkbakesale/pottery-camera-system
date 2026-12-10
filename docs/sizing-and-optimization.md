# Sizing, throughput and optimisation

Everything below is a **formula or an illustrative assumption, not a measurement**. Measure on your equipment
(commands at the end) before relying on any number.

## Storage

```text
decimal GB per day = cameras × hours × bitrate_Mbps × 0.45        (1 Mb/s for 1 h = 0.45 GB)
```

| scenario (8 h, illustrative 60–120 Mb/s) | per camera | 3 cameras |
|---|---|---|
| raw video per day | 216 – 432 GB | 648 – 1296 GB |
| SD card needed per camera (raw + ≥ 20 % headroom for filesystem/overhead) | ≥ 260 – 520 GB | |
| ingest + backup, retained R days (`2 × R × daily_raw`) | | R = 14: 18.1 – 36.3 TB |

Add: clips (retained fraction `f` × daily raw in copy mode, plus GOP padding — `f = 25 %` is a *scenario*, not a
prediction; while both originals are retained, clips are extra disk use), staging for in-flight downloads, and
`reserve_free_gb`. Check GoPro's documented maximum supported card capacity for the HERO11 before buying cards; do not
assume 512 GB+ works.

Practical ways to cut storage without hurting quality (in order of safety):

1. Shorter or split recording windows, and fewer cameras recording at once when two angles are redundant.
2. Lower bitrate/resolution that still crops well to 9:16 (4K30 instead of 5.3K60). Compare 5.3K only after thermal
   and storage trials.
3. Shorter `retention_days`; keep the backup on a cheaper large disk. The system always keeps one verified original
   indefinitely unless you remove it yourself, so plan to export or archive originals.
4. Stream-copy clips cost no quality; avoid `clips.mode = "reencode"` unless you need frame-exact cuts.

## Transfer time (serial aggregate download)

```text
hours = total_GB × 1000 / (MB_per_s × 3600)
```

648 GB at an *assumed* 30 MB/s ≈ 6 h; 1296 GB ≈ 12 h; at an *assumed* 90 MB/s 2 – 4 h. USB-over-Ethernet on a
HERO11 may be slower or faster; downloads run per camera one at a time and are interrupted when a camera must
record. Real bytes/time per camera are logged (`download:<id>` progress, `throughput_MBps` in the validation report).

## Motion-analysis time

Three eight-hour videos sampled at 2 fps are 172 800 analysed samples (`3 × 8 × 3600 × 2`). Time ≈ samples /
analysis throughput **plus decode/I/O overhead**: sampling does not make decoding of inter-frame codecs cheap, because
the decoder must still decode intervening frames. Expose and measure `elapsed_s` per file (`analysis_complete`
events). Levers, in order: reduce recording hours, lower `sample_fps`, set a region of interest, lower
`analysis_width`, run two CPU workers (`pottery serve --cpu-workers 2`). Do not add models or infrastructure before
measuring.

## Recording-mode advice (verify each on your firmware before trusting it)

* **Vertical cropping:** start with a 4K mode on the HERO11's wider-sensor aspect (8:7/4:3 modes if available) and
  frame loosely; a 9:16 crop of a 16:9 4K frame is ~1215 px wide, a crop of an 8:7/4:3 frame keeps more pixels.
  Confirm which presets your unit exposes (Open GoPro `get_preset_status`).
* **Heat:** begin with 4K/30 fps, external power, fixed mount, stabilisation off for static mounts, screen/GPS/Wi-Fi
  off where possible; compare 5.3K only after the Stage-3 soak shows temperatures and no premature stops.
* **Flicker:** match the anti-flicker/lighting setting to your mains frequency (50/60 Hz) to avoid banding and
  motion false positives.
* **Colour:** use a flat/"natural" profile only if you will grade; otherwise a standard colour profile is easier to edit.
* **Keep the camera awake** with auto power-off disabled while on USB power; USB cannot wake it.

## Complexity reduction

One process, one SQLite file, no cloud. Prefer shortening recording windows and tuning ROI/sensitivity over adding
infrastructure. Store clips and originals on separate volumes from the OS disk when possible.

## Measurement commands

```bash
pottery validate-camera --serial <SERIAL> --seconds 60 --out-dir validation   # throughput_MBps, bytes, bitrate per file
ffprobe -v error -show_entries format=duration,bit_rate,size -of default=nw=1 ingest/.../GX010001.MP4
df -h /path/to/ingest /path/to/backup /path/to/clips                          # free space per volume
sqlite3 state/pottery.sqlite "select detail from events where kind='analysis_complete' order by id desc limit 20"
sqlite3 state/pottery.sqlite "select count(*), sum(duration) from clips"      # useful clips and total seconds
```

The *reduction ratio* (useful seconds ÷ recorded seconds) on real footage is unknown until you measure it with the
dashboard's clip totals against the recorded duration.
