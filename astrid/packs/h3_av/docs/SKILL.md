---
name: h3-av
description: Design and generate H3 audiovisual shots with placed media, edits and references.
---

# Design an H3 shot

Picture the moment on screen: a speaker hesitates before a line, or a captured
gesture carries into a new beat. Decide what must stay, what must be generated,
and what should steer the result. H3 makes short audiovisual shots at 24 fps.
For a whole scene, start with [Retake](retake/SKILL.md) and its
[scene checklist](retake/checklist.md).

## Three families of choices

- **Output:** place material to keep its picture and available sound. Uncovered
  time is generated. Open an edit over the time and region you want changed.
  When changing a mouth, consider its sound; listen and check sync.
- **Context:** describe the shot, borrow character, look, motion and voice from
  references, or give the model a guide at a particular moment. These are
  influences, not exact copies.
- **Process:** select generation settings and the supported Character Swap
  adapter. A phase window can change when a supported guide or adapter acts.
  Inspect current support with `astrid generate describe --entry h3 --intent`.

Use the source as a ladder: place footage when a gesture or cut must stay;
reference it when you want its look, motion or sound to influence new footage.
Bridge between retained clips, insert a new beat, or continue a placed prefix
where the arrangement is supported. A reference does not preserve an endpoint;
use an exact still for that. Use a soft keyframe when the model should reach
a similar pose but you want it to invent the precise movement.

## Time, regions and kinds

Two clocks matter. Clip time is what the viewer sees: `at` places material,
`during` spans output time, and `range` selects source time. Times are seconds
unless expressed in frames or samples; negative values count from the relevant
end and `end` names it. Use exact fractions on the 24 fps grid. Denoising
progress is a separate clock: `phase` runs from 0 to 1, early to late in sampling,
not from the start to the end of the clip. Guide phases are half-open and
step-quantized; unsupported grids refuse rather than silently shift the window.

| Kind | Where it lives | What it does |
| --- | --- | --- |
| Place | `media` with `role: timeline` | Keeps placed image, video or audio. A still holds its frame or latent chunk. |
| Edit | `edit` on timeline media | Opens a `stream` and `during`; a video `mask` limits the region. |
| Reference | `media` with `role: reference` | Conditions appearance, motion or sound. |
| Guide | Timed media; `guides` on an edit | Soft keyframes or selected references for an edit. |
| Prompt | `prompt` | Whole-shot description or timed segments with start and end. |
| LoRA | `settings.adapter` | Character Swap; phased hooks compile, live per-step effects unproved. |
| Settings | `settings` | Chooses `seed`, `steps`, `turbo` and other supported process controls. |
| Control | `role: control` | Conditional model patch; unavailable without a qualified asset and supported type. |

Write a timed prompt as an array of segments, each with a during span and text.
Describe silence, a line and the reaction as distinct beats. The model sees
shot-start instructions; end boundaries and labels do not enforce isolation.
For a cue whose rhythm matters more than its exact sound, use an audio guide
at the desired output frame. A drawn or derived curve is useful for action
beats, not exact lip sync. Optional installed pack skills in the intent index
explain how to prepare such a cue; native H3 needs no optional provider.
Use a qualified recipe's sampling grid, or remove a refused phase explicitly.

Reference tags are numbered by modality: <Picture 1>, <Video 1>, <Audio 1>.
A video with `audio: true` contributes a soundtrack audio tag too. Only
references have these tags; a placed still and a timed guide do not. In the
dry-run binding report (resolved job view, tag_bindings), check each tag's
occurrence, modality, port, soundtrack flag and intended `for` label against
your prompt. A label records intent; it does not route voice to a character.
Check prompt_timing spans and serialized prompt, guide positions and phase,
delivered ownership, and compilation status separately. A compiled graph is
not proof that a word or gesture arrives at the intended time.

White in a mask permits video change; black protects. Still masks hold their
shape; video masks follow movement. Use `astrid media mask` to prepare them.
Active generated edits must share a seed and video edits a reference set;
separate incompatible passes. Fixed replacement audio must match its edit
span; generated audio creates new sound. Inspect any refusal and its fix.
See [reference](reference.md) for limits.

## Choose a recipe

Use `astrid generate templates list` and `astrid generate templates show h3:NAME`.
Choose by what the audience should experience; combine only admitted parts.

- [source-free](recipes/source-free.json), [references](recipes/references.json): invent a shot or borrow its style.
- [exact-first-last](recipes/exact-first-last.json), [exact-mid-shot-still](recipes/exact-mid-shot-still.json): keep particular pixels; [guided-end](recipes/guided-end.json), [soft-keyframe](recipes/soft-keyframe.json): steer instead.
- [continuation](recipes/continuation.json), [bridge](recipes/bridge.json), [insert](recipes/insert.json), [continuation-guide](recipes/continuation-guide.json): keep existing performance and join new time.
- [speech-on-still](recipes/speech-on-still.json): exact start, voice sample, silent 0–2 s, line 2–4 s, reaction 4–6 s. Fill opening, speech and reaction with descriptions, including <Audio 1> in the speech; choose start image, voice asset and a bounded voice slice.
- [speech-redub](recipes/speech-redub.json): release mouth and sound in the line's span; [fixed-audio-redub](recipes/fixed-audio-redub.json) uses supplied samples instead.
- [speech-continue](recipes/speech-continue.json): keep a two-second audiovisual prefix and generate the line and reaction; do not put generated edits inside the protected prefix.
- [two-speakers](recipes/two-speakers.json): stage an exchange using left and right voice references; check the binding report, then listen.
- [character-swap](recipes/character-swap.json), [late-lora](recipes/late-lora.json): steer identity with the supported adapter; late phase compiles but does not guarantee late-only effects.
- [control-motion](recipes/control-motion.json): optional, requires the qualified Fun ControlNet patch and supported type; if unavailable use an ordinary guide or reference instead.
- [temporal-edit](recipes/temporal-edit.json), [first-frame-via-still](recipes/first-frame-via-still.json), [regional-mask](recipes/regional-mask.json): bounded edits.
- [start-still-speaker](recipes/start-still-speaker.json), [mouth-mask-speaker](recipes/mouth-mask-speaker.json), [shot-fixed-audio-redub](recipes/shot-fixed-audio-redub.json): other speaker and selected-occurrence recipes.

Recipes contain a `template` and a v2 `request`; holes are whole values,
`{"$hole": "name"}`. Use `--set NAME=JSON` with JSON values (quoted strings
and arrays), not interpolation. Standalone tagged holes can be filled this
way. With `--from-shot`, `--project` and `--timeline`, supply tagged shot inputs
instead: see the [Retake tag map](retake/shots/shot-types.md#use-tags-and-request-fields).
For example inputs[use=start].media selects the start still; inputs[use=voice].range
selects the voice slice. Refusals name missing or ambiguous tags and the shot.
Use `astrid timelines shots plan list --project P --timeline T --assets` to
inspect have/make, steps and warnings. Resolve clip/from links before filling
holes that require media IDs; don't infer assets from another shot.

Run `astrid generate video --entry h3 --template h3:NAME --dry-run` with
required fills and the asset map (see `astrid generate video --entry h3 --help`).
Use `--write FILE` to save a filled request; reopen via normal request admission
with the same assets. Fix the specific refusal before submitting. Read the
intent index and dry-run report, then look and listen to the actual take.
H3 inference requires a qualified RunPod worker; see
[compute profiles](../../../../docs/reference/compute-profiles.md).
