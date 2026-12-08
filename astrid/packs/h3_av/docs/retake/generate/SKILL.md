---
name: retake-generate
description: "Retake generate (stage 3), the takes workstream."
---

[Retake](../SKILL.md) › Generate

# Retake generate: takes (stage 3)

**Answers:** does each take match what was agreed?

**Ends with:** each changed shot has an approved take.

Own approval of every changed-shot take in its shot plan. A take answers one
question: does it match what was agreed? Check it against its anchor, the
[staging sheet](../align/previs/staging.md) (sides, hands, facing, who is visible) and
its words; anything that needs a new story, staging or look decision goes back
to the stage that owns it. Return story changes
to [story](../align/story/SKILL.md), rather than silently changing the approved cut.

## Stage requirements

**3. Generation: does each take match.**

- *Decides:* which take is used for each changed shot.
- *Make:* takes from the shot plans only. A take that needs a new decision
  about story, staging or look goes back to the stage that owns it.
- *Must pass:* the take against its anchor and staging sheet (sides, hands,
  facing, who is visible), the words and sync where it speaks, and the cut
  boundaries. Judge picture, not the model's invented background sound.

## S6 — Takes: the loop

Generation starts once the materials gate is signed ([run](../run/SKILL.md)):
the person has approved the anchors, sheets, masks and voice in the plans. From
then on the shot plans alone say what is ready. Work in scene order, one shot
at a time, and for each shot:

