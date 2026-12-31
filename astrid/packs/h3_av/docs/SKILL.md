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
[scene checklist](retake/checklist.md), which tracks progress and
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
- [continuation](recipes/continuation.json): keep a captured prefix and extend it.
- [temporal-edit](recipes/temporal-edit.json), [first-frame-via-still](recipes/first-frame-via-still.json),
  and [regional-mask](recipes/regional-mask.json): bounded examples of edits.
- [start-still-speaker](recipes/start-still-speaker.json) and
  [mouth-mask-speaker](recipes/mouth-mask-speaker.json): speaker-reference examples.
- [fixed-audio-redub](recipes/fixed-audio-redub.json): edit a mouth against a
  supplied audio slice; [shot-fixed-audio-redub](recipes/shot-fixed-audio-redub.json)
  gets the source occurrence, line and selected voice slice from a shot plan.
- [de-rope](recipes/de-rope.json), [refine](recipes/refine.json),
  [edit-then-extend](recipes/edit-then-extend.json): two passes in one job; only de-rope needs a pack.
- [dial-across-passes](recipes/dial-across-passes.json): a Dial Rack curve carried through a de-rope;
  needs the dials and de-rope packs.

- These packs are not published: the de-rope pack and the Dial Rack declaration ship as CPU proof fixtures at
  `tests/fixtures/h3_mainodes_derope/mainodes_derope` and `tests/fixtures/h3_mainodes_derope/dials_rack_mainodes.yaml`.

Recipes are JSON files with a `template` and a v2 `request`; each hole marker
is a whole value, `{"$hole": "name"}`. Fill `--set NAME=JSON` with JSON values,
including quoted strings. There are no implicit defaults or string interpolation.
A recipe path can replace its qualified name. For shot-sourced holes supply
`--from-shot`, `--project` and `--timeline`; select the intended occurrence.
The refusal names a missing hole and its source. Choose the voice slice and
make the mask deliberately; do not infer them from another shot.

Choose the recipe that fits the shot. Use `astrid generate video --entry h3 --template h3:NAME`
with the required fills and `--dry-run`. Supply assets through the entry's
input contract; see
`astrid generate video --entry h3 --help`. Inspect the selected occurrence,
resolved assets, boundaries and warnings. `--write FILE` saves a filled request;
reopen it through normal request admission with the same asset map before
submitting through the same entry without `--dry-run` when ready. A dry run proves admission, not visual or voice quality. A submission without `--dry-run` waits; if you admit with `--no-wait`, follow each task with `astrid tasks follow <task> --project <P>` in the background instead of polling `astrid tasks show`, so a failed job is never missed. H3 inference
requires a qualified RunPod worker; see [compute profiles](../../../../docs/reference/compute-profiles.md).

## Passes, budgets and soft audio

A request may declare `passes[]`: ordered sampler runs in one job. A later pass
starts from an earlier pass's latent or decoded output, may re-denoise from a
later point on the schedule, and may run a provider's action on an earlier
pass's output. A provider comes from an installed pack the host admits; using
one edits nothing in H3. To edit placed footage then re-denoise it, declare
`edit: carry` on the later pass: only the edit's own mask changes again. A masked edit
without it, and a continuation, still take two jobs; a continuation or bridge with more than one pass is
refused before claim, because a later pass would re-denoise the protected context. In the dry run, `build_plan.resolved_job_view.budget` lists
each pass's ceiling of frames and model calls against its planned work. A model
call is one model evaluation, so a pass plans one call per sampler step, plus the
extra evaluations each provider it names declares per step (`footprint.cost`) and
its actions' declared calls: a 200-step pass plans far more than an 8-step one, and
raising `steps` past the pass's `max_model_calls` refuses the job before claim.
`build_plan.resolved_job_view.media_transforms` marks each transform exact or
soft. A stretch can grow a pass far past the clip: set the ceiling you will pay
for. Kept frames come from the source; recovered audio is soft, an approximation
of the first pass's sound, so listen to it before use. Actions and media transforms run between passes on measured output, so such a job (de-rope, dial-across-passes) runs one pass at a time: H3 runs the steps the host supplies, stops a measured stretch over the ceiling before the next sampler, samples the stretched pass at its measured length and returns the clip at its delivered length. `build_plan.resolved_job_view.run_time_steps` lists the steps; the ComfyUI engine submits one graph, so it refuses such a job before claim, while the dry run still shows the plan.
A provider that carries a time
curve as audio (the Dial Rack) may be named by every pass: its dial loads once, and a
pass that a hold map stretches reads the curve on its own clock, so a point keyed at
delivered frame N is heard at the same real time in each pass. That pass's curve is a
run input of its own (named in its receipt's clock record), which H3 writes from the pass's composed clock and binds once the map exists;
a clock-typed value that compiles to a graph literal cannot follow it and is refused.
