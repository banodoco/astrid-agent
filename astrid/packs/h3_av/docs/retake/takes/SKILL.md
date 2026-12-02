---
name: retake-takes
description: Retake takes workstream.
---

# Retake takes


Own approval of every changed-shot take in its shot plan. Return story changes
to [story](../story/SKILL.md), rather than silently changing the approved cut.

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
2. Choose the appropriate recipe with the [H3 shot guide](../../SKILL.md). Inspect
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
for each changed-shot take in its shot plan. Then [Look, report, get feedback](../SKILL.md#look-report-get-feedback).
