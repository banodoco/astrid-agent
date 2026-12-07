---
name: retake-run
description: "Run a Retake scene: the stages, reviews and gates, starting and closing a scene, and the project checklist."
---

[Retake](../SKILL.md) › Run

# Retake run

The overall process for one scene: start it ([S0](#s0--start)), work through
the five stages, pass each review and gate, then close out
([S10](#s10--close-out)). Track the scene in one project
[checklist](checklist.md); shot-specific decisions, inputs and approvals belong
in shot plans.

## Stages

| Stage | The question it answers | Go to | Ends with |
| --- | --- | --- | --- |
| 1. Creative alignment | What will it look and sound like? Agreed between the creator and you | [S0 — Start](#s0--start), then [align](../align/SKILL.md): [story](../align/story/SKILL.md), [previs](../align/previs/SKILL.md) | The creator approves the full cut (previs + scratch sound) |
| 2. Guidance assets | What exactly does the model need to make each shot like that? | [prepare](../prepare/SKILL.md): [shots](../prepare/shots/SKILL.md), [materials](../prepare/materials/SKILL.md) and its [stills](../prepare/materials/stills/SKILL.md), [voice](../prepare/voice/SKILL.md) | Shot plans complete; look plate, sheets, anchors and main words approved |
| 3. Generation | Does each take match what was agreed? | [generate](../generate/SKILL.md) | Each changed shot has an approved take |
| 4. Edit | First-pass edit, then picture lock | [edit](../edit/SKILL.md) | Picture lock with the main words |
| 5. Audio finish and delivery | SAM Audio clean-up, sound design, music, mix; deliver | [audio](../edit/audio/SKILL.md) | Delivery approved |

Each stage answers one question. Spend only what that question needs: work that
does not change the answer belongs to a later stage, and an error the answer
depends on must be fixed now, however small. Each stage hands the next a
definition, not just media, and the next stage checks its output against it.
What a stage must decide, make and pass is in that stage's doc.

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

## S0 — Start

Find the **clean original source plates** in project media and trim the needed
ranges with `astrid media trim`; never rework an already-processed cut. Gather
character and brand references, such as an approved mascot sheet, and record
their media IDs. Verify rights and consent for real people; these are required,
not optional. Record the brief, budget and placement in the single checklist.

**Find or make the checklist.** Resolve the project and timeline first: use
`astrid projects list` and
`astrid timelines list --project P`; ask if more than one fits. Then use
`astrid documents list --project P --kind h3_av.recast-checklist`. Copy each
`document_id` exactly from the list or show response; do not retype or
reconstruct it. Show the listed documents with `astrid documents show ID
--project P` and reopen the one for this scene; do not create a duplicate. If
show returns `not_found`, list again and check the exact ID before you create
anything. Only if the verified list has no checklist for this scene, copy the
installed `checklist.md` template to a new local file, title it with the scene
name and fill in the project and timeline. Create it once with
`astrid documents create --project P --kind h3_av.recast-checklist --file FILE`.
Record the returned document ID in its header: check it out to a separate,
new working path with `astrid documents checkout ID --project P --file WORK`,
edit it, then save with `astrid documents checkin WORK`. Keep the working file
and its adjacent `.astrid.json` sidecar together until check-in succeeds. On a
conflict, preserve that copy, check out the current document to another new
path and reconcile before checking in. At each session start, show the same
document again and use a fresh checkout for changes.

**Bring in the footage.** Import source footage not already in project media
with `astrid media import FILE --project P --json`; record its media ID with
the checklist.

**Record the brief.** At creation, record the creator's brief (exact words,
length, cast, visual requirements and open direction) in the feedback log as
the checklist describes. Check and record permissions
for the source footage and consent for each real person's face and voice,
including any likeness or voice use planned for the recast.

**First report.** Creating the checklist is the first project change. Before
reporting it, attempt a visual inspection of
the current source timeline: load
the [timeline visualization skill](../../../../timeline/docs/visualize/SKILL.md),
run `timelines visualize T --project P --preset overview`, and open the generated
page. Then report the timeline revision and full time range with the constructed
editor link. Ask a specific question about an open choice unless the creator
chose gates-only feedback; in that case, report the change without an S0
question. If visualization fails, state exactly what failed and what could not
be checked; still report the change without implying you visually reviewed the
scene.

**Checklist:** S0.1–S0.8. Then [Look, report, get feedback](#look-report-get-feedback).

Next: [align](../align/SKILL.md), stage 1.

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

Setup ([S0](#s0--start)) records the clean media IDs, scene brief, permissions and reference
assets. Story supplies a cut with scratch words; previs supplies the world,
shot names, time ranges and frames in that cut. Shots maps each occurrence and
chooses its method. Materials supplies approved look and character references
and anchors; voice supplies the approved words and their source ranges.

Takes ([generate](../generate/SKILL.md)) records coverage and explicit approval
for each changed shot. [Edit](../edit/SKILL.md) assembles those approvals with
the main words and locks picture; [audio](../edit/audio/SKILL.md) then works with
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
anchors; voice owns the main words; takes ([generate](../generate/SKILL.md)) owns each
changed-shot approval; [edit](../edit/SKILL.md) owns picture lock; and
[audio](../edit/audio/SKILL.md) owns the audio mix and final delivery. Setup
([S0](#s0--start)) owns establishing the checklist, clean sources, rights and consent before dependent work starts.

## Working rhythm

After every pass, render the whole film with Astrid and inspect its contact
sheet with `timelines visualize T --project P --view contact`. Review the
full cut, scratch or main audio, sequencing, screen direction, framing and
continuity. Use the [render guide](../../../../rendering/actions/render/STAGE.md)
and [visualize guide](../../../../timeline/docs/visualize/SKILL.md); report any
failure and what could not be checked. Then look, report and get feedback.
Each workstream owns its gate and records the explicit decision on the named
revision or media; later changes reopen any affected gate.

## Look, report, get feedback

Follow the timeline skill's [Look and report](../../../../timeline/docs/SKILL.md#look-and-report), which builds the editor link. Use its localhost link only when the person is on the same machine. Look at and listen to the changed range first. Report what changed, what you checked or could not check and why, the revision and time range, and the link. For checklist creation, give the current revision and full range. A reference, voice slice or take not yet on the timeline goes in a review cut or a preview tied to its media ID. Render when asked, or when the person cannot or would rather not use the App, using the [delivery route](../edit/audio/SKILL.md#s9--final-review-and-delivery), and say which revision the render shows.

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

## S10 — Close-out

Record the approved revision A and delivery media ID in the checklist, close
any remaining notes with their outcome, and check in the project document
with `astrid documents checkin WORK`. Read the approved revision's shot plans
with `timelines shots plan list --project P --timeline T --revision-id A`; do
not write shot plans after final approval. They are already stored in A. Run
`timelines status T --project P --json` before and after check-in to confirm
`data.current_head` remains A. Make no timeline commit during close-out:
record approval and delivery in the checklist only. Retain the document
for the next session so work can resume without duplicating the scene
checklist. Record what the skill got wrong and what you fixed, or file an
issue for anything left unresolved.

**Checklist:** S10.1–S10.3. Then [Look, report, get feedback](#look-report-get-feedback).

Back to [Retake](../SKILL.md).
