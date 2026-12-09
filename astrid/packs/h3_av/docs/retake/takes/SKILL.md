---
name: retake-takes
description: Retake takes workstream.
---

# Retake takes


Own approval of every changed-shot take in its shot plan. A take answers one
question: does it match what was agreed? Check it against its anchor, the
[staging sheet](../previs/staging.md) (sides, hands, facing, who is visible) and
its words; anything that needs a new story, staging or look decision goes back
to the stage that owns it. Return story changes
to [story](../story/SKILL.md), rather than silently changing the approved cut.

## S6 — Takes

Work in scene order, one shot at a time. First check its planned method. For
`K`, record the unchanged shot in its shot plan and skip the remaining steps:
there is no recipe, voice-slice inspection, dry run, take or take approval.
For a V-only shot, keep the picture unchanged and rendering. Inspect the
selected voice input over the planned picture and timing, then retain it on an
audio takes lane as a `draft` clip with its selected source range and
`covers=["V"]`; no recipe, mask, generation dry run or GPU is involved. Get
explicit approval of that voice take before promoting it to `output`. The
record may contain a media ID without a generation ID. If rejected, retain it
as `draft` and leave the shot unapproved (`status=in_progress` or `take_ready`);
`plan list` reports it in `not_approved` until approval.

For other changed shots, then:

1. Select the actual occurrence and cut, source range, whether the cut can grow,
   and whether a continuation's lead-in belongs in it.
2. Choose the appropriate recipe with the [H3 shot guide](../../SKILL.md). Inspect
   its holes with `astrid generate templates show` and record required values and
   their sources in the shot plan. Read the `--assets` checklist and resolve
   missing inputs and step dependencies before starting a pass. A hole such
   as `inputs[use=voice].media` selects by tag; supply the matching project
   media ID in the plan. A tagged `clip` or `from` is a planning link, not
   currently a resolvable recipe hole; select its actual media explicitly. For redubs, check the resolved prompt before
   continuing: `h3:shot-fixed-audio-redub` takes it from the shot's `line`, while
   the script is stored separately in `voiceover_script`. If that line is only
   a label, use `h3:fixed-audio-redub` and fill `prompt` explicitly from the
   intended script/edit; keep the selected input tagged `voice`, with its `media` and numeric
   source `range`, as the voice and slice. Use a separate input tagged `mask`
   for the mouth mask. The guide owns request-building.
3. Inspect mask edges across the shot and listen to the chosen voice slice.
   Check that it fits, including the last word and syllable. Dry-run the filled
   recipe and resolve named refusals before making a take.
4. Inspect the take across the changed region and listen for the exact words,
   voice and sync. Check the final syllable, picture and cut boundaries. Record
   the take and its verified method coverage in the shot plan. If the plan
   has ordered steps, name the producing `step` on the take; a step marked
   done only means a take exists, not that it has been approved. Retain each
   candidate on the takes lane as `draft`; keep the shot in
   progress until a take covers every planned method. A combined-method take
   must cover every planned method. A changed-shot take requires the person's
   explicit approval in its shot plan, regardless of feedback cadence. At
   assembly, trim a continuation's lead-in if the
   preceding line already plays, so it is not heard twice.

**Silent reaction from a still.** Feed silence in as the audio; do not rely on the prompt. A prompt such as “no speech; quiet room tone only” on a plain still-reference generation still produced sound (peak −7 dB on 02b). Fixed silent audio in a source-backed edit produced digital silence (−91 dB).

1. Make the source with FFmpeg (no Astrid command exists, and none is needed): loop the still at 24 fps for 60 frames, scale to cover and crop to 1024×576, and keep a silent stereo track of the same length.
   `ffmpeg -loop 1 -framerate 24 -i still.png -f lavfi -i anullsrc=r=48000:cl=stereo -vf "scale=1024:576:force_original_aspect_ratio=increase,crop=1024:576,setsar=1,format=yuv420p" -r 24 -frames:v 60 -af "atrim=end_sample=120000,asetpts=PTS-STARTPTS" -c:v libx264 -crf 16 -pix_fmt yuv420p -c:a aac -b:a 192k out.mp4`
