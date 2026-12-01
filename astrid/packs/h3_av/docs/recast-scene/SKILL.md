---
name: recast-scene
description: Plan and review a scene with replaced characters or dialogue, shot by shot.
---

# Recast and re-voice a scene

## S0 — Start

Resolve the project and timeline first: use `astrid projects list` and
`astrid timelines list --project P`; ask if more than one fits. Then use
`astrid documents list --project P --kind h3_av.recast-checklist`. Show the
listed documents with `astrid documents show ID --project P` and reopen the
one for this scene; do not create a duplicate. If none matches, copy the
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

## S1 — Sequencing

Describe the story, intended changes and what must stay exact with the creator.
Work out the script, speakers and what is shown at each moment. Build a cheap
cut on the source timeline with temporary voice and source footage or stills.
Watch and revise the order and timing together. Ask the creator to approve the
script and low-fidelity timeline revision before mapping the cut. Record the
S1 decision in the checklist; keep unresolved creative choices visible there.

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
the shot's `voiceover_script` text. Use the S2 checklist items to track the map
and plans.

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
| **V** — voice over | Speech is heard without the speaker's mouth on screen | Picture can stay while the voice changes | Words or timing may not fit the cut | Does the line belong over this picture? | Make and place the voice in S5. |
| **LC** — lip sync by continuation | Real talking footage exists and the cut can grow | Keeps the filmed lead-in and extends the performance | Extra words, a repeated lead-in or a change in likeness | Can this cut grow, and does the performance feel right? | Inspect `h3:continuation`. |
| **LM** — lip sync by mask | New speech must fit the real shot's frames | Preserves the rest of the filmed performance | Mask edges, sync or a clipped last word | Does the mouth and voice feel right in this length? | Inspect `h3:fixed-audio-redub` or `h3:shot-fixed-audio-redub`. |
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
its verified `covers` in the plan. A `K` shot needs no take. Review the S3
choices with the creator and record the gate decision in the checklist.

## S4 — Source material

## S5 — Voice track

## S6 — Takes

Notes from the scene brief for the stage author:

For each shot, in scene order:

1. Select its occurrence and cut, including whether it can grow. Note the source
   range and whether a continuation's lead-in belongs in the cut.
2. Choose the recipe: `h3:continuation` for an extension,
   `h3:character-swap` for a replacement performance,
   `h3:fixed-audio-redub` or `h3:shot-fixed-audio-redub` for a supplied voice
   slice, or an edit or reference recipe from the general guide. Inspect its
   holes with `templates show` and record the required values and their sources.
3. Inspect the actual mask edges across the shot and listen to the chosen voice
   slice. Check that it fits and includes the last word. Dry-run the filled
   recipe; correct named refusals before making a take.
4. Inspect the take across the changed region and listen for the exact words,
   voice and sync. Trim a continuation's lead-in at assembly if the preceding
   line already plays, so it is not heard twice. The owner approves the result.

## S7 — Edit

## S8 — Sound

## S9 — Final review and delivery

## S10 — Close-out

## Look, report, get feedback

Look and listen to the changed range first. Report what changed, what you
checked, the timeline revision and time range, and an App editor link. The
timeline commit result has no link: build it from the project ID and timeline
as `https://astrid.haus/tools/video-editor?project=<project-id>&timeline=<timeline>`.
Use `http://127.0.0.1:5180/tools/video-editor?project=<project-id>&timeline=<timeline>`
only when the person is on the same machine as the source checkout. For a
reference, voice slice or take not yet on the timeline, offer a review cut or
a preview tied to its media ID. Render when requested or when the person cannot
use the App, and say which revision the render shows.

Ask a specific question about the result and apply the cadence recorded in the
checklist: after every change by default, or at the moments the person chose.
Record each answer once in the checklist's feedback log, except take approvals,
which belong in the shot plan.

## Gates

A gate is signed only when the person explicitly says yes to a named revision
or media ID; silence is not approval. Record who, when, the revision or media
ID, range and whether it was seen in the App or as a render in the feedback
log, and point the checklist's gate line to that decision. Take approval
lives only in the shot plan; use
`astrid timelines shots plan list --project P --timeline T` to see it. A later
change that touches a signed gate reopens it:
for example, a re-timed cut reopens the cut gate, and final-review notes can
reopen edit lock or the mix. Pending optional feedback does not block work
that does not depend on it.