1. **Read its plan.** `astrid timelines shots plan show SHOT --project P --timeline T`:
   method, prompt, inputs and check. Readiness is decided here, per step, as in
   [From a shot plan](../../SKILL.md#from-a-shot-plan): a step is ready when none
   of its inputs is `make` and every `from` points to an approved take. Make the
   ready steps; return the rest to [prepare](../prepare/SKILL.md). For `K`,
   record the unchanged shot and stop; for a V-only shot, see the method notes
   below. Select the actual occurrence and cut, the source range, whether the
   cut can grow, and whether a continuation's lead-in belongs in it. Set
   `status=in_progress`.
2. **Make the take** by the H3 golden path,
   [From a shot plan](../../SKILL.md#from-a-shot-plan): recipe, request fitted to
   the shot, dry run, take. For a shot with steps, make them in the plan's
   order; a step that takes `from` another step or shot waits for that take's
   approval. Before the dry run, inspect mask edges across the shot and listen to
   the voice slice, including the last word and syllable.
3. **Check it** against the plan's `check`, its anchor and the
   [staging sheet](../align/previs/staging.md) row, with `visualize` (region zoom
   on the changed area, a strip across the shot) and timed words for speech.
   Check the final syllable, picture and cut boundaries.
4. **Record it**, whatever the verdict, with the methods it really covers:
   `astrid timelines shots plan set SHOT --project P --timeline T --add-take
   '{"generation": "<run id>", "media": "<media id>", "step": "<step, if any>", "note": "<verdict and why>", "covers": ["M"]}'`.
   When a take covers every planned method, set `status=take_ready`.
5. **Get approval or iterate.** A changed-shot take needs the person's explicit
   approval; show takes in batches with their checks. On approval,
   `--set status=approved` (and say in the take's `note` which take, if there
   are several). On a rejection, go to [iterate](iterate/SKILL.md).

## Method notes

- **K and V.** For `K` there is no recipe, voice-slice inspection, dry run, take
  or take approval. For a V-only shot, keep the picture unchanged. Inspect the
  selected voice input over the planned picture and timing, then record it as a
  take with its source range and `covers=["V"]`; no recipe, mask, dry run or GPU
  is involved. Get explicit approval and set `status=approved`, for example
  `timelines shots plan set SHOT --project P --timeline T --add-take
  '{"media":"<voice media id>","range":[START,END],"covers":["V"]}'
  --set status=approved`. If rejected, leave the shot unapproved
  (`status=in_progress` or `take_ready`); `plan list` reports it in
  `not_approved` until an approved take is recorded.
- **Redubs.** Check the resolved prompt: `h3:shot-fixed-audio-redub` takes it
  from the shot's `line`, while the script is stored separately in
  `voiceover_script`. If that line is only a label, use `h3:fixed-audio-redub`
  and fill `prompt` explicitly; keep the selected voice and slice.
- **Continuous runs.** Make one generation for the whole run; do not generate
  beats separately and stitch them. Give the start and end anchors as references
  and describe the motion between them; pin an exact still (`"hold": "chunk"`)
  only where a frame must be exact, and do not mix a pinned start with a
  reference end ([shot types](../prepare/shots/shot-types.md#4-one-generation-anchors-as-references-limits-that-really-split-shots)).
  If the shot has a previs or blocking video, add it as a video reference too
  (`"modality": "video"`, `"range": [0, duration]`, trimmed to the shot) and
  name it in the prompt for camera move and timing only: "following the camera
  move and timing of `<Video 1>`, but not its plain 3D look". Then write the
  camera move out in words, because the model copies what the guide does: if
  the previs jumps or cuts to a close-up, the take cuts too. Say "the camera
  pushes in slowly and continuously, without a cut, until he fills the frame
  standing in the palm", not just "ends close on the palm". (On s08 the
  previs guide made the shrink read well, but both takes cut to the close-up.)
  A masked edit opened from frame 0 discards what the start image had in the
  masked area, so to keep continuity with an anchor start the edit after the
  kept frames (`"during": ["1/6", end]`). A start image alone lets the whole
  picture continue and drift; a start image plus a mask pins everything
  outside the mask to the input pixels.
- **Combined methods.** A combined-method take must cover every planned method;
  keep the shot in progress until one does.
- **Continuations.** At assembly, trim a continuation's lead-in if the preceding
  line already plays, so it is not heard twice.

**Silent reaction from a still.** Feed silence in as the audio; do not rely on the prompt. A prompt such as “no speech; quiet room tone only” on a plain still-reference generation still produced sound (peak −7 dB on 02b). Fixed silent audio in a source-backed edit produced digital silence (−91 dB).

1. Make the source with FFmpeg (no Astrid command exists, and none is needed): loop the still at 24 fps for 60 frames, scale to cover and crop to 1024×576, and keep a silent stereo track of the same length.
   `ffmpeg -loop 1 -framerate 24 -i still.png -f lavfi -i anullsrc=r=48000:cl=stereo -vf "scale=1024:576:force_original_aspect_ratio=increase,crop=1024:576,setsar=1,format=yuv420p" -r 24 -frames:v 60 -af "atrim=end_sample=120000,asetpts=PTS-STARTPTS" -c:v libx264 -crf 16 -pix_fmt yuv420p -c:a aac -b:a 192k out.mp4`
2. Make a silent WAV at least as long as the edit window: `ffmpeg -f lavfi -i anullsrc=r=48000:cl=stereo -t 2.5 -c:a pcm_s16le silence.wav`. Import both with `astrid media import`.
3. Send a v2 source-backed edit. The video is `role: timeline`, `at: {frame: 0}`, with a full-frame video edit from `"1/6"` s (the first four frames are kept) and an audio edit over the same span that guides the silent WAV (`role: reference`, `modality: audio`, `range: [0, "7/3"]`, which must be exactly as long as the span):

```json
{"version": 2, "prompt": "…visible action only…", "duration": 2.5, "settings": {"steps": 8, "seed": 42},
 "media": [
  {"id": "shot", "asset": "sha256:…source.mp4", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 2.5],
   "edit": [{"stream": "video", "during": ["1/6", 2.5], "mask": {"full_frame": true}, "action": "generate"},
            {"stream": "audio", "during": ["1/6", 2.5], "guides": ["silence"]}]},
  {"id": "silence", "asset": "sha256:…silence.wav", "role": "reference", "modality": "audio", "range": [0, "7/3"]}]}
```

The compiled plan binds `source-with-fixed-audio.wav`. Two routes do not work: a still on the timeline with an audio edit is refused (“timeline image lowering does not support explicit edits”), and a silent WAV as a plain audio reference only conditions voice timbre and does not force silence. Describe visible action without sound words: “His lips stay gently together. His gaze shifts and he blinks once.” Watch the jaw and measure the result (`ffmpeg -i take.mp4 -af volumedetect -vn -f null -`); digital silence reads −91 dB.

## Practice

- Snap source ranges to H3’s 24 fps grid. The 02c close-up used `["1945/24","2023/24"]`. If a take’s stream durations prevent reuse as a source, use `astrid media trim` on the usable range first.
- Start with the riskiest method on its best shot. Make one take per approach. Sweep seeds only when asked.
- To sweep a request, vary one field: `--vary seed=random:4` (or `seed=1,7,42`) for seeds, `--vary prompt=@prompts.txt` for one take per prompt line. All variants are dry-run before any is admitted; record the chosen variant's seed or prompt in its take's `note`.
- Dry-run each request to check validity. Judge the picture on the returned take. Claim one machine with a spend cap and deadline. Admit jobs with `--no-wait`, follow their IDs with `astrid tasks show`, fetch each take with `astrid media open --materialize`, then release the machine. For a lossless Matroska/FFV1 take, make a browser viewing copy ([astrid-dev#864](https://github.com/banodoco/astrid-dev/issues/864)).
- Reference images with black letterbox bars baked into the pixels are cleaned before generation: `astrid media crop <media> --project P --remove-bars` (dry run first, see [media crop](../../../../_core/docs/SKILL.md#crop-still-images-and-video)); use the cleaned item as the reference, never the barred original.
- Check every take with `visualize` (region zoom on the changed area, a strip across the shot), against the staging sheet's row for its camera family, and with timed words for speech. The owner judges look, voice and lip sync.

**Checklist:** S6.1–S6.2. Inspect and report each shot; get explicit approval
for each changed-shot take in its shot plan. Then [Look, report, get feedback](../run/SKILL.md#look-report-get-feedback).

Down: [iterate](iterate/SKILL.md), when a take is rejected. Next: [edit](../edit/SKILL.md), stage 4. Back: [prepare](../prepare/SKILL.md).