2. Make a silent WAV at least as long as the edit window: `ffmpeg -f lavfi -i anullsrc=r=48000:cl=stereo -t 2.5 -c:a pcm_s16le silence.wav`. Import both with `astrid media import`.
3. Send a v2 source-backed edit. The video is `role: timeline`, `at: {frame: 0}`, with a full-frame video edit from `"1/6"` s (the first four frames are kept) and an audio edit over the same span that guides the silent WAV (`role: reference`, `modality: audio`, `range: [0, "7/3"]`, which must be exactly as long as the span):

```json
{"version": 2, "prompt": "…visible action only…", "duration": 2.5, "settings": {"steps": 8, "seed": 42},
 "media": [
  {"id": "shot", "asset": "sha256:…source.mp4", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 2.5],
   "edit": [{"stream": "video", "during": ["1/6", 2.5], "mask": {"full_frame": true}, "action": "generate"},
            {"stream": "audio", "during": ["1/6", 2.5], "guides": ["silence"]}]},
  {"id": "silence", "asset": "sha256:…silence.wav", "role": "reference", "modality": "audio", "range": [0, "7/3"]}]}
```

The compiled plan binds `source-with-fixed-audio.wav`. Two routes do not work: a still on the timeline with an audio edit is refused (“timeline image lowering does not support explicit edits”), and a silent WAV as a plain audio reference only conditions voice timbre and does not force silence. Describe visible action without sound words: “His lips stay gently together. His gaze shifts and he blinks once.” Watch the jaw and measure the result (`ffmpeg -i take.mp4 -af volumedetect -vn -f null -`); digital silence reads −91 dB.

