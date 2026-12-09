# Render, inspect, transfer and worlds

> Not the default route: detached JSON checkout and bundle publishing are held. Author timelines with `Timeline` (see the [timeline skill](../../../timeline/docs/SKILL.md)).

Timeline writes belong to the [Editing a timeline](../../../timeline/docs/SKILL.md#editing-a-timeline).
This page covers reading
frames, rendering, timeline transfer, worlds and shot narration. Make every
timeline edit with `tl.commit` or the direct CLI as the timeline skill teaches;
`TimelineSession` is the low-level layer that `Timeline` wraps, not an edit path to use here.

## Timeline transfer

Use `rendering.timeline_export_plan` to read a saved timeline and receive a task
artifact containing the complete export plan. Fetch the `plan` task output through
the existing task managed-output API; the action does not assemble an archive or
create project objects.

Use `rendering.timeline_prepare_import` in two passes. First pass `manifest` (or
the `manifest_file` fallback) with `check_only=true` before uploading any media.
After successful compatibility checks and client-side uploads, pass the manifest
and a JSON `payload` file containing `{ "timeline": ..., "transcripts": ... }`
to receive a `prepared` commit-body artifact. The prepared body is still only a
proposal; the client owns upload/commit and any target-project object management.

These actions do not publish timelines, write project documents, or associate
task artifacts with a project.

## Worlds (Three.js live scenes)

When the task concerns native Three.js scene code, a world, or a
`haus.astrid.liveScene` clip, first confirm that the Three.js Live Editor
extension and its operations are active; installed documentation alone does
not make the capability available.

The contract: **worlds are always explorable; shots live within them.** A
world is one self-contained HTML entry implementing `window.astridScene`. It
declares `explore` (required: where the free view starts and may go), its
`events` (in world time) and its `shots` (named source-time ranges, each
with an optional `worldStart`). Its `render` draws the authored shot for a
`sourceTime`, or exactly the World Explorer's `view` at `worldTime`. Before
creating, converting or editing a world, read
[Worlds: authoring explorable live scenes](worlds-authoring.md). It
covers the four layers (world constructor → world state from world time,
including events → shots → free view), holding up from any viewpoint,
software-GL performance, the package contract, admission, and the
read/exact-edit/publish loop. Start from the
[world template](../templates/world-template.ts).

Ordinary clip placement, trim, repetition, playback rate and audio remain on
this general timeline route. Events and shots live in the world's source.
Maple Hollow is a continuous take (one implicit shot) and does not declare
`explore` yet. This route does not add a retiming engine, a scene-audio
subsystem, a generic ZIP importer or a second timeline authority.

Treat the connected workspace runtime as the sole authority for projects,
timeline documents, versions, media objects, tasks, runs, and render outputs.
Use the public CLI or SDK; do not edit a checkout database, event log, CAS tree,
or generated run directory. Read current help before using a new option:

```bash
python3 -m astrid --help
python3 -m astrid timelines --help
```

## Visualize

Use `timelines visualize` to capture composed frames without rendering a video.
No window gives the whole film as one tile per cut. `--range` makes a scan,
`--at` or `--frame` shows one large frame, and `--cut` makes that cut's motion
sheet. Add time-aligned strips below a scan or frame with `--show`; remove them
with `--hide`:

```bash
python3 -m astrid timelines show <timeline> --project <project> --json
python3 -m astrid timelines visualize <timeline> --project <project>
python3 -m astrid timelines visualize <timeline> --project <project> \
  --range 5..10 --show audio,words,tracks --columns 6
python3 -m astrid timelines visualize <timeline> --project <project> --at 7.2 --size 1920x1080
python3 -m astrid timelines visualize <timeline> --project <project> --cut 17
python3 -m astrid timelines visualize <timeline> --project <project> --plan
```

Use `--layer NAME` for another registered layer. `--preset motion`, `beat`,
`cut`, `compare`, `overview`, `scan`, or `frame` requests a specialist sheet.
`--columns` and `--size WIDTHxHEIGHT` adjust the grid. Read the
[timeline-visualize skill](../../../timeline/docs/visualize/SKILL.md) for the
review workflow and [visualize-extend.md](visualize-extend.md) to add a layer.
The V3 render-prep contract is the public
`timelines.visualize`/`open_composition` SDK surface plus `rendering.render`
with `timeline_ref`; there is intentionally no
`astrid/sdk/timeline_rendering.py` facade to restore.

### Save and inspect one clean composed frame

Use `--at` to capture one timeline moment. With `--out`, Astrid saves the
decorated review page at the export root and the raw frame image under
`frames/`. Copy the exact frame path from the summary into an image viewer to
inspect the pixels without page decoration:

```bash
python3 -m astrid timelines show <timeline> --project <project> --json
python3 -m astrid timelines visualize <timeline> --project <project> \
  --at 6.5 --size 1920x1080 --out /tmp/timeline-at-6-5
python3 -c 'from PIL import Image; Image.open("/tmp/timeline-at-6-5/frames/frame-000000156.png").show()'
```

The example frame number assumes 24 fps at 6.5 seconds. Use the path printed
as the selected frame for that timeline and moment. Requested strips or layers
are part of the decorated review page.

## Render and validate output

Only when the user asks for a render or an exported file. When one is required, use the supported runtime-owned route:

```bash
python3 -m astrid timelines render <timeline> --project <project> \
  --backend rendering.remotion --wait --json
```

Inspect the returned managed output and receipt through the Runtime. For a
local path that has been explicitly materialized for validation, retain the
standalone black-frame checker:

```bash
python3 tools/check_black_frames.py --video <render.mp4> \
  --timeline <timeline.json> --assets <assets.json>
```

`tools/render_and_check.py` is retired: it targeted the removed executor
runner's `rendering.render` wrapper and must not be revived. The checker
does not render, publish, or bypass Runtime custody; it only validates the
already-produced video.

Rendering prerequisites are the configured Astrid launcher/runtime, an
admitted `rendering.render` capability, and a qualified renderer such as
`rendering.remotion` with its declaration-driven pack aliases and local
font/resource provenance. Do not install a browser or renderer from this
skill; missing host/native prerequisites must be reported by the owning Sol
lane.

For repeatable draft narration synchronization, use `video_editing.sync_draft_voiceover` as documented by the `video_editing` pack (installed separately from the poms_packs collection, not shipped in this checkout). It reads the timeline's pinned script, synthesizes through `generation.generate_speech`, and publishes one validated revision. Empty scripts are skipped and existing final or unadopted audio stays protected. For a one-off manual import, see the [placeholder voiceover recipe](placeholder-voiceover.md). Neither workflow needs a video render.

### CLI checks and journal

Use `timelines check <timeline> --project <project> --sweep` for bounded checks across every cut. Changed edits sweep after a reflow, more than three changed cuts, or explicit `--sweep`; `--no-sweep` suppresses the sweep, which captures composed frames. A sweep returns 0 for expected results, 1 for unexpected picture changes, or 2 when capture was not made. An unchanged edit returns 3 without sweeping.

Use `timelines log <timeline> --project <project> --verify --json` to verify the journal hash chain. A broken chain returns 1 with `error.code: validation_error`; a missing journal returns 0. See the [timeline editing guide](../../../../../docs/timeline-editing-guide.md) for filters and details.

## Extension data and programmatic passes

Use the shared schema's open maps when a timeline needs application data. Keep
the scope explicit:

| Scope | Extension point | Good use |
| --- | --- | --- |
| Whole timeline | `candidate["parent"]["config"]["app"]["structure"]` | delivery-pass version or project-wide structure |
| One shot/revision | `candidate["shots"][shot_id]["payload"]["metadata"]` | delivery instructions, review status, or generation notes |
| One occurrence | `candidate["placements"][i]["provenance"]` | occurrence-specific processing state or receipt |
| One internal clip/effect | clip `app` or `params` | labels, effect controls, or local analysis |

`config.app.structure` is the intentional timeline extension point; an
unregistered top-level `config.structure` is invalid. These maps are retained
by the detached authoring bundle for read/validation and migration. They are
not arbitrary native writes on this base, so
the browser/editor needs an explicit projection before it can display or edit
an arbitrary key. Use a namespaced object such as `metadata["delivery"]` for
agent-owned state. If a shot revision is placed more than once, keep different
per-occurrence state in that placement's `provenance` rather than overwriting
shared shot metadata.

For a repeatable read-only pass, use canonical `timelines show`/
`open_composition` to pin the current head and enumerate occurrence identities.
For a change, use `tl.commit` from the [editing skill](../SKILL.md); do not
turn the projection into a whole-candidate writer:

```python
shown = client.timelines.open_composition(project, timeline, detail=True)
assert shown.ok
```

For a report-only pass, walk the ordered occurrences in `shown.data`:

```python
report = []
for placement in shown.data["placements"]:
    shot = shown.data["shots"][placement["shot_id"]]
    for clip in shot["internal_timeline"].get("clips", []):
        report.append({
            "occurrence_id": placement["occurrence_id"],
            "clip_id": clip["id"],
            "track": clip.get("track"),
            "at": clip.get("at"),
            "from": clip.get("from"),
            "to": clip.get("to"),
        })
        # Arbitrary report labels are read-only until a native command exists.
```

Stable Runtime identities remain immutable; accepted commands allocate or reuse
revisions as appropriate. The full extension-field read example and report/edit
guide are in
[`docs/timeline-editing-guide.md`](../../../../../docs/timeline-editing-guide.md).

### Renderer and skill boundary

For custom Remotion effect creation, file edits or Inspector controls, use [project-owned element authoring](generated-elements-authoring.md). Effects execute only from admitted Astrid packs. Inspect the real source files, preserve the same placement, validate/admit, then wait for the canonical expected-head save receipt. Historical embedded source is migration material, never a fallback execution path.

Remotion and timeline effects stay on this route: edit the admitted internal
timeline `effects`/clip `app` or `params`, freeze the candidate, and use
`render_authoring_candidate_preview` when composed pixels are required. Do not
create a renderer-specific timeline format or send effect edits through the
production orchestrators in `video_editing`. The source pack directory and
capability IDs intentionally remain `rendering` for runtime compatibility;
the agent-facing skill name is `timeline`. After changing this skill,
refresh the writable views with `python3 -m astrid.skills sync --all` and verify
with `python3 -m astrid.skills sync --all --check --json` so the root gateway and
installed pack view do not route existing-timeline work back to video editing.

## Discover and inspect

Resolve the project explicitly whenever more than one project is visible. When
the workspace already has the intended project selected, the `--project` flag
and timeline ref can be omitted; the Runtime uses its current project and the
project's `metadata.default_timeline_id`. List timelines for a compact
inventory, then show the selected timeline for its identity, current head, and
version. Canonical head-only reads may omit the
legacy `config` and `registry` fields; use the SDK composition opener below
for the pinned structural view:

```bash
python3 -m astrid projects list --json
python3 -m astrid projects current --json
python3 -m astrid timelines list --project <project> --json
python3 -m astrid timelines show --project <project> <slug-or-id> --json
python3 -m astrid timelines history --project <project> <slug-or-id> --json
python3 -m astrid timelines diff --project <project> <slug-or-id> --json
```

For SDK callers that need the same bounded structural result as the CLI,
`client.timelines.open_composition(project, ref, ...)` is the shared read-only
adapter. It returns the pinned query, summary, targets, rows, pagination,
media classifications, diagnostics, and scope-preserving actions used by
`timelines show`; it does not create a second timeline document. The adapter's
scope marks source-media actions as metadata-only until Runtime exposes a
digest-bound source handle, so agents must not claim source playback or exact
frame access from `client.media.show` alone:

```python
opened = client.timelines.open_composition(
    None, None, occurrence="<occurrence-id>",
    range_value="10..15", limit=20, detail=True,
)
```

Passing `None` for either scope uses the same Runtime selection rules as the
CLI; pass an explicit project or timeline ref whenever you need a different
scope.

Keep the returned `head`, parent/revision identity, candidate digest, and
render identity together. A cursor is valid only for that complete scope;
reopen the composition after a head change instead of continuing an old page.

When the user asks for visual continuity review, use `timelines visualize` to
capture composed frames without rendering a video. No window shows one tile per
cut; `--range` makes a scan, `--at`/`--frame` shows one large frame, and
`--cut` makes a cut's motion sheet. Add aligned strips with `--show audio,words,tracks`
and remove them with `--hide`. `--columns` and `--size WIDTHxHEIGHT` adjust the
grid. Astrid owns the run and returns paths to its evidence files.

```bash
python3 -m astrid timelines show <timeline> --project <project> --json
python3 -m astrid timelines visualize <timeline> --project <project>
python3 -m astrid timelines visualize <timeline> --project <project> \
  --range 10..20 --show audio,words,tracks --columns 6
python3 -m astrid timelines visualize <timeline> --project <project> --at 12 --size 1920x1080
```

Use `--layer NAME` for another registered layer and `--plan` to see the
requested evidence without capture. The `--revision-id` selector pins a saved
revision when needed. The scan page keeps its frame grid and optional strips on
the same time window. Use `timelines show` for declared clip and track
structure.

To inspect an image source itself, take `source_object_id` from the exact
selected clip in the returned inspection and retrieve it through the SDK:

```python
source_bytes = client.media.read_bytes(clip["source_object_id"])
```

Open those bytes in an image viewer (or save a temporary inspection copy and
use the agent's image-viewing tool). This verifies the source image, not its
crop, effects, or appearance in the composition. Use the installed Astrid
Python environment for these commands (`python3 -m astrid`) so declared
dependencies are available.

To compare composed pixels, use `--revision-id <revision-id>` to select a
saved revision directly. Retain the selected revision with any conclusion.

The frame grid samples its selected window; rerun a denser scan when you need
more frames. Add `--show audio,words,tracks` to place aligned detail below the
grid. Audio levels, word timing, and track placements remain distinct layers;
`--hide` removes any selected layer. `sync` remains available in the specialist
motion preset.

### Structural-to-visual navigation recipe

Keep the structural and visual calls together and reuse the returned timeline
identity:

```bash
python3 -m astrid timelines show --project <project> <timeline> --json
python3 -m astrid timelines visualize <timeline> --project <project> \
  --range <start>..<end> --show audio,words,tracks --json
python3 -m astrid timelines visualize <timeline> --project <project> \
  --at <seconds> --size 1920x1080 --json
```

The exact structural expansion is supplied by the authoring-bundle SDK when
the CLI `show` payload is not enough; it must return the same occurrence IDs,
media digests, and intervals that the visualizer uses. A result that cannot be
mapped back to the pinned scope is incomplete, not a new identity.

Keep authoring-bundle `placements` distinct from parent `occurrences`.
Placements are candidate rows describing where an item is placed in the
detached edit; parent occurrences are committed closure identities used for
readback and navigation. A placement may carry an occurrence reference, but
it is not a new parent occurrence and must not be substituted for one.
Start timing normally uses `row["placement"]["start_ms"]`; an existing
`row["at_ms"]` takes precedence, so preserve the opened convention. Duration
uses **`row["duration_ms"]` at the row level**, not inside `placement`.

Do not reconstruct or save a legacy whole-document `config`/`registry` payload
from `timelines show`. Use the native command session for supported edits. The
complete detached parent/shot/internal closure remains a read/validation and
migration surface; its broad publication writer is held. For reusable project
shots, use the nested `timelines shots` product only where its command is
explicitly available.

The current public CLI does not expose a group command under `timelines shots`
or a route that groups existing timeline clips into a named shot. Use the supported
project-level shot operations to create or inspect a reusable shot and add
exact same-project media items:

```bash
python3 -m astrid timelines shots create --project <project> --name "Opening" --json
python3 -m astrid timelines shots add <shot-id> --project <project> \
  --media <picture-media-id> --json
```

Grouping existing timeline clips remains an unimplemented product route; do
not infer it from the reusable-shot commands above.

The supported commands above create, inspect, populate, remove, and reorder
project-level shot records. They do not rewrite a timeline document or replace
multiple authored clips with a shot. A complete composition edit is currently
migration-only/held: use the detached checkout recipe only to inspect, validate,
or prepare a migration, never as a fallback publication route. For unsupported
normal edits, refuse visibly, retain the draft, and report the missing command;
supported publication is through captured commands and the existing durable
outbox (or a settled proposal flushed by its requester).

Keep narration in the shot's canonical `voiceover_script` text binding alongside
its voiceover media. Do not leave the only copy in a generation script:

```bash
python3 -m astrid timelines shots text set <shot-id> --project <project> \
  --kind voiceover_script --text-file <script.txt> --expected-head 0
python3 -m astrid timelines shots text list --project <project> \
  --kind voiceover_script
```

For timeline-wide draft VO updates, the owner is
`video_editing.sync_draft_voiceover`; this timeline skill defines the structure
and timing rules it preserves. The workflow reads script text pinned to the
selected composition revision. Missing or invalid script bindings are reported,
and an intentionally empty script is skipped. It only replaces VO that it owns
as draft; existing final, recorded, or locked audio is protected. Adopting a
legacy clip requires its exact clip ID in `adopt_clip_ids`.

The sync can keep every shot window with `timing_policy="preserve"`; narration
that exceeds a window then fails before publication. With
`timing_policy="ripple"`, duration changes move later shots and parent visual
layers. Ripple rejects overlapping shot placements, source offsets or non-unit
speed, parent or internal audio that would need stretching, and parameterized
layers without an explicit `app.draft_voiceover_timing="stretch"` declaration.
Inspect its detached plan and diff before deciding whether to apply it. It does
not render a preview or change the live timeline while preparing speech. The
workflow's broad candidate publication remains a held legacy seam until its
edit families have native commands; do not present it as the native session
route.

Publication accepts registered text descriptors in `shot["payload"]["text_bindings"]`.
The descriptor's `binding_id`, `head`, `media_id`, `content_hash`, and byte size pin
one verified revision; publication checks the registered head for a changed shot
revision. Arbitrary embedded-only narration and conflicting metadata copies are
rejected. Keep the registration receipt and publish that exact descriptor. For a
new reusable shot, publish its media/structure first to register it, register its
narration with head `0`, then publish the descriptor through the parent CAS. These
are explicit supported steps; registration alone does not change an existing
composition's pinned narration. A stale head requires a fresh checkout and explicit
reconciliation, never substitution of the latest text.

The following checkout example is migration-only/read-only preparation for a
registered shot; it is not a current publication path:

```bash
python3 scripts/timeline_document.py checkout --project <project> --timeline <timeline> --file /tmp/edit.json
python3 scripts/timeline_document.py bind-script --file /tmp/edit.json --shot <registered-shot-id> \
  --text-file <script.txt> --expected-head 0 --idempotency-key narration-01
python3 scripts/timeline_document.py check --file /tmp/edit.json
# Do not send this detached candidate to the held `publish` writer.
python3 -m astrid timelines script <timeline> --project <project> --json
# Historical read: use an existing publication receipt's exact parent revision.
python3 -m astrid timelines script <timeline> --project <project> --revision <parent-revision> --json
```

For a supported edit, commit through `tl.commit` or the direct CLI, which keep
the durable outbox, or flush a settled proposal through its requester. If this intent is not command-backed, refuse visibly and retain the
draft rather than automatically falling back to checkout/CAS publication.

`client.timelines.script(project, timeline, revision_id=None, occurrence=None)`
is the same public reader. It returns names, occurrence identities, declared
track/timing, verified text and binding provenance, excludes unplaced shots,
and marks missing narration separately from deliberately empty text. It never
silently reads the latest binding for a pinned composition. Single-click and
open in the timeline editor address the placed occurrence, including a shot
whose internal timeline has no clips. Temporal overlap does not establish child
ownership; occurrence placement controls the shot's lane and window.

`list` and `show <binding-id>` include the verified text. Use head `0` to create
a binding; read its current head before updating it. The binding belongs to
the registered shot referenced by the timeline; it does not add visible text
or regenerate audio. Managed renders pin its immutable text identity and head
in provenance. When importing an existing script, verify that it corresponds
to the shot's current voiceover audio.

The config must be renderable before spending a render attempt. Keep clip types
explicit, use registered element IDs for custom visual elements, and keep the
output/profile compatible with the authoritative theme canvas. Read
[timeline cookbook](../../../timeline/docs/references/timeline-cookbook.md) when
constructing or checking the JSON shape.

For the constrained transparent PNG layer supported by the FFmpeg backend, use
one ordinary managed `clipType: "media"` clip with a positive `hold` on a
visual track placed first, followed by exactly one ordinary visual picture
track:

```json
{
  "tracks": [
    {"id": "overlay", "kind": "visual"},
    {"id": "picture", "kind": "visual"}
  ],
  "clips": [
    {"id": "overlay", "at": 0, "track": "overlay", "clipType": "media", "asset": "managed-alpha.png", "hold": 1.0},
    {"id": "picture", "at": 0, "track": "picture", "clipType": "media", "asset": "managed-video.mp4", "from": 0, "to": 1.0, "volume": 0}
  ]
}
```

The registry entry for `managed-alpha.png` must resolve to a local, probed PNG
whose decoded dimensions exactly match the visual canvas and whose PNG bytes
declare transparency. This subset supports one full-duration static layer;
arbitrary transforms, crop, per-layer blending, and multiple held overlays are
unsupported. The overlay is looped, bounded to its hold interval, normalized to
the canvas, and composited after the base visual concat; existing text overlays
still use their current path. Stream copy is disabled for this overlay path.

## Render and open

Only when the user asks for a render, an exported file, or a rendered preview.
Otherwise publish and give the editor link (see the section above). A previous
render does not by itself authorize re-rendering after subsequent edits.

When a preview render is needed (including reference-frame and storyboard
previews), use `--review` by default. Deliver and open that review render so the user can identify frames
by shot name and timecode. Use meaningful registered shot names, and check that
the labels are visible in the exported video. A filmstrip viewer is useful
alongside the video, but does not replace its review overlay. Omit `--review`
when the user requests a clean or final export.

Render through the product command. The positional reference is a runtime slug,
UUID, or ULID; it is never a file path. Rendering pins the current kernel
snapshot. Add `--expected-version` when the observed version must remain
unchanged, select a qualified backend only when needed, and use `--detach` only
when admission without terminal completion is intended:

```bash
python3 -m astrid timelines render <slug-or-id> --project <project> \
  --expected-version <version> --review --output-name <name>-review.mp4 --json
```

Review mode shows the registered shot name and running timeline time in the top-right corner in Remotion and Three.js, plus the pinned authored voiceover script as a readable bottom caption. Caption timing is the canonical shot interval and is explicitly marked non-word-aligned; no ASR timing is invented. Names and captions are pinned from canonical shot references and text bindings before expansion. Gaps show `No shot`; overlapping shots show all active names. The overlay exists only in this render; saved timeline documents are unchanged. FFmpeg rejects review mode explicitly; choose a review-capable backend for editorial previews rather than silently dropping the flag. SDK inputs use `"review": true`.

Remotion review renders default to a backend-native low resolution that fits the
authored canvas inside 640x360 while preserving its aspect ratio. The canonical
canvas remains in the timeline props and all positions are evaluated there;
Remotion's `--scale` performs the output scaling. The resulting artifact
profile records the dimensions Remotion actually emits. Such renders carry the
exact `Low Res Render` label at top left, while shot name and timecode remain at
top right. A clean render, or a render with an explicit profile, keeps the
existing full-resolution behavior.

Review labels and subtitles are inspection overlays. Keep the authored
creative composition centered in the full canvas; do not shift primary visual
content or reserve a caption-safe band for review text unless the user
explicitly requests a caption-safe design. Review typography scales with the
authored canvas under `--scale`, while badge readability is handled separately.

The default waits for completion and propagates terminal failure. A successful
render records its run and provenance in the runtime. Review the newest
successful render, or an exact run, through the runs surface. Opening video is
currently supported by the native macOS opener; Linux/AgentBox playback does
not imply that `open` or `afplay` exists. On Linux, use the returned verified
local media path with an installed player or decode/inspect it headlessly, and
report interactive playback as unavailable when no player/display is present:

```bash
python3 -m astrid runs open --project <project> --timeline <slug-or-id>
python3 -m astrid runs open <run-id> --project <project>
```

Use `--default-timeline` for the project's default. If no matching successful
render exists, inspect `runs list/show`, and render only if the user asked
for one.

The [render capability contract](../../actions/render/STAGE.md) covers detailed
SDK inputs and outputs; the [visualization contract](../../actions/timeline_visualize/STAGE.md)
covers evidence navigation.

## SDK equivalent

Use the typed client or `astrid.sdk` when embedded in a program. Canonical
render uses `timeline_ref`, not a path-backed `timeline`:

```python
import astrid.sdk as sdk
result = sdk.invoke(
    "rendering.render", project="<project>",
    kind="action",
    inputs={"timeline_ref": "<slug-or-id>", "expected_version": 4},
)
```

Use `client.timelines.visualize` for declared-input or composed-output evidence
and `client.timelines.show` / `client.timelines.open_composition` for bounded
text inspection. Composed visualization captures from the exact saved
composition without requiring a video render; use `rendering.render` when an
MP4 output is needed. Programmatic edits use the native command session above;
the detached authoring-bundle validate/publish path is held for migration.
Keep `project` explicit and use returned Runtime IDs, manifests, and receipts
for durable navigation.

## Renderer authoring

When building or extending a renderer, read the
[pack-builder skill](../../../_core/docs/pack-builder/SKILL.md) and the protocol
contract at [docs/contracts/render-backend-v1.md](../../../../../docs/contracts/render-backend-v1.md).
Renderer packs advertise qualified protocol capabilities; timeline editing and
the public `rendering.render` facade remain runtime-owned. Do not add a new
facade, direct module invocation, or backend-specific shape to the timeline.

## Runtime-owned multi-step stitching

For a two-child generation flow that must wait durably and preserve declared
output order, use the typed handoff in the installed
`video_editing` pack (`shared.runtime_orchestration`) and the stitch
admission in `astrid.packs.rendering.shared.runtime_stitch`. These modules
describe the graph and publication settings; the Runtime owns lifecycle,
continuation admission, canonical timeline CAS, and render-task creation. The
registered `rendering.assemble_timeline` executor consumes the claimed
`resolved_children` envelope and emits a deterministic authoring proposal. The
generic pack host sends that proposal through the fenced
`publish_timeline_render` checkpoint, which creates the ordinary
`rendering.render` task. Claim that task through the same host to run the
existing renderer and retrieve its output objects and receipt. Do not add a
pack-local timeline save, scheduler, polling loop, or second renderer.
