---
name: h3-av
description: Design and generate H3 audiovisual shots with placed media, edits and references.
---

# Design an H3 shot

Picture the moment on screen: perhaps a speaker turns toward someone off
camera, or a captured gesture carries into a new beat. Decide what must stay,
what must be generated, and what should steer the result. H3 makes a short
video with sound at 24 fps; set `duration` in seconds. For a whole scene,
start with [Retake](retake/SKILL.md) and its
[scene checklist](retake/run/checklist.md), which tracks progress and
decisions while the guide explains how to do the work.

## Three families of choices

- **Output:** place material on the timeline to keep its picture and available
  sound. Uncovered time is generated. Open an edit over the time, and optionally
  the region, you want to change. When changing a mouth, consider its sound
  too; listen and check sync.
- **Context:** the prompt and reference media influence generation; they are
  not exact copies. Refer to reference media in the prompt as `<Picture 1>`,
  `<Video 1>`, or `<Audio 1>`, numbered separately by modality in listing
  order. A video reference can include its soundtrack with `audio: true`.
- **Process:** settings select how generation runs. `settings.adapter` selects
  the Character Swap adapter; `settings.turbo`, seed and steps are other
  choices. Consult `astrid generate describe --entry h3` for current support.

Use the source as a ladder: place footage when a gesture or cut must stay; use
it as a reference when its look, motion or sound should influence a new shot.
The same asset can do both. A reference does not promise likeness or performance,
so inspect the take against your intention. A precise bridge that keeps two
placed clips at its endpoints, or a later insert, is not supported in one H3
job. You can generate a separate transition influenced by references and edit
it between the clips, but references do not preserve either endpoint.

## Time, regions and kinds

`at` places media in output time; `during` is an output span; `range` selects
source time. Times are seconds unless explicitly expressed in frames or samples;
negative values count back from the relevant end and `end` names that end.
H3 works on a 24 fps frame grid. Use exact fractions where necessary. A timeline
still holds one or four frames; the remaining time can be generated. The dry
run shows requested intent, effective boundaries and delivered coverage; compare
them and resolve named refusals before submitting. `describe` lists kinds, fields,
limits and availability: use only currently supported combinations. Soft timed
guides are not available yet; use references for whole-shot influence.

| Kind | Where it lives | What it does |
| --- | --- | --- |
| Place | `media` with `role: timeline` | Keeps placed image, video or audio. |
| Edit | `edit` on timeline media | Opens a `stream` and `during`; a video `mask` limits the region. |
| Reference | `media` with `role: reference` | Conditions appearance, motion or sound. |
| Guide | `guides` on an edit | Selects references for that edit. |
| Prompt | `prompt` | Describes the desired shot and spoken words. |
| LoRA | `settings.adapter` | Selects the supported Character Swap adapter. |
| Settings | `settings` | Sets process choices including `seed`, `steps` and `turbo`. |

White in a mask permits video change; black protects. A still mask holds its
shape, while a video mask can follow movement. Build and inspect masks with
`astrid media mask`. Active generated edits must share a seed in one pass;
active generated video edits must also share a reference set. Use separate
sequential passes when these differ. Heed other refusals in the plan. Fixed
replacement audio must match its edit span in length. A generated audio edit
instead creates new sound.
See [reference](reference.md) for limits and operational details.

## Choose a recipe

Run `astrid generate templates list` and `astrid generate templates show h3:NAME`
to inspect holes and their sources. These installed JSON recipes are starting
points, not snippets to copy into the skill:

- [source-free](recipes/source-free.json): generate a whole audiovisual shot.
- [references](recipes/references.json): generate with reference media.
- [character-swap](recipes/character-swap.json): use a video performance and
  replacement image with the Character Swap adapter.
- [continuation](recipes/continuation.json): keep a placed prefix and extend it.
- [continuation-to-still](recipes/continuation-to-still.json): keep a prefix and end exactly on a still.
- [temporal-edit](recipes/temporal-edit.json), [first-frame-via-still](recipes/first-frame-via-still.json),
  and [regional-mask](recipes/regional-mask.json): bounded examples of edits.