- Snap source ranges to H3’s 24 fps grid. The 02c close-up used `["1945/24","2023/24"]`. If a take’s stream durations prevent reuse as a source, use `astrid media trim` on the usable range first.
- Start with the riskiest method on its best shot. Make one take per approach. Sweep seeds only when asked.
- Dry-run each request to check validity. Judge the picture on the returned take. Claim one machine with a spend cap and deadline. Admit jobs with `--no-wait`, follow their IDs with `astrid tasks show`, fetch each take with `astrid media open --materialize`, then release the machine. For a lossless Matroska/FFV1 take, make a browser viewing copy ([astrid-dev#864](https://github.com/banodoco/astrid-dev/issues/864)).
- Reference images with black letterbox bars baked into the pixels are cleaned before generation: `astrid media crop <media> --project P --remove-bars` (dry run first, see [media crop](../../../../_core/docs/SKILL.md#crop-still-images-and-video)); use the cleaned item as the reference, never the barred original.
- Check every take with `visualize` (region zoom on the changed area, a strip across the shot), against the staging sheet's row for its camera family, and with timed words for speech. The owner judges look, voice and lip sync.
- Plan: read the shot's inputs from its plan (`timelines shots plan show SHOT --project P --timeline T`: noted input list with tags, including mask and voice slice), never from memory or another file. Set plan `status=in_progress` when the pass starts. After checking the take in visualize, record the methods it satisfies. Keep the shot in progress until one take covers every planned method, then set plan `status=take_ready`.

### Retain and approve the take, not a replacement asset

The takes lane defaults to `draft`. Each candidate gets a separate clip and
keeps its identity, source range and timing. A take-ready plan is not a
rendering clip. The completed Retake flow (Plan 126 TS-17 and TS-18) places a
new take on that lane as `draft` when recording it with `--add-take`, records
its clip ID in the plan, and on explicit approval promotes the chosen clip to
`output` while demoting the other takes to `draft` in one commit. Reapproval
changes the choice, not the clips. A missing take clip is a refusal, not a
reason to silently replace another clip. Do not treat this automatic placement
or promotion as available until those tasks have landed and been proved.

The status setters already exist independently of that automation. On a saved
working copy, for example, set the status of an existing candidate (substitute
the actual timeline, project and exact clip ID for T, P and CLIP):

```sh
astrid timelines edit T --project P --clip CLIP --status draft
```

This changes only the timeline status; it does not approve the shot plan or
create the take. Use the same status setter for the existing previs and guide
clips if they need an explicit status. Do not mark the entire takes lane
`output`, since that would admit other candidates by inheritance.

### Re-say a line in a close-up

To change what someone says in an existing close-up, in their own voice and with matching lips, make one masked edit on the shot's own picture that regenerates the mouth and generates the audio together, guided by their real voice. On Minkhole s14 (78 frames, 3.25 s) one seed gave the exact words, mouth motion through the whole line, glasses and reflections untouched, and a speaker similarity of 0.80 to the original; the owner approved it. It is the [`mouth-mask-speaker`](../../recipes/mouth-mask-speaker.json) shape with the edit over the whole shot.

1. **Check the source for frozen frames first.** Measure frame-to-frame change over the mouth region (s14: the mask's bounding box): `ffmpeg -i source.mp4 -vf "crop=430:216:290:360,signalstats,metadata=print:key=lavfi.signalstats.YDIF" -f null - 2>&1 | grep YDIF`. A run of values near zero is a freeze. The s14 footage froze 1.75 s in, so anything synced to the old picture stalled there; this edit regenerates motion inside the mask, which is why it fixed it.
2. **Mask the mouth only.** A still mask at the frame size ([materials](../materials/SKILL.md)): an ellipse over the lips, jaw and chin whose top stays below the glasses. Everything outside it keeps the original pixels.
3. **Voice reference.** 12 s of the speaker's clean original dialogue from elsewhere in the film, as audio media (`role: reference`, `modality: audio`, `range: [0, 12]`; limits in [shot types](../shots/shot-types.md#4-model-limits-that-split-shots)).
4. **One request over the shot's full span:** a video edit with the mask and `guides: ["voice"]`, and an audio edit over the same span with `action: generate`. Dry-run it, then make one take; seed 42 was enough.
5. **Prompt:** say the camera and head stay still; name the voice reference; quote the exact line; ask for lips, mouth and jaw to form every word in sync, then close and hold; end with "exactly these words and nothing else" and "Quiet room, no music."

```json
{"version": 2, "duration": "78/24", "settings": {"steps": 8, "seed": 42, "turbo": {"enabled": true}},
 "prompt": "Extreme close-up of …; the camera and his head stay still. <Audio 1> is the voice reference: he speaks in exactly this deep, calm, resonant man's voice. Cold and commanding, he says exactly: \"Get out of here, you crazy sons of bitches!\" His lips, mouth and jaw clearly form every word in sync with the speech, then he closes his lips and holds still. He says exactly these words and nothing else. Do not add any other words. Quiet room, no music.",
 "media": [
  {"id": "shot", "asset": "sha256:…source.mp4", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, "78/24"],
   "edit": [{"stream": "video", "during": [0, "78/24"], "mask": {"asset": "sha256:…mouth-mask.png"}, "guides": ["voice"]},
            {"stream": "audio", "during": [0, "78/24"], "action": "generate"}]},
  {"id": "voice", "asset": "sha256:…voice.wav", "role": "reference", "modality": "audio", "range": [0, 12]}]}
```

Before showing the take, check: the words, by transcribing it (faster-whisper or `timelines transcripts`); the voice, by speaker similarity against the original (resemblyzer); the mouth, with the same per-frame measurement, so nothing freezes; and a frame sheet, to confirm nothing outside the mask changed.

Do not:

- **Redub the audio only** over the old picture: even with the exact words and a similarity of 0.85, the lips do not match.
- **Time-warp the original take's audio** onto the picture (DTW alignment plus rubberband): it sounds stretched and stalls.
- **Make an audio-only masked edit:** it is refused ("native masked edit requires modifying video operations"). For audio only, add a tiny corner video mask; for lips, use the mouth mask above.
- **Continue from an earlier clip of them speaking** for a line inside an existing close-up: use this mouth-mask edit.

**Checklist:** S6.1–S6.2. Inspect and report each shot; get explicit approval
for each changed-shot take in its shot plan. Then [Look, report, get feedback](../SKILL.md#look-report-get-feedback).
