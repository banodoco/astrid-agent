---
name: timeline
description: >-
  Edit and inspect Astrid video timelines: place, trim, move, and remove clips,
  then look at the result and report it.
---
# Timeline

A timeline is the film's source of truth: what plays when, on which track, with which words and plan. Work it in a loop:

- **Show** reads it as structure and text: cuts, clips, words, assets, plans, history. Load `timeline-show`.
- **Visualize** looks at it as pictures and sound, without rendering. Load `timeline-visualize`; for close study of a shot (frame by frame, words against picture, regions, masks, takes) load `timeline-visualize-advanced`.
- **Edit** changes it through commits, one undo each. Load `timeline-editing`.

Show to find, visualize to see, edit to change, then visualize to check. The quick start covers the common path.

Commands use the launcher; paths by OS are in [astrid-setup: Launcher paths](../../setup/docs/SKILL.md#launcher-paths). Blocks show Linux.

Start with the Astrid skill for this project. Find timelines with
`"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines list --recent`; if several fit,
ask the user and name the candidates. Never guess from files. Run SDK scripts
with the same Python that runs Astrid.

Tracks are named like `V1`, `V2`, `A1`, and `titles`. Clip times are timeline
seconds; video and audio also have source-file seconds. One commit is one undo.

A generation can be placed on a timeline as it is made: see the generation
skill's [Say where the result goes](../../generation/docs/SKILL.md#say-where-the-result-goes).

## Open and edit

```python
from astrid.sdk.timeline.api import CommitConflict, Timeline

tl = Timeline.open("<project>", "<timeline>")

def tighten_intro(t):
    intro = t.clip("intro")
    intro.trim(1.0, 5.0)
    # Bundled text-card; stores the caption in params.content.
    t.add_text("Chapter one", at=intro.end, hold=2, id="ch1")

try:
    r = tl.commit(tighten_intro, label="Tighten intro", idempotency_key="tighten-intro-ep01")
except CommitConflict as err:
    r = tl.retry(err, tighten_intro)
print(r["summary"])
```

The function runs on the latest timeline. If it changed first, `tl.retry`
runs it again on top of that edit.

## Create a timeline

```bash
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines create --project <project> --slug <timeline> --name "Opening"
python3 -c '
from astrid.sdk.timeline.api import Timeline; tl = Timeline.open("<project>", "<timeline>")
clips = [("<clip-one>", 0), ("<clip-two>", 4)]; tl.commit(lambda t: [t.add(path, at=at, track="V1") for path, at in clips], label="Add clips", idempotency_key="opening-clips")'
```

Add files in one commit so one undo removes them. `t.add(path, label="Opening")` imports or reuses media by digest and names the clip; pre-importing is optional.
Set the canvas at creation with `--canvas WxH` (default 1920x1080; vertical: `--canvas 1080x1920`); it cannot change afterwards.
From source, run CLI as a Python module instead of the launcher; see [running from source](https://github.com/banodoco/astrid-agent/blob/main/docs/setup/run-from-source.md).

## Look and report

```bash
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines visualize <timeline> --project <project> --at 0
```

For a vague span such as "the intro", look first, clarify, then edit. Report the
edit summary, what you inspected, and the editor link. Build it from the ids:
`https://astrid.haus/tools/video-editor?project=<project-id>&timeline=<timeline>`
for installed setups, or `http://127.0.0.1:5180/tools/video-editor?project=<project-id>&timeline=<timeline>`
from source. Then ask a specific question about it, after every change unless the
person chose a lighter cadence or said not to. Render when asked, or when they cannot
use the App.

Load `timeline-narrated` for words, beats, shots, or music beds;
`timeline-review` when a person approves exact values first; `timeline-series`
for one edit across many timelines.
Load `timeline-shots` to label sections, reuse shots, and arrange occurrences.
