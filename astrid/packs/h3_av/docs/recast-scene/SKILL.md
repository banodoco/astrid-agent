---
name: recast-scene
description: Plan and review a scene with replaced characters or dialogue, shot by shot.
---

# Recast and re-voice a scene

Work a scene with the creator from its checklist: the checklist tracks what is
done and decided, and this guide says how to do each stage. After every
meaningful change, look and report, then ask at the chosen cadence (see [Look,
report, get feedback](#look-report-get-feedback)); [Gates](#gates) need the
creator's explicit yes.

## S0 — Start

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
checklist item S0.7.

**Record the brief.** At creation, record the creator's brief (exact words,
length, cast, visual requirements and open direction) in the feedback log as
the checklist describes. When S0.5 is retained, check and record permissions
for the source footage and consent for each real person's face and voice,
including any likeness or voice use planned for the recast.

**First report.** Creating the checklist is the first project change. Before
reporting it, attempt a visual inspection of
the current source timeline: load
the [timeline visualization skill](../../../timeline/docs/visualize/SKILL.md),
run `timelines visualize T --project P --preset overview`, and open the generated
page. Then report the timeline revision and full time range with the constructed
editor link. Ask a specific question about an open choice unless the creator
chose gates-only feedback; in that case, report the change without an S0
question. If visualization fails, state exactly what failed and what could not
be checked; still report the change without implying you visually reviewed the
scene.

**Checklist:** S0.1–S0.8. Then [Look, report, get feedback](#look-report-get-feedback).

## S1 — Sequencing

Describe the story, intended changes and what must stay exact with the creator.
Work out the script, speakers and what is shown at each moment. Build a cheap
cut on the source timeline with temporary voice and source footage or stills.
Watch and revise the order and timing together. Ask the creator to approve the
script and low-fidelity timeline revision before mapping the cut. Record the
S1 decision in the feedback log; keep open choices in the scene questions.

For a low-fidelity cut, use the timeline skill's [Open and edit](../../../timeline/docs/SKILL.md#open-and-edit) quick start: `Timeline.open(...)` and `tl.commit(...)` add temporary voice and source footage or stills to the source timeline. Use [timeline editing](../../../timeline/docs/editing/SKILL.md#practical) for edit operations and [visualize](../../../timeline/docs/visualize/SKILL.md) to inspect the cut.

**Checklist:** S1.1–S1.4; ask explicitly for the S1 gate decision before S2,
even at gates-only cadence. Then [Look, report, get feedback](#look-report-get-feedback).

## S2 — Map the cut and structure

Look at the approved timeline with [visualize](../../../timeline/docs/visualize/SKILL.md):
map each cut's time, picture, who is on screen, whose mouth shows, and the
words and their times. Inspect speaking cuts and details such as reflections;
use [transcripts](../../../timeline/docs/transcripts/SKILL.md) for timed words.
Note which cuts can grow and what still needs the creator's judgment.

Turn the cut into shot occurrences with the [shots skill](../../../timeline/docs/shots/SKILL.md).
Find reused shots: occurrences share a stored shot and its plan, so decide which
need independent shots and plans because their intended changes differ. For each
shot write a [shot plan](../../../timeline/docs/shots/SKILL.md#shot-plans) with
the on-screen people, line label, intent, check and inputs (references, masks
and voice slice as available). The `line` is a label; put the actual script in
the shot's `voiceover_script` text. For a redub, choose its prompt from the
actual script and intended edit, not the label.

Use `timelines visualize T --project P --revision-id A --preset overview`
to map the approved cut. Keep A as the approved picture being inspected. Write
each shot plan with `timelines shots plan set SHOT --project P --timeline T
--json-file PLAN.json --json`; each successful write returns the revision that
contains that plan. After all writes, use the `data.revision_id` from the last
successful plan write (B) to read the complete set with
`timelines shots plan list --project P --timeline T --revision-id B`. Do not
list at A: plan writes create new revisions, so A does not contain them. The
[shots skill](../../../timeline/docs/shots/SKILL.md#shot-plans) documents the
plan fields and commands.

**Checklist:** S2.1–S2.4. Then [Look, report, get feedback](#look-report-get-feedback).

## S3 — Choose a method

For each shot choose the smallest change that serves the cut. First ask whether
anything changes; if not, keep it. If speech is heard but the mouth is unseen,
use voice over. For a visible speaker, prefer continuation when real talking
footage exists and the cut can grow; use a mouth mask and fixed audio when the
filmed frames must stay. Add a region edit for other changes. Extend footage
when words need more time, or animate a still when that is the available picture.
Combine methods as needed, except `K` must stand alone. Prefer preserving real
performance and reuse the same character and voice references across shots.

| Method | Use when | Why | Risk | Ask the creator | Next action or recipe |
| --- | --- | --- | --- | --- | --- |
| **V** — voice over | Speech is heard without the speaker's mouth on screen | Picture can stay while the voice changes | Words or timing may not fit the cut | Does the line belong over this picture? | Make and place the voice in S5. A V-only shot keeps its picture and uses the reviewed voice recording as its take in S6; it needs no picture recipe, mask or generation. |
| **LC** — lip sync by continuation | Real talking footage exists and the cut can grow | Keeps the filmed lead-in and extends the performance | Extra words, a repeated lead-in or a change in likeness | Can this cut grow, and does the performance feel right? | Inspect `h3:continuation`. |
| **LM** — lip sync by mask | New speech must fit the real shot's frames | Preserves the rest of the filmed performance | Mask edges, sync or a clipped last word | Does the mouth and voice feel right in this length? | Inspect the resolved prompt in `h3:shot-fixed-audio-redub`; if the shot's `line` label does not itself guide the edit, use `h3:fixed-audio-redub` with an explicit prompt from `voiceover_script`. |
| **R** — region replace | A reflection, object or other region must change | Protects footage outside the mask | Mask or reference may fail across motion | Is the replacement right throughout the shot? | Inspect `h3:regional-mask`; use separate passes if needed. |
| **M** — still to motion | A still or design frame must move | Makes a new beat from available picture | Motion or sound may be unwanted | Is the movement appropriate? | For a silent reaction use the [S4 workaround](#s4--source-material); otherwise inspect `h3:first-frame-via-still`. |
| **E** — extend | Real footage is too short for the words or beat | Adds time while retaining a captured prefix | Continuity and timing may drift | How much can the cut grow? | Inspect `h3:continuation`. |
| **K** — keep | Nothing in the shot changes | Preserves the original | A needed change may be missed | Is this shot ready as it is? | Record `method=K`; no take is needed. |

For a replacement performance, also consider `h3:character-swap`. Discover and
inspect recipes with `astrid generate templates list` and `astrid generate templates
show h3:NAME`; follow the [H3 guide](../SKILL.md#choose-a-recipe) to fill them.
For a speaking shot without real footage, first consider extending the nearest
real footage of the speaker, then change the mouth or regions as needed; discuss
the tradeoff with the creator.

Examples: keep an unchanged logo as `K`; put a line over a hand shot as `V`;
continue a real close-up for a new line and replace its lens reflection as
`LC,R`. In the last choice, continuation alone leaves the old reflection: run
the region pass on that result and check both changes. Record methods, intent,
check, inputs and `status=planned` in each shot plan, including `K`. One candidate
take must cover **every** planned method before `take_ready` or approval; record
its verified `covers` in the plan. Review the S3 choices with the creator and
ask for the gate decision.

**Checklist:** S3.1–S3.2; gate S3. Then [Look, report, get feedback](#look-report-get-feedback).

## S3b — New shots: block the world, then match the cinematography

Use this when the recast adds beats the source never filmed (a new character
action, a transformation, a chase out of the room). Skip it when every shot
is an edit of existing footage.

**Block the scene as a world first.** Build a minimal Three.js world of the
source location with the [world authoring guide](../../../rendering/docs/references/worlds-authoring.md):
the real room's layout at real scale (furniture, practical lights, where each
person sits), plain stand-ins for people and props, and the new action as
time-driven events. Author the new beats as shots inside that one world, so
screen direction, eyelines, scale and continuity hold across every new angle.
Keep the stand-ins plain: the world fixes geometry and timing, not looks.
Render it on the scene's timeline in place of the beats it covers
(`astrid timelines import-scene`) and review the whole cut, not the
world alone. Revise blocking before generating anything.

**Match the source's cinematography.** Before writing a new shot, study how
the source covers similar moments, then state the match in the shot plan:
aspect ratio and lens feel, the angle family the editors return to,
recurring motifs (a repeated insert, a reflection shot, a push-in), grade,
grain and lighting direction. Prefer the source's own grammar for the twist:
cut to the angle the original would use and change what happens in it.

**Make each new frame from two references.** Generate the keyframe for a new
shot from its world frame (camera, composition, positions) and the approved
character or mascot reference sheet (design), using `astrid generate image`
with the strongest available model. Describe the source's grade and lens in
the prompt. Insert characters physically: contact shadows, bounce light,
matching focus. Pasting a flat sprite over a plate reads as an overlay; use
it only as a placeholder.

**Work reflections and points of view out physically.** A reflection shows
what is in front of the reflecting surface, from that surface's position, so
derive it rather than guess it. Put a camera in the blocking world where the
eyes or lens are, aim it where the person is looking at that moment, and
render that view. Place cut-outs of the characters where they actually stand
in that view, turned the way they face it, and check that what should be gone
is gone (a person who has left, shrunk or moved). Generate the real frame from
that mock-up plus the character sheet, then composite it into the surface:
mirrored, fitted to each lens or mirror shape (both lenses, slightly offset),
toned down and curved like the surface, with a sheen on top. Review that frame
before the take.

**Anchor frames: one reference recipe for every new shot.** Generate each new
shot's anchor frame (the still a motion take starts from) from the same ordered
references, in verbatim prompt mode so the image tool receives your prompt
unchanged:

1. The shot's previs frame from the blocking world: camera, lens, layout,
   positions, scale and facing. It is the authority on geometry.
2. The approved look plate: one hero still of the location in its final style
   (set dressing, lighting, grade, grain), the same image for every shot.
3. The character sheet: each character's approved design, including the views
   the shot needs (front, side, the right expression), at the scale used in
   the previs.
4. The previous approved anchor frame in scene order, for continuity of hands,
   props and light.

Write the prompt yourself: state the role of each reference, then describe
only what is in this frame (characters present, their action and facing),
never characters from neighbouring shots. Generate in scene order; approve
each anchor before generating the next, since it becomes reference 4. Request
the project's exact frame size so anchors drop into the cut without bars.

**Review anchors with their previs.** Present each anchor beside its previs
frame, and the whole set as a strip in scene order, so drift in camera, scale,
facing or set is visible at once. Keep both on the scene timeline: the previs
render on one track and the anchors (as stills, then takes) on the track
above, aligned shot for shot, and use `timelines visualize` to compare them.
Record the previs frame, the look plate and the anchor in the shot plan's
`inputs.references`.

**Keep real people as real footage.** New shots show hands, props, new
characters and places, not new images or speech of the source's actors;
reuse their existing coverage (or approved recast takes) for reactions and
lines, with voice over when the mouth need not move. Any new likeness or
voice of a real person needs the consent recorded in S0.5.

**Use the original plates.** For an edited shot, trim the clean source plate
from the full scene (`astrid media trim`) rather than reworking an earlier
processed version that already has changes baked in.

**Review as the whole film.** After each pass, render the full timeline and
look at its contact sheet; judge sequencing, screen direction, frame size
consistency and what each cut communicates, then revise.

## S4 — Source material

Decide what each shot needs and where its result belongs. Import output files
with `astrid media import FILE --project P --json` and use the resulting project
media ID. Attach shot-specific material with `timelines shots plan set`; mark
material used across the scene as shared in the checklist. For a continuity
sheet, capture wardrobe, props, lighting, and eyeline as a shared reference.

| Need | Tool | Output | Destination |
| --- | --- | --- | --- |
| Reference still | `astrid generate image --entry image/qwen_image_2512` with a prompt | Generated image file, imported as media | Shot plan `inputs.references`, or shared scene material in the checklist |
| Edited or composited still | `astrid generate image --entry edit/qwen_image_edit` with a prompt and the source image via `--edit FILE` | Edited image file, imported as media | Shot plan `inputs.references`, or shared scene material in the checklist |
| Region to change | `astrid media mask` | Mask media | Shot plan `inputs.masks` |
| Remove baked-in letterbox bars | `astrid media crop --remove-bars` on the source media | Cropped project media | Use as the shot source or attach as `inputs.references` |
| Voice reference | Choose and listen to a clean reference clip | Imported audio media | Record the reference as shared scene material, or in the shot plan `inputs.references` |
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

**Checklist:** S4.1–S4.4; gate S4. Then [Look, report, get feedback](#look-report-get-feedback).

## S5 — Voice track

Get the whole performance first, then retime cuts to the words rather than
truncating a line to fit. Listen to the performance and select the voice media
and ranges for each shot in `inputs.voice`; a long recording can be sliced, or
a voice-led continuation can supply the performance. Reference stills and the
work needed to get the voice can happen before this gate. For a V-only shot,
review the selected line over its unchanged picture, then record that selected
audio as the shot's take during S6. Ask the person to approve the voice track
and timing before making final picture takes.

For a creator-supplied or recorded performance, import it with
`astrid media import FILE --project P --json`. Use the timeline skill's
[Open and edit](../../../timeline/docs/SKILL.md#open-and-edit) `Timeline.open`
and `tl.commit(...)` path to place the whole performance on an audio track;
record each shot's selected media and source-file range with
`timelines shots plan set SHOT --project P --timeline T --set
inputs.voice.media=MEDIA_ID --set inputs.voice.range=START,END` (see the
[shots guide](../../../timeline/docs/shots/SKILL.md#shot-plans)).

**Checklist:** S5.1–S5.2; gate S5. Then [Look, report, get feedback](#look-report-get-feedback).

## S6 — Takes

Work in scene order, one shot at a time. First check its planned method. For
`K`, record the unchanged shot in its shot plan and skip the remaining steps:
there is no recipe, voice-slice inspection, dry run, take or take approval.
For a V-only shot, keep the picture unchanged. Inspect the selected audio from
`inputs.voice.media` over the planned picture and timing, then record it as a
take with its selected source range and `covers=["V"]`; no recipe, mask,
generation dry run or GPU is involved. Get explicit take approval and set
`status=approved` in the shot plan. The take may contain a media ID without a
generation ID. For example, use
`timelines shots plan set SHOT --project P --timeline T --add-take
'{"media":"<voice media id>","range":[START,END],"covers":["V"]}'
--set status=approved`. If rejected, leave the shot unapproved
(`status=in_progress` or `take_ready`); `plan list` reports it in
`not_approved` until an approved take is recorded.

For other changed shots, then:

1. Select the actual occurrence and cut, source range, whether the cut can grow,
   and whether a continuation's lead-in belongs in it.
2. Choose the appropriate recipe with the [H3 shot guide](../SKILL.md). Inspect
   its holes with `astrid generate templates show` and record required values and
   their sources in the shot plan. For redubs, check the resolved prompt before
   continuing: `h3:shot-fixed-audio-redub` takes it from the shot's `line`, while
   the script is stored separately in `voiceover_script`. If that line is only
   a label, use `h3:fixed-audio-redub` and fill `prompt` explicitly from the
   intended script/edit; keep the selected `inputs.voice.media` and
   `inputs.voice.range` as the voice and slice. The guide owns request-building.
3. Inspect mask edges across the shot and listen to the chosen voice slice.
   Check that it fits, including the last word and syllable. Dry-run the filled
   recipe and resolve named refusals before making a take.
4. Inspect the take across the changed region and listen for the exact words,
   voice and sync. Check the final syllable, picture and cut boundaries. Record
   the take and its verified method coverage in the shot plan; keep the shot in
   progress until a take covers every planned method. A combined-method take
   must cover every planned method. A changed-shot take requires the person's
   explicit approval in its shot plan, regardless of feedback cadence. At
   assembly, trim a continuation's lead-in if the
   preceding line already plays, so it is not heard twice.

**Checklist:** S6.1–S6.2. Inspect and report each shot; get explicit approval
for each changed-shot take in its shot plan. Then [Look, report, get feedback](#look-report-get-feedback).

## S7 — Edit

Assemble the approved takes in the source timeline, preserving its intended
order and cut points unless the creator approves a change. Match the picture
to the project (resolution, frame rate, aspect ratio, colour treatment and
grain); check every join for continuity, including screen direction, eyelines,
lighting, framing and motion. Look at the edited timeline, then inspect the
shot plans:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines shots plan list --project P --timeline T
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines visualize T --project P --preset overview --shot-plans
```

Resolve every `unplanned`, `invalid` and `not_approved` item before edit lock.
Show the creator the revised cut
and ask for explicit approval of the named revision before edit lock. The S5
voice gate protects making final picture takes; edit lock follows assembly
and protects the sound pass.

**Checklist:** S7.1–S7.4; gate S7. Then [Look, report, get feedback](#look-report-get-feedback).

## S8 — Sound

After edit lock, make the replacement dialogue intelligible and coherent with
the scene. Route each line to exactly one audible dialogue source:

| Line | Audible dialogue | Mute or remove | Bed |
| --- | --- | --- | --- |
| `V`, including V with a picture-only method such as `R` | The approved selected recording from `inputs.voice.media` and range | S1 guide or temporary voice on this line; embedded take-video audio if picture output is used | Retain the intended scene bed |
| Redub or continuation with a replacement performance | The approved take's audio | S1 guide or temporary voice, superseded S5 recording, and embedded take-video audio when take audio is separate | Retain the intended scene bed |

Before considering SAM Audio, inspect the bundled workflow's
declared inputs with `astrid generate describe FILE --json`, then choose the
original scene audio file yourself. The bundled
[`sam-audio-separation.api.json`](../workflows/sam-audio-separation.api.json)
workflow has one `LoadAudio` input (`input.wav`) and a text `description` on
`SAMAudioTextSeparator`; it has no take-audio/reference input. To separate a
sound from the original, supply that original audio and a description such as
`man speaking`, following the inspected workflow inputs. Use this only after
a dry run on the creator's own placement:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate workflow FILE --placement TARGET --inputs-json INPUTS.json --dry-run --json
```

The workflow saves `audio/sam_residual` (everything except the described
sound) and `audio/sam_target` (the isolated described sound). Use residual as
the scene bed. The target is the isolated sound from the original, for
inspection; it is not the replacement take. For redubs, use the approved
replacement take's own audio as the dialogue and mute the take video's
embedded audio when that audio is placed separately. Record readiness exactly:
blocked,
unreachable, and unresolved-model are distinct outcomes, and retain the
reported issues. In particular, the pinned fixture leaves
`facebook/sam-audio-large` unresolved; do not describe that as ready or claim
a live SAM result. Live proof remains unproven here; see [Plan 56 WS-L](https://github.com/banodoco/astrid-dev/blob/main/plans/56-workflow-setup/tasks.md#L39), the owner-run live separation with target and residual outputs.

Listen for residual speech in the bed, missing or surviving words in the
isolated target, dialogue level, room tone, and audible seams at every edit.
For example, loop a residual bed to the edit duration, then crossfade adjacent
bed segments with FFmpeg and listen across the join:

```sh
ffmpeg -stream_loop -1 -i residual.wav -t DURATION -c:a pcm_s16le bed-loop.wav
ffmpeg -i bed-a.wav -i bed-b.wav -filter_complex "[0:a][1:a]acrossfade=d=0.5:c1=tri:c2=tri[out]" -map "[out]" bed-crossfaded.wav
```

Choose music and sound effects only when they support the scene and are
cleared for use. The generation pack's `Generate Audio` action currently
supports music; its SFX mode is reserved and not implemented. Generate SFX
through a separate pack only if one is installed. Ask for explicit approval
of the named mixed revision at the mix gate before final review.

**Checklist:** S8.1–S8.3; gate S8. Then [Look, report, get feedback](#look-report-get-feedback).

## S9 — Final review and delivery

Review the complete named revision from beginning to end in the App. Check
that the picture, dialogue, music and effects work together, that no source
audio is doubled, and that words, levels, cuts and continuity hold through
the ending. If the creator cannot use the App or asks for a render, first run
`timelines list --project P --json` and record the timeline's version V. Then
run `timelines status T --project P --json` and confirm `data.current_head` is
the revision to review (A). If A is the head, render with
`timelines render T --project P --expected-version V --wait --json`. The
expected-version pin fails before admission if the timeline changes; after a
successful render, verify its receipt/provenance names A as
`parent_revision_id` before reporting that it shows A. See the [render guide](../../../rendering/actions/render/STAGE.md).

If A is older than the current head, there is no direct historical-revision
render command. First inspect existing successful render receipts for T; report
an artifact only if its receipt proves `parent_revision_id` is A. If no such
artifact exists, explain that the requested
historical revision cannot be rendered directly and ask how the creator wants
to proceed. Do not duplicate the timeline: a duplicate cannot provide the
requested exact-A render and would leave an unrelated timeline behind. Do not
substitute the current head. A render is exact only when its receipt confirms
`parent_revision_id` is A.
Ask for explicit approval of
the named final revision (or rendered media ID); silence is not approval.
Record delivery destination and the delivered revision or media ID; agree its
format, aspect ratio, platform, and destination, add captions if wanted, and
archive the approved revision.

**Checklist:** S9.1–S9.4; gate S9. Then [Look, report, get feedback](#look-report-get-feedback).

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

## Look, report, get feedback

Follow the timeline skill's [Look and report](../../../timeline/docs/SKILL.md#look-and-report), which builds the editor link. Use its localhost link only when the person is on the same machine. Look at and listen to the changed range first. Report what changed, what you checked or could not check and why, the revision and time range, and the link. For checklist creation, give the current revision and full range. A reference, voice slice or take not yet on the timeline goes in a review cut or a preview tied to its media ID. Render when asked, or when the person cannot or would rather not use the App, using S9's route, and say which revision the render shows.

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
