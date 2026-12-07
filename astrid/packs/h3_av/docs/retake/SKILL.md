---
name: retake
description: "Retake: rework an existing scene shot by shot — new story beats, characters and dialogue — with previs, model materials and takes."
---

# Retake

Retake reworks an existing scene with the creator, shot by shot. It can add
story beats, characters and dialogue while preserving the source's visual
language. Use one project checklist for the scene and shot plans for the
shot-specific decisions, inputs and approvals. Start with [setup](run/SKILL.md).
The existing document kind `h3_av.recast-checklist` remains the accepted kind.

## Stages

| Stage | The question it answers | Workstreams | Ends with |
| --- | --- | --- | --- |
| 1. Creative alignment | What will it look and sound like? Agreed between the creator and you | [setup](run/SKILL.md), [story](align/story/SKILL.md), [previs](align/previs/SKILL.md) | The creator approves the full cut (previs + scratch sound) |
| 2. Guidance assets | What exactly does the model need to make each shot like that? | [shots](prepare/shots/SKILL.md), [materials](prepare/materials/SKILL.md), [edit](prepare/materials/stills/SKILL.md), [voice](prepare/voice/SKILL.md) | Shot plans complete; look plate, sheets, anchors and main words approved |
| 3. Generation | Does each take match what was agreed? | [takes](generate/SKILL.md) | Each changed shot has an approved take |
| 4. Edit | First-pass edit, then picture lock | [finish](finish/SKILL.md) | Picture lock with the main words |
| 5. Audio finish and delivery | SAM Audio clean-up, sound design, music, mix; deliver | [finish](finish/SKILL.md) | Delivery approved |

Each stage answers one question. Spend only what that question needs: work that
does not change the answer belongs to a later stage, and an error the answer
depends on must be fixed now, however small. Each stage hands the next a
definition, not just media, and the next stage checks its output against it.

### Stage requirements

**1. Creative alignment: what will it look and sound like.**

- *Decides:* the order and timing of every beat; what each shot shows (framing,
  who is in it, that the subject can be seen); where everything is (which hand
  holds what, screen direction, eyelines); where each line and sound lands.
- *Make:* one 3D world of the scene, a staging sheet, previs shots rendered from
  that world, scratch voice and sound cues, all in the full cut. See [previs](align/previs/SKILL.md).
- *Enough:* stand-ins, sprites, flat light, a plain scale-down for a shrink, a
  reflection rendered from the world inside a lens-shaped mask. If the creator
  can tell what happens, where, when and to what sound, it is enough.
- *Do not spend on:* final look, compositing, particle or light effects,
  mattes, generated images. If an effect's timing or staging is the question,
  block it simply; its design is stage 2.
- *Must pass before each review:* no frame pops (no shot shorter than 3
  frames), every camera on the agreed side of the line, every subject visible
  and readable in its shot, every sound cue on its event. These are checked by
  machine, not by the creator.
- *Hands on:* the approved cut, the world (versioned), the staging sheet, and for
  each new shot its name, world-time range, a frame and its sound cues.

**2. Guidance assets: what the model needs.**

- *Decides:* the final look and every input to each take: method, anchors,
  references, masks, voice slices.
- *Make:* start from each shot's answers and [shot types](prepare/shots/shot-types.md),
  which give the method, the assets and any splitting; then, with materials and
  voice in parallel, the look plate, character sheets, one anchor per segment,
  masks, reflection composites and main words. The previs frame from the same world is the first
  reference for every new-picture anchor; do not re-stage a shot here.
- *Enough:* model-ready inputs; this is where fidelity belongs.
- *Must pass:* each anchor matches its previs frame and the staging sheet (same
  sides, hands, facing, scale); the strip of anchors in scene order is continuous.
  A disagreement is fixed in the anchor, or returns to stage 1, never left in.
- *Hands on:* complete shot plans that a session can run without asking.

**3. Generation: does each take match.**

- *Decides:* which take is used for each changed shot.
- *Make:* takes from the shot plans only. A take that needs a new decision
  about story, staging or look goes back to the stage that owns it.
- *Must pass:* the take against its anchor and staging sheet (sides, hands,
  facing, who is visible), the words and sync where it speaks, and the cut
  boundaries. Judge picture, not the model's invented background sound.

## Workstreams

Each workstream is its own skill. Open the one the current stage names.

| Workstream | Stage | What it does |
| --- | --- | --- |
| [setup](run/SKILL.md) | 1 | Project, source, checklist and the creator's placement and consent |
| [story](align/story/SKILL.md) | 1 | New beats, characters and lines, agreed with the creator |
| [previs](align/previs/SKILL.md) | 1 | One 3D world, the staging sheet and previs shots in the full cut |
| [shots](prepare/shots/SKILL.md) | 2 | One shot plan per shot: method, inputs, check |
| [materials](prepare/materials/SKILL.md) | 2 | The asset list, base references, look plate, character sheets and anchors |
| [edit](prepare/materials/stills/SKILL.md) | 2 | Every still made or changed with Ideogram V4.6 Edit: anchors from previs frames, and masked edits of source plates |
| [voice](prepare/voice/SKILL.md) | 2 | The voice and main words |
| [takes](generate/SKILL.md) | 3 | Motion takes from approved anchors |
| [finish](finish/SKILL.md) | 4 and 5 | Edit, picture lock, sound, mix, delivery |

## Non-negotiables

- Keep real people as real footage or approved takes. New shots can show hands,
  props, new characters and places; reuse existing coverage for reactions and
  lines. Record rights and consent for each real person's likeness and voice.