- [start-still-speaker](recipes/start-still-speaker.json) and
  [mouth-mask-speaker](recipes/mouth-mask-speaker.json): speaker-reference examples.
- [fixed-audio-redub](recipes/fixed-audio-redub.json): edit a mouth against a
  supplied audio slice; [shot-fixed-audio-redub](recipes/shot-fixed-audio-redub.json)
  gets the source occurrence, line and selected voice slice from a shot plan.
- [exact-first-last](recipes/exact-first-last.json),
  [exact-first-middle-last](recipes/exact-first-middle-last.json) and
  [exact-mid-shot-still](recipes/exact-mid-shot-still.json): keep exact stills.
  Each still holds its whole latent chunk (chunks of 1,4,4,4,4 frames repeat
  every 17 frames), so a middle frame must not share the first or last chunk.
  A take pinned only by first and last stills tends to keep what the first still
  shows: a man shrinking into a palm kept his full-size hand in shot to the very end.
  To force a change of size or position, pin a middle exact still on a chunk start
  (frame 17c or 17c+1+4k, such as 35, 39 or 43 in a 4 s take).

Recipes are JSON files with a `template` and a v2 `request`; each hole marker
is a whole value, `{"$hole": "name"}`. Fill `--set NAME=JSON` with JSON values,
including quoted strings. A hole may declare a default, used when it is not
filled and shown by `templates show`; there is no string interpolation.
A recipe path can replace its qualified name. For shot-sourced holes supply
`--from-shot`, `--project` and `--timeline`; select the intended occurrence.
The refusal names a missing hole and its source. Choose the voice slice and
make the mask deliberately; do not infer them from another shot.

## From a shot plan

The golden path from a planned shot to a take. The shot plan is the only
source of inputs and the only place readiness is decided: never take inputs
from memory or another file. Worked on a simple `M` shot (one anchor); continuous action is one generation guided by its anchors as references (see the table):

1. **Read the plan and decide readiness per step.**
   `astrid timelines shots plan show SHOT --project P --timeline T` gives the
   method, the prompt (on the plan, or per step), the inputs and the check.
   An input is stored `media` only once it is approved; until then it is
   still a "make" entry on the shot plan. A step is ready when none of its
   inputs (its own, and those with no "step") is a "make" entry, and every
   "from" points to a take that is approved. Make the ready steps; send the
   rest back to the stage that makes their inputs.
   Inputs by "use":
   - "start" / `end`: the first / last frame, kept exactly; "keyframe" (with
     `at`): a frame kept at that moment.
   - "source" (with `range`): real footage that is placed and edited.
   - `mask`: where the edit may change the picture; "voice": the fixed audio.
   - "character" (with `for`), "look", "layout": soft references for who, the
     style, and the framing; never kept exactly.
   - `from: {shot, step}` or `from: {shot, take}`: the approved take of another
     step or shot, used as "start" (continue it) or as a kept end.
2. **Pick the recipe** from the table below, then
   `astrid generate templates show h3:NAME` to see its holes. `--from-shot`
   fills only holes whose source is the shot; most recipes have one hole,
   `prompt`, and get their media through the request and asset map below.
3. **Get files for the media.** The asset map takes file paths, not media ids:
   `astrid media open MEDIA_ID --project P --materialize` prints `local path:`.
   A still ("start", `end` or "keyframe" PNG) is placed as a clip: hold it for
   the shot's length,
   `ffmpeg -loop 1 -framerate 24 -i still.png -frames:v FRAMES -vf "scale=1024:576:force_original_aspect_ratio=increase,crop=1024:576,setsar=1,format=yuv420p" -c:v libx264 -crf 16 held.mp4`.
