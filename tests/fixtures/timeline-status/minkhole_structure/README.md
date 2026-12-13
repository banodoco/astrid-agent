# Minkhole structure fixture (TS-19 phase 1)

A self-contained stand-in for the Minkhole cut
(`minkhole-cut.astrid`, astrid-marketing main
`projects/into-the-minkhole/v18-real-assets/minkhole-cut.astrid`).
The 66 MB archive and its real media are never committed or read at
test time. Instead:

- `structure.json` — derived from the cut's `timeline.json`: the 17
  shots with their placement occurrence ids, starts and durations,
  plus one occurrence row per take (20), non-null plan input (69) and
  previs registry asset (5), each with object id, lane, timing,
  duration and status. Eight plan inputs with a null media reference
  have no object id and are listed under `skipped_null_inputs`.
- `build_fixture.py` — generates deterministic placeholder media
  (ffmpeg, bitexact flags, fixed 640x360/24fps libx264, object id drawn
  as visible text, same duration as the cut object) and a flat
  `timeline.json` into a temp directory, then exports the Output-only
  projection into `export.mp4` (stream copy) and writes
  `export.framemd5.txt`. The export follows the projection at every
  absolute frame index (1269 frames at 24 fps): output segments keep
  their authored positions and the two ranges no output clip covers
  (planned shots s05 and s14) are black segments.

## Ruled mapping (authored choice, Lead #2696)

The approved take -> status `output`; any other take -> `draft`; plan
inputs -> `guide`; previs -> `previs`. Within a shot, the approved
take is the last take in the plan takes list. Takes sit on lane V1,
inputs and previs on lane V2. A ranged input uses its range length; a
still with no range and every take use the placement occurrence's
`duration_ms`; previs uses its registry duration.

## Counts

17 shots / 17 placements; 94 occurrences: output 13, draft 7, guide
69, previs 5; 66 distinct objects (54 missing from the cut archive,
7 present inputs, 5 previs), 9 distinct output objects.

## Colour range (authored choice)

Placeholders are encoded and tagged bt709 limited range by default
(tv: scale in/out tv, setparams limited, `-color_range tv`), because
real creator media is limited range. `--range pc` keeps the full-range
variant reproducible; both ranges are deterministic (identical bytes
across two builds). The black gap segments carry the same range as
the placeholders, so the stream-copy export stays one coherent stream.

The pc default was a phase-4 experiment, not the real-media shape:
phase 3 measured, against an ffmpeg decode of the export at the repo
viewing-parity bound (≤0.1% pixels with channel error >2/255), tv
media at 6/21 samples within bound (PSNR 35.63–49.87 dB) and pc media
at 21/21 (PSNR 45.99–68.34 dB, max error ≤2, 0 pixels >2/255), because
Chrome/libyuv and ffmpeg/swscale expand limited-range YUV
differently. Phase 4 therefore adopted pc, and phase 5 then measured
that pc fixture against the real Agent export, which converts to
limited-range tv on encode: 0/1095 segment frames within bound there.
Phase 6 (Lead ruling) restores tv as the default so the fixture
matches real media and the real export re-runs against the declared
tv range; whether preview and export then meet the bound is measured
in the phase-6 report, not assumed here. The bound itself was not
changed.

## Regenerate by hand

```
python3 build_fixture.py --out /tmp/minkhole-fixture            # tv (default)
python3 build_fixture.py --out /tmp/minkhole-fixture-pc --range pc
```

Phase 2 (App side) renders the same generated `timeline.json` in the
App preview and compares its frames against `export.framemd5.txt` at
the same absolute indices (segment boundaries are in the TS-19
report).
