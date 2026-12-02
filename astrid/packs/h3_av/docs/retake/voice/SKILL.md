---
name: retake-voice
description: Retake voice workstream.
---

# Retake voice


Voice and [materials](../materials/SKILL.md) can proceed in parallel after
creative alignment. Own the voice gate and record the main words before takes.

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
[Open and edit](../../../../timeline/docs/SKILL.md#open-and-edit) `Timeline.open`
and `tl.commit(...)` path to place the whole performance on an audio track;
record each shot's selected media and source-file range with
`timelines shots plan set SHOT --project P --timeline T --set
inputs.voice.media=MEDIA_ID --set inputs.voice.range=START,END` (see the
[shots guide](../../../../timeline/docs/shots/SKILL.md#shot-plans)).

**Checklist:** S5.1–S5.2; gate S5. Then [Look, report, get feedback](../SKILL.md#look-report-get-feedback).
