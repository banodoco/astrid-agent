---
name: retake
description: "Retake: rework an existing scene shot by shot — new story beats, characters and dialogue — with previs, model materials and takes."
---

# Retake

Retake reworks an existing scene with the creator, shot by shot. It can add
story beats, characters and dialogue while preserving the source's visual
language. Use one project checklist for the scene and shot plans for the
shot-specific decisions, inputs and approvals. Start with [setup](setup/SKILL.md).
The existing document kind `h3_av.recast-checklist` remains the accepted kind.

## Stages

| Stage | Goal | Workstreams | Ends with |
| --- | --- | --- | --- |
| 1. Creative alignment | Agree the story and how every new beat is covered | [setup](setup/SKILL.md), [story](story/SKILL.md), [previs](previs/SKILL.md) | The creator approves the full cut (previs + scratch voice) |
| 2. Guidance assets | Make everything the video model needs | [shots](shots/SKILL.md), [materials](materials/SKILL.md), [voice](voice/SKILL.md) | Shot plans complete; look plate, sheets, anchors and main words approved |
| 3. Generation | Make the takes | [takes](takes/SKILL.md) | Each changed shot has an approved take |
| 4. Edit | First-pass edit, then picture lock | [finish](finish/SKILL.md) | Picture lock with the main words |
| 5. Audio finish and delivery | SAM Audio clean-up, sound design, music, mix; deliver | [finish](finish/SKILL.md) | Delivery approved |

In stage 2, start from each shot's answers and [shot types](shots/shot-types.md):
they give the method, the assets and any splitting. Materials and voice then run
in parallel.

## Non-negotiables

- Keep real people as real footage or approved takes. New shots can show hands,
  props, new characters and places; reuse existing coverage for reactions and
  lines. Record rights and consent for each real person's likeness and voice.
- Match the source's cinematography: framing, lens feel, angles, motifs, light,
  grade and grain. New action should feel covered by the original scene.
- Reopen the same checklist document, never duplicate it for a scene. Keep
  creator decisions in its feedback log and take approvals in shot plans.
- Use clean original plates, not an already-processed cut.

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
| Find source, permissions, references and checklist | [Setup](setup/SKILL.md) |
| Script, scratch voice, full cut and creative alignment | [Story](story/SKILL.md) |
| Block and splice new beats into the full cut | [Previs](previs/SKILL.md); [playbook](previs/playbook.md) |
| Map cuts, plan shots and choose methods | [Shots](shots/SKILL.md) |
| Prepare look plate, sheets, masks and anchors | [Materials](materials/SKILL.md) |
| Record and approve main words | [Voice](voice/SKILL.md) |
| Generate, inspect and approve takes | [Takes](takes/SKILL.md) |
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
