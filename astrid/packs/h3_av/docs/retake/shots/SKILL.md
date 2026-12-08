---
name: retake-shots
description: Retake shots workstream.
---

# Retake shots


For each new beat, record the previs shot name and world-time range in its
shot plan, together with the source cinematography it matches. Link the plan
to the corresponding previs and, as they are approved, material references.
Keep the shot's material in aligned lanes: `previs` for staging and timing,
`guide` for anchors and other inputs, and a takes lane whose candidates start
as `draft`. Keep unchanged source picture and approved delivery material
`output`. The timeline status controls rendering, not the shot plan's workflow
status (`planned`, `in_progress`, `take_ready`, `approved`). The clip's status
wins over its track's, then its shot occurrence's; absent all three it is
`output`. Set statuses on the actual occurrence or track, and use a clip
status for an individual take, not a whole-lane promotion.

## S2 — Map the cut and structure

Look at the approved timeline with [visualize](../../../../timeline/docs/visualize/SKILL.md):
map each cut's time, picture, who is on screen, whose mouth shows, and the
words and their times. Inspect speaking cuts and details such as reflections;
use [transcripts](../../../../timeline/docs/transcripts/SKILL.md) for timed words.
Note which cuts can grow and what still needs the creator's judgment.

Turn the cut into shot occurrences with the [shots skill](../../../../timeline/docs/shots/SKILL.md).
Find reused shots: occurrences share a stored shot and its plan, so decide which
need independent shots and plans because their intended changes differ. For each
shot write a [shot plan](../../../../timeline/docs/shots/SKILL.md#shot-plans) with
the on-screen people, line label, overall note (`intent`), check and a single
ordered `inputs` list. Give each input its own one-line `note`: what this
material does for this shot. The `line` is a label; put the actual script in
the shot's `voiceover_script` text. For a redub, choose its prompt from the
actual script and intended edit, not the label.

### Write the plan

Each input has exactly one of `media` (project media ID), `clip` (timeline
clip ID), `from` (a link to a shot's take or a step's output), or `make`
(text describing material still to make), plus a required one-line `note`.
Optional `use` selects a [tag](shot-types.md#use-tags-and-request-fields);
`for` names its subject, `at` is a numeric time, `range` is a numeric
[start, end] in seconds into the input source, and `step` names the pass
that consumes it. Untagged inputs are allowed. The overall note explains how
the inputs fit together rather than duplicating their individual notes.

For example, save this as PLAN.json, substituting real project IDs for SOURCE
and VOICE. This planned redub has its source and voice but still needs a mask:

```json
{
  "on_screen": ["Guide"],
  "line": "Come here.",
  "intent": "Keep the real performance and replace only the mouth and voice.",
  "method": ["LM"],
  "check": "Check the last syllable and the mask edges.",
  "steps": [{"name": "redub", "note": "Fit the new words to the real shot."}],
  "inputs": [
    {"media": "SOURCE", "use": "source", "range": [0, 3], "note": "Keep the filmed performance."},
    {"make": "Mouth mask", "use": "mask", "step": "redub", "note": "Open only the mouth."},
    {"media": "VOICE", "use": "voice", "range": [2, 5], "step": "redub", "note": "Use the reviewed line."}
  ],
  "status": "planned"
}
```

For linked inputs use `{"from":{"shot":"previous","take":"approved"},"note":"Match the previous take."}`
or `{"from":{"shot":"SHOT","step":"redub"},"note":"Use the redub result.","step":"finish"}`
with actual shot and step names. These are valid planning links; installed
recipe filling currently requires a media ID for a tagged recipe input, not a
clip or from link. Resolve and select the project media explicitly before
filling a recipe. Do not invent a media ID for missing material.

An ordered `steps` list contains objects with a unique `name` and `note`;
inputs without a step apply to every pass. A take can name its producing
step. Set a complete inputs list when updating material; the list replaces
the previous list rather than merging individual entries. Old input objects
are refused; convert an already stored old plan explicitly with
`timelines shots plan convert SHOT --project P --timeline T`, then review
the carried-over notes and tags. Do not write old-shaped plans.

Use `timelines visualize T --project P --revision-id A --preset overview`
to map the approved cut. Keep A as the approved picture being inspected. Write
each shot plan with `timelines shots plan set SHOT --project P --timeline T
--json-file PLAN.json --json`; each successful write returns the revision that
contains that plan. After all writes, use the `data.revision_id` from the last
successful plan write (B) to read the complete set with
`timelines shots plan list --project P --timeline T --revision-id B --assets`. Do not
list at A: plan writes create new revisions, so A does not contain them. The
list includes the derived asset and step checklist; see [materials](../materials/SKILL.md#start-from-the-asset-list).

**Checklist:** S2.1–S2.4. Then [Look, report, get feedback](../SKILL.md#look-report-get-feedback).

## S3 — Choose a method

Record each shot's answers (source, length, camera, beats, speech, changes, in
frame, neighbours, previs) in its overall note and relevant input notes, then
read the method, assets and splits from [shot types](shot-types.md). The rest of this section explains the
methods in detail.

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
| **M** — still to motion | A still or design frame must move | Makes a new beat from available picture | Motion or sound may be unwanted | Is the movement appropriate? | For a silent reaction use the [S4 workaround](../materials/SKILL.md#s4--source-material); otherwise inspect `h3:first-frame-via-still`. |
| **E** — extend | Real footage is too short for the words or beat | Adds time while retaining a captured prefix | Continuity and timing may drift | How much can the cut grow? | Inspect `h3:continuation`. |
| **K** — keep | Nothing in the shot changes | Preserves the original | A needed change may be missed | Is this shot ready as it is? | Record `method=K`; no take is needed. |

For a replacement performance, also consider `h3:character-swap`. Discover and
inspect recipes with `astrid generate templates list` and `astrid generate templates
show h3:NAME`; follow the [H3 guide](../../SKILL.md#choose-a-recipe) to fill them.
For a speaking shot without real footage, first consider extending the nearest
real footage of the speaker, then change the mouth or regions as needed; discuss
the tradeoff with the creator.

Examples: keep an unchanged logo as `K`; put a line over a hand shot as `V`;
continue a real close-up for a new line and replace its lens reflection as
`LC,R`. In the last choice, continuation alone leaves the old reflection: run
the region pass on that result and check both changes. Record methods, overall note (`intent`),
check, tagged inputs and `status=planned` in each shot plan, including `K`. One candidate
take must cover **every** planned method before `take_ready` or approval; record
its verified `covers` in the plan. A ready take is still `draft`. Explicit
approval selects the rendering take by clip identity in the completed TS-17/18
workflow, leaving the other takes and guide material available for review. Review the S3 choices with the creator and
ask for the gate decision.

**Checklist:** S3.1–S3.2; gate S3. Then [Look, report, get feedback](../SKILL.md#look-report-get-feedback).
