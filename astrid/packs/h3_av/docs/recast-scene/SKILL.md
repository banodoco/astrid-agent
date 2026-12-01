---
name: recast-scene
description: Plan and review a scene with replaced characters or dialogue, shot by shot.
---

# Recast and re-voice a scene

## S0 — Start

## S1 — Sequencing

Notes from the scene brief for the stage author:

Describe the story and the intended changes in plain language. Identify the
source timeline and its shot occurrences, the script and line-to-shot mapping,
characters and voice references, and what must remain exact. For each shot,
record the intended method, media, masks, selected voice slice and review
criteria in its shot plan. Identify cuts that can grow and any unresolved
creative choices. Inspect source footage and listen to each selected voice slice
before making a take; seek the owner's judgment on the result.

## S2 — Map the cut and structure

## S3 — Choose a method

## S4 — Source material

Decide what each shot needs and where its result belongs. Import output files
with `astrid media import FILE --project P --json` and use the resulting project
media ID. Attach shot-specific material with `timelines shots plan set`; mark
material used across the scene as shared in the checklist.

| Need | Tool | Output | Destination |
| --- | --- | --- | --- |
| Reference still | `astrid generate image --entry image/qwen_image_2512` with a prompt | Generated image file, imported as media | Shot plan `inputs.references`, or shared scene material in the checklist |
| Edited or composited still | `astrid generate image --entry edit/qwen_image_edit` with a prompt and the source image via `--edit FILE` | Edited image file, imported as media | Shot plan `inputs.references`, or shared scene material in the checklist |
| Region to change | `astrid media mask` | Mask media | Shot plan `inputs.masks` |
| Remove baked-in letterbox bars | `astrid media crop --remove-bars` on the source media | Cropped project media | Use as the shot source or attach as `inputs.references` |
| Voice reference | Choose and listen to a clean reference clip | Imported audio media | Record the reference as shared scene material, or in the shot plan `inputs.references` |
| Continuity across shots | Assemble a continuity sheet of agreed looks and details | Imported image media | Mark as shared scene material in the checklist; use as a reference where needed |
| Silent reaction | Make a 24 fps source clip from the still with a silent audio track and a matching silent WAV | Source clip and silent WAV, imported as media | Record both as scene material in the checklist |

For either image entry, use `astrid generate describe --entry ENTRY --json`
to find its writable prompt input, put the chosen value in `INPUTS.json`, and
run the following command. For the edit, include
`--edit FILE` with the source image. Resolve any refusal, then run the same
command without `--dry-run` and import the resulting image file as above.

```sh
astrid generate image --entry ENTRY --inputs-json INPUTS.json --project P --placement local --out outputs/ --dry-run --json
```

For the silent reaction, a prompt or ordinary audio reference does not force
silence. Until an admitted recipe covers it, author a v2 source-backed video
edit that preserves the first four frames and uses the silent WAV as fixed
audio replacement over the remaining matching span; dry-run it. Check the
delivered audio level and picture. A lossy source clip does not preserve the
original still bit for bit.

## S5 — Voice track

Get the whole performance first, then retime cuts to the words rather than
truncating a line to fit. Listen to the performance and select the voice media
and ranges for each shot in `inputs.voice`; a long recording can be sliced, or
a voice-led continuation can supply the performance. Reference stills and the
work needed to get the voice can happen before this gate. Ask the person to
approve the voice track and timing before making final picture takes.

## S6 — Takes

Work in scene order, one shot at a time. For each:

1. Select the actual occurrence and cut, source range, whether the cut can grow,
   and whether a continuation's lead-in belongs in it.
2. Choose the appropriate recipe with the [H3 shot guide](../SKILL.md). Inspect
   its holes with `astrid generate templates show` and record required values and
   their sources in the shot plan. The guide owns request-building.
3. Inspect mask edges across the shot and listen to the chosen voice slice.
   Check that it fits, including the last word and syllable. Dry-run the filled
   recipe and resolve named refusals before making a take.
4. Inspect the take across the changed region and listen for the exact words,
   voice and sync. Check the final syllable, picture and cut boundaries. Record
   the take and its verified method coverage in the shot plan; keep the shot in
   progress until a take covers every planned method. The person approves the
   take in the shot plan. At assembly, trim a continuation's lead-in if the
   preceding line already plays, so it is not heard twice.

## S7 — Edit

## S8 — Sound

## S9 — Final review and delivery

## S10 — Close-out

## Look, report, get feedback

## Gates
