# Owner film differences

Deliberate changes in what an existing film looks or sounds like, kept for
owner review. Each entry says which films change, how, and which test or
fixture shows it.

The audio and visual compile contracts also point here for `curve=` fades
(`audio-compile-contract.md`, decision 5) and the Composition 0.0.7
differences (`visual-compile-contract.md`). Those entries had not been written
when this file was created; they are still open.

## Audio occurrence `source_offset` other than 0

- **Change.** Plan 136 SWN-5 (Lead ruling option A, 2026-12-13, astrid-dev
  issue 4341; `audio-compile-contract.md` decision 3). An occurrence's
  millisecond `source_offset` now moves its linked (child) audio's source
  in-point, as it already did for picture. Before, audio ignored it and kept
  it as metadata only. Occurrence `speed` is unchanged and still metadata for
  audio.
- **Which films sound different.** Every film whose shot occurrence has a
  non-zero `source_offset` and child audio. Linked sound now follows the
  picture frame it was recorded with. Before, it played from the child clip's
  own in-point whatever the occurrence offset was. Example: a 350 ms offset
  now starts the child audio 0.35 s further into its source.
- **Test film.** No owner film fixture in this repository has a non-zero
  audio occurrence offset. These are the only test fixtures with one:
  - `tests/fixtures/timeline/shot-layering-v1.json` (`source_offset` 350 with
    audio child tracks, cases `child-audio-parent-visual` and
    `child-visual-parent-audio`);
  - the shared vectors `tests/editing_conformance/fixtures/occurrence_media_projection.json`
    and `audio_compile_contract.json` vector 7 `source-offset-trims-linked-audio`
    (350 ms);
  - the Plan 136 V5 clap fixture in
    `tests/timeline/test_shot_composition_projection.py` (2002 and 3003 ms).