4. **Write the request.** `astrid generate video --entry h3 --template h3:NAME
   --set prompt='"…"' --write req.json`. Recipes are examples: their
   `duration`, `range`, `during` and asset names are sample values. Edit
   `req.json` to the shot: `duration` and `range` to the shot's length, the
   edit's `during` end to the same, and each `asset` to a name you map below.
   Times are on the 24 fps grid: write a length that is not a whole number of
   frames as a fraction (4.68 s is not on the grid; 112 frames is `"14/3"`).
   Skipping this is refused with "range is past the measured end" or "not
   representable on the native clock".
5. **Dry-run it.** `astrid generate video --entry h3 --input request=req.json
   --input asset_map='{"held.mp4":"/path/held.mp4"}' --project P
   --placement runpod --dry-run --json` must say "ready". Without
   `--placement runpod` on a machine with no GPU, the dry run offers a local
   ComfyUI install instead. A warning that the length is outside the tested
   frame range is expected for short shots; judge the take.
6. **Make the take.** The same command without `--dry-run`. H3 needs a RunPod
   worker (`RUNPOD_API_KEY` or a [compute profile](../../../../docs/reference/compute-profiles.md)).
   Add `--no-wait`, follow with `astrid tasks show`, and fetch the take with
   `astrid media open --materialize`.

| Plan | Recipe | Plan inputs → request | Edit in `req.json` |
| --- | --- | --- | --- |
| `M`, one "start" | `first-frame-via-still` | "start" → the held clip | duration, range, `during` |
| `M`, "start" and `end` (or a "from" and an `end`) | "bridge" | "start"/"from" → "left", `end` → "right" (held clips) | left/right ranges, gap |
| `M`, continuous run, anchors approved | "references" | "start", "keyframe" and "end" anchors as references, named in the prompt (`<Picture 1>` opens, `<Picture 2>` ends); a previs as a `<Video 1>` reference for camera move and timing, with the move also written out ("pushes in continuously, no cut") | one generation of 124–362 frames; reference list |
| `M`, a frame must be exact | `exact-first-last`, `exact-mid-shot-still` | that anchor at frame 0, 1+4k or -1 with `hold: chunk`; expect a colour step or forced end there, so pin only what must match | `at.frame` per still |
| `M` through changing worlds or looks | "references" | "look"/"character"/world anchors (up to 9) as references, an empty first plate as "start" | duration, reference list |
| `M` continuing another shot or step ("from" as "start") | "continuation" | the approved take → "source", its last frames | duration, source range |
| `LM` lip sync on real footage | `fixed-audio-redub` | "source" + range, `mask`, "voice"; the plan's `prompt` | `during` over the words |
| `R` region replace | `regional-mask`, `edit-lens-reference` | "source", `mask`; "look"/"character" → reference | duration, range, `during` |
| `LC`/`E` extend real footage | "continuation" | "source" + range | duration |

"character", "look" and "layout" inputs go in as references (`role: reference`)
on any of these.

Choose the recipe that fits the shot. Use `astrid generate video --entry h3 --template h3:NAME`
with the required fills and `--dry-run`. Supply assets through the entry's
input contract; see
`astrid generate video --entry h3 --help`. Inspect the selected occurrence,
resolved assets, boundaries and warnings. `--write FILE` saves a filled request;
reopen it through normal request admission with the same asset map before
submitting through the same entry without `--dry-run` when ready. A dry run proves admission, not visual or voice quality.
A RunPod dry run stays ready when no machine is claimed but carries a warning:
run `astrid machines claim` before submitting. H3 inference
requires a qualified RunPod worker; see [compute profiles](../../../../docs/reference/compute-profiles.md).

## Variants of one request

`--vary` makes one job per value of one field (`prompt`, `seed`, or a scalar
setting such as `steps`). All variants are dry-run first and none is submitted
unless all are ready; the table maps each variant (random seeds included) to its
task, state and media, and each task's request records its value. Seeds:
`astrid generate video --entry h3 --input request=req.json --input asset_map=assets.json --project P --placement runpod --vary seed=random:4 --no-wait`
(or `seed=1,7,42`). Prompts: the same with `--vary prompt=@prompts.txt`, one per line or a JSON array.
