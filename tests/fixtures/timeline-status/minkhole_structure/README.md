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
  `timeline.json` into a temp directory, then concatenates the output
  placeholders into `export.mp4` and writes `export.framemd5.txt`.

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

## Regenerate by hand

```
python3 build_fixture.py --out /tmp/minkhole-fixture
```

Phase 2 (App side) renders the same generated `timeline.json` in the
App preview and compares its frames against `export.framemd5.txt`
(segment boundaries are in the TS-19 report).
