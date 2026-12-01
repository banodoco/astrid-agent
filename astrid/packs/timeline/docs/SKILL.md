---
name: timeline
description: >-
  Edit and inspect Astrid video timelines: place, trim, move, and remove clips,
  then look at the result and report it.
---
# Timeline

A timeline is the single source of truth for a film: what plays when, on which track, with which words and which plan. Work it with three verbs, in a loop:

- **Show** reads it as structure and text: cuts, clips, words, assets, plans, history. Load `timeline-show`.
- **Visualize** looks at it as pictures and sound, without rendering. Load `timeline-visualize`; for close study of a shot (frame by frame, words against picture, regions, masks, takes) load `timeline-visualize-advanced`.
- **Edit** changes it through commits, one undo each. Load `timeline-editing`.

Show to find, visualize to see, edit to change, visualize again to check. The quick start below covers the commonest path.

Astrid commands here run through the launcher; its path on each OS is in the [astrid-setup skill's Launcher paths](../../setup/docs/SKILL.md#launcher-paths), and the blocks show the Linux path.

Start with the Astrid skill for the current project. Find timelines with
`"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines list --recent`; if more than one fits,
ask the user and name the candidates. Never guess from files. Run SDK scripts
with the same Python that runs Astrid.

Tracks are named like `V1`, `V2`, `A1`, and `titles`. Clip times are timeline
seconds; video and audio also have source-file seconds. One commit is one undo.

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

The function runs on the latest timeline; if someone changed it first,
`tl.retry` runs the function again on top of their edit.

## Create a timeline

```bash
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines create --project <project> --slug <timeline> --name "Opening"
python3 -c '
from astrid.sdk.timeline.api import Timeline; tl = Timeline.open("<project>", "<timeline>")
clips = [("<clip-one>", 0), ("<clip-two>", 4)]; tl.commit(lambda t: [t.add(path, at=at, track="V1") for path, at in clips], label="Add clips", idempotency_key="opening-clips")'
```

Add all files in one commit, so one undo removes them. `t.add(path)` imports or reuses media by digest, so importing first is optional.
From a source checkout, run the CLI as a Python module instead of the launcher; see [running from source](https://github.com/banodoco/astrid-agent/blob/main/docs/setup/run-from-source.md).

## Look and report

```bash
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines visualize <timeline> --project <project> --at 0 --mode inputs
```

For a vague span such as "the intro", look first, say what you mean, then edit.
Report the edit summary, what you looked at, and the editor link. The commit
result has no link; build it from the ids: `https://astrid.haus/tools/video-editor?project=<project-id>&timeline=<timeline>`
for an installed setup, or `http://127.0.0.1:5180/tools/video-editor?project=<project-id>&timeline=<timeline>` from a
source checkout. Ask for feedback after each change by default, at the cadence
the person chose, unless they declined feedback. Render when asked; in a Recast
flow, also render if the person declines or cannot use the App.

Load `timeline-narrated` for words, beats, shots, or music beds;
`timeline-review` when a person approves exact values first; `timeline-series`
for one edit across many timelines.
Load `timeline-shots` to label sections, reuse shots, and arrange occurrences.
