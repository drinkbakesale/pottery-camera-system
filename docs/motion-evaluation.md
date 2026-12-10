# Motion detector evaluation

## What was measured — and what was not

Only **generated signals**. There is no labelled real footage, so real-pottery recall, false-positive rate and the
storage reduction on real days are **unknown**. These numbers characterise the algorithm on controlled inputs; they do
not predict accuracy on hands, clay, glaze, shadows, a spinning wheel or studio lighting. The detector is a motion
heuristic, not pottery recognition, and no learned model is included.

## Protocol (reproduce with `python -m pytest -q -s tests/test_acceptance.py -k motion_signals`)

Four deterministic 640×360, 10 fps, 60 s H.264 clips with a textured static background:

| clip | content |
|---|---|
| positive | 24×24 high-contrast patch inside the ROI moving 4 px every 0.5 s during [20, 40) only |
| static | nothing moves |
| noise | seeded (1234) independent uniform per-pixel noise ±2 on every frame |
| brightness ramp | spatially uniform brightness 80 → 120 → 80 (additive ramp) |

Scoring uses the **raw, unpadded** activity intervals from `analyze_video` (before `merge_activity`), in 1-second bins; a
bin is "detected" when ≥ 0.5 s of raw interval overlaps it. Settings were fixed once for the corpus and not tuned
per clip: sensitivity 5 (pixel threshold 18 gray levels), analysis width 320, 2 samples/s, 5×5 Gaussian blur, full
frame, enter after 2 and leave after 2 samples.

## Results (this build, counts with denominators)

| clip | active bins detected | inactive bins flagged | acceptance bound |
|---|---|---|---|
| positive | 20 / 20 | 0 / 40 | ≥ 18/20 and ≤ 2/40 |
| static | – | 0 / 60 | ≤ 3/60 |
| noise (seed 1234) | – | 0 / 60 | ≤ 3/60 |
| brightness ramp | – | 0 / 60 | ≤ 3/60 |

Positive raw interval: `[20.0, 39.5]` s. Also verified: a patch moving only outside the ROI contributes no activity;
a 50-gray-level-contrast movement is rejected at sensitivity 3 (pixel threshold 23.2) and accepted at sensitivity 8
(10.2); analysis is deterministic; truncated/empty/unreadable video raises `AnalysisError` rather than returning "no
activity".

## Method and known weaknesses

Frame differencing of consecutive low-resolution samples with global-luminance compensation (median of the difference
subtracted), connected-component area filtering, and temporal hysteresis. Sensitivity (1–10) lowers both the pixel
threshold and the minimum component area. Expect false positives from the spinning wheel, passers-by and shadows, and
misses of very small/slow or low-contrast motion. Because the sampling interval is 0.5 s, boundaries are accurate to
about ±0.5–1 s, which the 10 s/20 s padding absorbs.

## Field-evaluation protocol (to do on real footage before trusting storage savings or enabling cleanup)

1. Record sessions on all cameras covering every activity type (throwing, trimming, glazing, moving pieces, walking
   past, wheel idle, empty room) and lighting condition.
2. Label **held-out** sessions by hand in 1-second bins (active / inactive). Tune settings on *different* sessions.
3. Per camera report: active-second recall, inactive-second false-positive rate, retained-duration ratio
   (clip seconds ÷ recorded seconds), each with numerators and denominators.
4. Review every missed event and the longest retained gaps before enabling destructive cleanup.
5. No LLM or model agreement counts as accuracy evidence.