- Match the source's cinematography: framing, lens feel, angles, motifs, light,
  grade and grain. New action should feel covered by the original scene.
- Reopen the same checklist document, never duplicate it for a scene. Keep
  creator decisions in its feedback log and take approvals in shot plans.
- Use clean original plates, not an already-processed cut.
- Start every character from its approved design. Find the owner's approved
  character sheet (the brand or project assets) before making anything, and use
  clean cut-outs of its views as the base reference. Previs sprites, older art
  and model-drawn versions are stand-ins, never references.

## Flow and loops

Clean plates → story cut → previs → shot plans → materials → voice → takes →
picture lock with main words → audio finish → delivery. The artifacts travel
with their IDs, ranges and decisions in the checklist and shot plans.

Story and previs loop until the creator approves the full cut, including
previs and scratch audio. Once aligned, materials and voice can proceed in
parallel; their approved outputs feed takes. Any story change discovered later
returns to story and reopens affected gates. Skip previs only when every shot
is an edit of existing footage; retain the same whole-cut review.

### Handoffs

Setup records the clean media IDs, scene brief, permissions and reference
assets. Story supplies a cut with scratch words; previs supplies the world,
shot names, time ranges and frames in that cut. Shots maps each occurrence and
chooses its method. Materials supplies approved look and character references
and anchors; voice supplies the approved words and their source ranges.

Takes records coverage and explicit approval for each changed shot. Finish
assembles those approvals with the main words, locks picture, then works with
SAM Audio clean-up and the mix and delivers the approved result. Record each
handoff in the existing checklist or the relevant shot plan so another session
can resume it without reconstructing decisions.

### What each review establishes

Creative alignment establishes the story, timing and coverage of the full cut;
scratch voice is enough there. Shot-method approval establishes how each shot
will be made. Materials approval establishes the visual references before takes.
Voice approval establishes the main words and their timing. Picture lock uses
those words and approved takes; the subsequent mix resolves the sound against
that locked picture. Delivery approval names the finished revision or media.
The checklist points to each decision, so a change can be traced to the gate
it reopens.

## Working rhythm

After every pass, render the whole film with Astrid and inspect its contact
sheet with `timelines visualize T --project P --view contact`. Review the
full cut, scratch or main audio, sequencing, screen direction, framing and
continuity. Use the [render guide](../../../rendering/actions/render/STAGE.md)
and [visualize guide](../../../timeline/docs/visualize/SKILL.md); report any
failure and what could not be checked. Then look, report and get feedback.
Each workstream owns its gate and records the explicit decision on the named
revision or media; later changes reopen any affected gate.

## Routing

| You are here | Read this workstream |
| --- | --- |
| Find source, permissions, references and checklist | [Setup](run/SKILL.md) |
| Script, scratch voice, full cut and creative alignment | [Story](align/story/SKILL.md) |
| Block and splice new beats into the full cut | [Previs](align/previs/SKILL.md); [playbook](align/previs/playbook.md) |
| Map cuts, plan shots and choose methods | [Shots](prepare/shots/SKILL.md) |
| Prepare look plate, sheets, masks and anchors | [Materials](prepare/materials/SKILL.md) |
| Record and approve main words | [Voice](prepare/voice/SKILL.md) |
| Generate, inspect and approve takes | [Takes](generate/SKILL.md) |
| Lock picture, finish sound, deliver and close | [Finish](finish/SKILL.md) |

## Look, report, get feedback

Follow the timeline skill's [Look and report](../../../timeline/docs/SKILL.md#look-and-report), which builds the editor link. Use its localhost link only when the person is on the same machine. Look at and listen to the changed range first. Report what changed, what you checked or could not check and why, the revision and time range, and the link. For checklist creation, give the current revision and full range. A reference, voice slice or take not yet on the timeline goes in a review cut or a preview tied to its media ID. Render when asked, or when the person cannot or would rather not use the App, using the [finish delivery route](finish/SKILL.md#s9--final-review-and-delivery), and say which revision the render shows.

Ask a specific question about the result at the cadence recorded in the
checklist: after every change by default, or at the moments the person chose.
Gates are the exception to cadence; see [Gates](#gates). Gates-only means no
optional questions between gates; you still look and report. Record answers
in the checklist's feedback log as it describes; take approvals belong in the
shot plan.

If the creator wants this cadence for later scenes in the project, read
`astrid preferences project --project P`, check it out with
`astrid preferences checkout --scope project --project P --file FILE`, add the
cadence, save with `astrid preferences checkin FILE` and re-read to confirm;
copy it into each new scene checklist. Otherwise it applies to this scene only.

## Gates

A gate is signed only when the person explicitly says yes to a named revision
or media ID; silence is not approval. This applies even when cadence is
gates-only. Record who, when, the revision or media
ID, range and whether it was seen in the App or as a render in the feedback
log, and point the checklist's gate line to that decision. Take approval
lives only in the shot plan; use
`astrid timelines shots plan list --project P --timeline T` to see it. Changed-
shot takes need an explicit yes there; `K` shots need no take approval. A later
change that touches a signed gate reopens it:
for example, a re-timed cut reopens the cut gate, and final-review notes can
reopen edit lock or the mix. Pending optional feedback does not block work
that does not depend on it.


Gate owners: story owns creative alignment on the whole cut including previs;
shots owns method choices; materials owns the look plate, character sheets and
anchors; voice owns the main words; takes owns each changed-shot approval; and
finish owns picture lock, audio mix and final delivery. Setup owns establishing
the checklist, clean sources, rights and consent before dependent work starts.
