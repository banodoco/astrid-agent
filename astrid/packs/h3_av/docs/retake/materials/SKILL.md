---
name: retake-materials
description: Retake materials workstream.
---

# Retake materials

## Start from the asset list

Before making anything, work backwards from the shot plans to one asset list. Split every shot with several beats into its units first (see [shot types](../shots/shot-types.md#4-model-limits-that-split-shots)), so each unit has its own first frame and inputs. Read the derived checklist at the latest plan-write revision B:

```sh
astrid timelines shots plan list --project P --timeline T --revision-id B --assets
```

Substitute the real project, timeline and revision IDs. For each unit, in scene order:

- show its current first frame in the cut;
- say what it shows now and what it should show;
- read its method and recipe off [shot types](../shots/shot-types.md#3-assets-each-method-needs);
- show every input from the derived checklist, marked **have** or **make**,
  its tag and one-line note, and the ordered steps and warnings.

A media ID is reported as **have**; a missing clip or unresolved linked take,
or a `make` entry, is **make**. This is planning availability, not a media
admission check or approval. A step is **done** when a take names it,
**ready** when earlier steps are done and all its inputs (including unscoped
ones) are have, otherwise **waiting**. These labels and warnings are computed,
not saved in the plan. An existing draft take or held still may guide the
anchor, but the selected anchor still needs materials approval beside its
previs and the look plate. Show the list to the creator as the S4.1 review.

Make the inputs in dependency order, not shot order:

1. Shared references that most units need: the look plate, then the character sheets and any per-world or per-style sheets.
2. Masks and reflected frames for region replaces.
3. Anchors in scene order: each one references the previous approved anchor.
4. Motion takes, then the voice once consent is recorded, picture lock, and sound.

## Make the assets

Make exactly the assets the shot plans call for (see [shot types](../shots/shot-types.md): one anchor per segment, a speaker frame for lip sync, a reference still for region replaces). Create one approved **look plate**: a hero still of the location in its final
style. Make character sheets with the views and expressions the shots require,
at the scale used in previs. Generate anchor frames in scene order using these
four references, in order:

1. The previs frame: authority for camera, composition, scale and positions.
2. The approved look plate: set, lighting, grade and grain.
3. The character sheet: approved design and needed views and expressions.
4. The previous approved anchor, when one exists: continuity of hands, props and light.

The previs frame comes from the scene's one world and is checked against the
[staging sheet](../previs/staging.md); do not re-stage here. Check every anchor
against both: same sides, hands, facing, scale and who is visible. A mismatch is
fixed in the anchor, or returns to [previs](../previs/SKILL.md) if the staging
itself must change. Fidelity belongs here: this is where the final look, effect
design and composites are made.

**Scale across a sequence.** Give the generator the previous frame as the reference and
say explicitly that camera, framing, ground line and character sizes stay the same. In
a flat, side-on style (pixel art, cut-out) there is no perspective, so "further back"
reads as a character shrinking. Check the agreed size relationship in every frame
before review.

**Reflections.** Generate the reflected frame from the previs lens view, the look
plate and the character sheet, then composite it mirrored and fitted to each lens
or mirror shape, with the appropriate offset, curvature, tone and sheen. Check its
screen sides against the staging sheet's reflection row and review it before the
take.

Write the prompt naming each reference’s role and only the characters present
in this frame, their action and facing. Use verbatim prompt mode and the exact
project frame size. Approve each anchor before making the next. Give characters
contact shadows, bounce light and matching focus; sprites are placeholders.
Review each anchor beside its previs and the full set as a scene-order strip.
Keep the previs lane and a separate `guide` lane aligned inside the shot.
Place anchors, masks and other reviewable guide material on the guide lane;
its clips are not delivery picture or sound even after their material approval.
Keep the take lane separate (see [takes](../takes/SKILL.md)). Record all
references, including character sheets and the previous anchor, as individual
noted inputs with appropriate tags in the shot plan. Approval of an anchor is a materials gate, not approval of a take.
Own the materials gate: obtain approval of the look plate, sheets and anchors.

## S4 — Source material

Decide what each shot needs and where its result belongs. Import output files
with `astrid media import FILE --project P --json` and use the resulting project
media ID. Replace each fulfilled `make` entry with `media` (or an explicit
planning link), preserving its note, use and any step. Read the current plan
and write its complete updated inputs list with `timelines shots plan set`;
never discard the other inputs when adding one. Mark
material used across the scene as shared in the checklist. For a continuity
sheet, capture wardrobe, props, lighting, and eyeline as a shared reference.

| Need | Tool | Output | Destination |
| --- | --- | --- | --- |
| Reference still, anchor, look plate, character sheet | `astrid generate image --execution codex` with `--input prompt_mode=verbatim`, ordered references (`--edit` + `--ref`), the strongest `codex_model`, and the project's exact `--width/--height` | Generated image file, imported as media | Shot plan input tagged `start`, `look` or `character` as appropriate, or shared scene material in the checklist |
| Edited or composited still | the same Codex route with the source image as the first reference | Edited image file, imported as media | Shot plan input tagged `start`, `look` or `character` as appropriate, or shared scene material in the checklist |
| Region to change | `astrid media mask` | Mask media | Shot plan input tagged `mask` |
| Remove baked-in letterbox bars | `astrid media crop --remove-bars` on the source media | Cropped project media | Shot plan input tagged `source` (with range), or a reference tag as appropriate |
| Voice reference | Choose and listen to a clean reference clip | Imported audio media | Record the reference as shared scene material, or in a noted shot-plan input (tag `voice` for selected audio, `character` for a speaker video reference as appropriate) |
| Continuity across shots | Assemble a continuity sheet of agreed looks and details | Imported image media | Mark as shared scene material in the checklist; use as a reference where needed |
| Silent reaction | Make a 24 fps source clip from the still with a silent audio track and a matching silent WAV | Source clip and silent WAV, imported as media | Record both as scene material in the checklist |

For either image entry, resolve the creator's placement first. If S0.6 has no
placement, ask the creator to choose one and record it there. Copy the resolved
placement exactly into `--placement` (including an attached target's URL). Use
`astrid generate describe --entry ENTRY --json`
to find its writable prompt input, put the chosen value in `INPUTS.json`, and
run the following command. For the edit, include
`--edit FILE` with the source image. Resolve any refusal, then run the same
command without `--dry-run` and import the resulting image file as above.

```sh
astrid generate image --entry ENTRY --inputs-json INPUTS.json --project P --placement PLACEMENT --out outputs/ --dry-run --json
```

For the silent reaction, a prompt or ordinary audio reference does not force
silence. Until an admitted recipe covers it, author a v2 source-backed video
edit that preserves the first four frames and uses the silent WAV as fixed
audio replacement over the remaining matching span; dry-run it. Check the
delivered audio level and picture. A lossy source clip does not preserve the
original still bit for bit. Review the source-material choices with the creator
and ask for the S4 gate decision.

**Checklist:** S4.1–S4.4; gate S4. Then [Look, report, get feedback](../SKILL.md#look-report-get-feedback).
