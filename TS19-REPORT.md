# TS-19 phase 1 report: Minkhole-structured fixture and Agent output-only export proof

Branch `ts19-n1`, base `release/17/plan-126` 7170207. No product code changed; no push/post.

## Authored lane/status mapping (ruled by Lead #2696, recorded in builder, structure and test)

- Approved take -> status `output`; any other take -> `draft`; plan inputs -> `guide`; previs -> `previs`.
- Approved-take selection (authored choice): within a shot, the last take in the plan takes list is approved. Shots with no takes contribute no output clip.
- Lanes: takes on V1, inputs and previs on V2. Fixture tracks are the cut's union lanes (V1, V2, A1-A6, VO1), all statusless; every clip carries its status explicitly, mirroring the mirrored parity fixture approach.
- Durations: ranged input uses its range length; a still with no range and every take use the placement occurrence's `duration_ms`; previs uses its registry duration.
- Eight plan inputs have null media (no object id): recorded in `skipped_null_inputs`, no clip or placeholder.

## Fixture structure counts (derived from the cut; archive not committed)

Source read-only: `git -C /home/user/astrid-marketing show main:projects/into-the-minkhole/v18-real-assets/minkhole-cut.astrid` (57 manifest media). Cut holds 17 placements, 20 take entries, 77 input entries (69 with media, 8 null — the brief's "73 inputs" does not match the file; actuals recorded here), 54 distinct missing objects (takes+inputs not in manifest).

| Item | Count |
| --- | --- |
| Shots / placements | 17 / 17 |
| Occurrence clips in fixture | 94 (take 20, input 69, previs 5) |
| By status | output 13, draft 7, guide 69, previs 5 |
| Distinct objects | 66 (54 missing + 7 present inputs + 5 previs), 9 distinct output objects |
| Skipped null inputs | 8 |
| Placeholder files generated | 82 distinct (object, duration) files |

Committed files (new only):

- `tests/fixtures/timeline-status/minkhole_structure/structure.json` (43 KB, ids/durations/lane/status per occurrence)
- `tests/fixtures/timeline-status/minkhole_structure/build_fixture.py` (deterministic builder; ffmpeg bitexact, 640x360/24fps libx264 ultrafast 1 thread, object id drawn as visible text, colour derived from object id)
- `tests/fixtures/timeline-status/minkhole_structure/README.md`
- `tests/core/timeline/test_minkhole_structure_export.py`

Present-media objects (7 inputs, 5 previs) also get labelled placeholders so the fixture is self-contained at test time; no real media is regenerated or committed.

## Commands and output lines

Baseline and post-change regression (same result):

```
$ bash /home/user/astrid-dev/env/agent-pytest.sh -rA tests/core/timeline/test_source_role_tracks.py
14 passed in 10.27s        (before) / 14 passed in 9.78s (after)
```

New test:

```
$ bash /home/user/astrid-dev/env/agent-pytest.sh -rA -s tests/core/timeline/test_minkhole_structure_export.py
TS19_FRAME_MD5_PATH=/root/r17w/work/ts19.env/basetemp/1797112364519281243/minkhole-fixture0/export.framemd5.txt
TS19_FRAME_MD5_SHA256=7996cee3e86b0c5799dab3e2aa268c9a90ef51f28804bd675e63e8a857cac691
TS19_EXPORT_SHA256=24391ff81b304c2afa2b7c3eaf62dcaf05a70d33d390124e1d681859e5d1fe6c
TS19_EXPORT_FRAMES=1095
5 passed in 17.13s
```

Corroboration by second route (standalone builder CLI; identical checksums):

```
$ python3 tests/fixtures/timeline-status/minkhole_structure/build_fixture.py --out /tmp/ts19-scratch/fixture-out
placeholder files: 82
$ sha256sum /tmp/ts19-scratch/fixture-out/export.framemd5.txt
7996cee3e86b0c5799dab3e2aa268c9a90ef51f28804bd675e63e8a857cac691
```

Stable framemd5 for phase 2: `/tmp/ts19-scratch/fixture-out/export.framemd5.txt`,
sha256 `7996cee3e86b0c5799dab3e2aa268c9a90ef51f28804bd675e63e8a857cac691`
(1105 lines: 10 header + 1095 frames). Export mp4 sha256
`24391ff81b304c2afa2b7c3eaf62dcaf05a70d33d390124e1d681859e5d1fe6c`.
Any run of the test or builder regenerates identical bytes (placeholders
re-encoded twice in-test for one representative per status; full-export
checksums matched across the two independent builds above).

## What the test proves

1. Agent Output-only export (`Timeline.load(...).for_render().to_json_data()`, the `_serialize_timeline` path): render report clips are exactly the 13 `output` clip ids, in placement order; no draft/guide/previs clip id appears; the authored file is byte-unchanged after export.
2. Export video frames are exactly the output placeholders': framemd5 digest sequence (1095 frames) equals the concatenation of the per-placeholder framemd5 sequences, so no draft/guide/previs frame can be present. Export is a gapless frame-exact concat (`-c copy`) of the 13 output placeholders, not a re-encode.
3. Placeholder determinism: sha256 equal on re-generation (sampled per status in-test; full export matched across two builds).

Output segments in `export.mp4` (frame ranges at 24 fps):

| Clip | Shot | Frames |
| --- | --- | --- |
| cut-s01b.take1 | cut-s01b | 0-285 |
| cut-s02.take0 | cut-s02 | 286-347 |
| cut-s03.take0 | cut-s03 | 348-414 |
| cut-s04.take0 | cut-s04 | 415-474 |
| cut-s06.take1 | cut-s06 | 475-551 |
| cut-s07.take2 | cut-s07 | 552-597 |
| cut-s08.take3 | cut-s08 | 598-794 |
| cut-s15.take0 | cut-s15 | 795-842 |
| cut-s16.take0 | cut-s16 | 843-902 |
| cut-s17.take0 | cut-s17 | 903-962 |
| cut-s18.take0 | cut-s18 | 963-1022 |
| cut-s19.take0 | cut-s19 | 1023-1070 |
| cut-s20.take0 | cut-s20 | 1071-1094 |

## Claims left / remains for phase 2 (App side)

- App preview of the same generated `timeline.json` must be rendered frame-for-frame against `export.framemd5.txt` (segments above). Open choice for phase 2: App Output-only preview shows timeline gaps at non-output placements (s05, s14, s21, s22, and within-shot spacing); this export is gapless by segment, so alignment is by the segment table, not absolute source time.
- Brief's "73 inputs" vs file's 77 entries (69 non-null): recorded actuals; suggest Lead correct the card count.
- `render report` wording: no such object exists in the Agent code; the export projection's clips list is asserted as the report (same path as source-role tests).
- Audio lanes A1-A6/VO1 are present as empty statusless tracks (cut audio/VO media is present, not missing; voice inputs are all null), so they persist in the export track list with no clips.

DONE
