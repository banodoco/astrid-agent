# Add a renderer to Astrid

A renderer draws one element clip. FFmpeg assembles that clip with the rest of
the film and mixes the film's audio. A **copy** is the separately rendered clip
that the editor plays when it cannot draw the element live.

The complete small example is
[`hello_renderer`](../../../../../tests/fixtures/renderer_packs/hello_renderer/pack.yaml).
Its Python renderer draws a moving square on a transparent canvas. It declares
an ordinary element and an ordinary clip renderer; it needs no core dispatch
case, App registration or test registry entry. This guide and the example are
Plan 128, CR-6. The normative contract is
[Pack clip renderer contract v2](../../../../../docs/contracts/render-backend-v1.md#pack-clip-renderer-contract-v2).

## 1. Declare the renderer and its element

Use a V3 pack. Keep the renderer descriptor and executable resources inside the
pack, and declare each file the renderer imports or reads. These are the example's
two contributions in pack.yaml:

```yaml
rendering:
  square:
    type: clip_renderer
    path: rendering/square/renderer.yaml
    resources:
      - {kind: implementation, path: rendering/square/render.py}
  effects/hello-square:
    type: element
    path: rendering/elements/effects/hello-square/element.yaml
    resources:
      - {kind: implementation, path: rendering/elements/effects/hello-square/element.yaml}
```

The renderer descriptor names the pack-qualified adapter:

```yaml
id: hello_renderer.square
entry: rendering/square/render.py
timeout_seconds: 30
```

The element descriptor supplies its normal ID, kind, schema, defaults, labels
and dependencies. Its runtime selects that same adapter:

```yaml
runtime:
  adapter: hello_renderer.square
```

The element is how people add and configure the clip. The renderer declaration
is how Astrid finds its implementation. Do not add a bare clip type to core or
edit the renderer registry. Keep IDs distinct from existing elements and renderer
claims. See the example's complete element.yaml rather than treating these
excerpts as a complete pack.

## 2. Draw one untransformed clip

The example's implementation is deliberately small:

```python
def check():
    import PIL
    return f"hello-square 1; Pillow {PIL.__version__}"

def render(job):
    from PIL import Image, ImageDraw
    size = max(1, min(job.width, job.height) // 3)
    for frame in range(job.frame_count):
        image = Image.new("RGBA", (job.width, job.height), (0, 0, 0, 0))
        x = round((job.width - size) * frame / max(1, job.frame_count - 1))
        ImageDraw.Draw(image).rectangle((x, size, x + size - 1, 2 * size - 1),
                                       fill=job.params.get("color", "#f0d214"))
        yield image.tobytes()
```

The job contains:

| Field | Meaning |
| --- | --- |
| `params` | This clip's element parameters. |
| `assets` | Declared element assets resolved to local paths. |
| `media` | Resolved managed media binding records. |
| `width`, `height` | The full output canvas in pixels. |
| `fps` | The requested frame rate. |
| `frame_count` | Exactly how many frames to produce, in order. |
| `scratch` | A private absolute directory for this invocation's outputs. |

Return full-canvas RGBA frames, preserving transparent pixels. Each raw frame
has width × height × 4 bytes; Pillow RGBA images are also accepted. The runner
checks dimensions, frame count and format, and names the renderer and clip in
its errors. Keep the animation deterministic from the job and declared inputs.

Two other output forms use the same contract:

- Write contiguous `frame_%04d.png` files into scratch, starting at 0 or 1,
  and return `None`.
- Write a video FFmpeg can decode into scratch and return its path. A single
  video in scratch may also be returned implicitly with `None`. Its dimensions,
  frame count and frame rate must match the job, and transparency must survive
  the chosen format.

Paths must remain inside scratch. The runner owns conversion to the intermediate
and FFmpeg owns placement and compositing. Do not bake the clip's timeline offset
into the frames. Transforms, non-default clip opacity and effects on these
rendered clips are currently refused. Audio belongs in ordinary timeline clips;
this renderer contract does not contribute an audio mix.

## 3. Check dependencies and keep cache identity honest

The optional `check()` returns a nonblank version string or raises an exception
with an actionable reason. For Blender, for example, check the installed binary
and return the version actually found. Do not install tools, request credentials
or start rendering in this function. Checks run before clip rendering; a failed
check must stop the request without replacing the last good copy.

The cache includes source identity and the returned version. Change the version
when an external dependency changes output without changing pack source. Declare
Python dependencies in the pack and element; install them in the host's supported
environment. The renderer runs in a child process with the pack importable. Its
timeout bounds execution, cancellation stops its process tree, and the runner
reports progress while consuming frames or counting file output.

## 4. Use the supported source-pack authoring path

This release executes bundled source renderers. For development, copy the example
as an ordinary pack into **a disposable Agent source checkout**, then start that
checkout's host. For example, from that checkout:

```bash
cp -R tests/fixtures/renderer_packs/hello_renderer astrid/packs/hello_renderer
python -m astrid.core.pack.cli validate astrid/packs/hello_renderer --json
python scripts/gen_element_catalog.py
```

Install the checkout's declared Python and pinned Remotion dependencies first.
Run the existing catalog generator; do not hand-edit its output. Rebuild the
source App against that Agent catalog with `ASTRID_CHECKOUT` set to the absolute
path of the disposable checkout. Source-pack
descriptors are a build input at present: copying a pack into a running host does
not automatically refresh an already built App. Keep this development installation
out of the shipping source tree unless the pack is deliberately being bundled.

The host must discover the same source, admit it for the saved film or clip, and
retain the source digest through capture and launch. Do not set a selected-pack
map yourself. Editing code after admission invalidates that execution; submit a
fresh request after the source has been rediscovered.

**Current limits:** an environment-only discovery root such as ASTRID_PACKS_PATH
is inspection-only for executable renderers. Project-local renderer packs can
pass an SDK check but are still refused at host claim by the recorded
external/in-tree collision check. Installed pack-store renderers are also outside
this release's trust rule. Do not work around these refusals by changing an origin,
digest, registry or custody check. Use the source development route above, or wait
for the owning admission work.

## 5. Save, export, and render the editor's copy

Inspect the normal element catalog and use the exact returned owner, kind, ID and
revision for the placement. Add the element to a visual track and save through
the canonical timeline commit path. Keep the saved head receipt: the clip render
request names that revision, not an unsaved browser buffer or a caller-supplied
snapshot.

For a saved film named `film`:

```bash
astrid timelines render film --project <project-id>
astrid timelines render film --project <project-id> --clip hello-square-1
```

The first request exports the whole film without naming a backend. The assembler
can combine this Python-drawn element with a world on another track. The second
creates a managed WebM VP9 copy with alpha and a first/middle/last contact sheet,
and reports their paths. It is separate from the film export.

In the editor, the catalog reports this element's preview as `rendered`. The clip
shows **Render to see this clip** and a **Render clip** button. That button uses
the same managed check/copy path and shows progress or an error. Chrome and Firefox
play the copy with alpha; Safari shows the middle still with **Preview in Chrome
or Firefox**. After a relevant edit, the latest copy is marked **Out of date**
until a new render succeeds. A matching current copy is reused. A failed render
preserves the last good copy and the film export.

## 6. Add a live preview when the browser can draw the element

For a browser-native element, use the existing Remotion element adapter and a
declared component.tsx, rather than a Python renderer:

```yaml
runtime:
  adapter: remotion
```

Declare the component and its imports/assets as pack resources. A minimal component
can derive the same square's position from the current frame:

```tsx
import React from 'react';
import {AbsoluteFill, useCurrentFrame, useVideoConfig} from 'remotion';

export default function Square({color = '#f0d214'}: {color?: string}) {
  const frame = useCurrentFrame();
  const {width, height, durationInFrames} = useVideoConfig();
  const size = Math.max(1, Math.floor(Math.min(width, height) / 3));
  const left = Math.round((width - size) * frame / Math.max(1, durationInFrames - 1));
  return <AbsoluteFill><div style={{position: 'absolute', top: size, left,
    width: size, height: size, background: color}} /></AbsoluteFill>;
}
```

Regenerate the normal element/component projections and rebuild the source App.
The production element host discovers the declared component; no App-specific
registration is needed. Match the actual clip-local frame/duration and settings
contract when adapting this sketch to an existing element, and compare it with
export at the first, middle and last frames.

There is currently one runtime adapter per element. Merely adding component.tsx
beside a custom Python renderer does **not** make that element live: its catalog
preview remains `rendered`. If the browser can implement the complete effect,
make a Remotion element with its own ID, or use Remotion for that element entirely.
The Python example intentionally keeps the copy path. A built-in world retains
its existing live browser preview.

## Prove the example through the real path

The CR-6 fixture suite is
`tests/fixtures/renderer_packs/test_renderer_example.py`. Its integration case
drives the App's `RendererPack.integration.test.ts` against the supplied Agent and
Runtime source checkouts. It uses ordinary source discovery and catalog generation,
canonical timeline commits, a real generic host, film export, and the production
editor button and copy client. It must not replace discovery, renderer dispatch,
host claims, settlement, the editor's element host or render responses.

The integration venue needs compatible Agent and Runtime client contracts, the
App checkout with npm dependencies, FFmpeg, the pinned Node/Remotion installation
and Chromium. A missing dependency or mismatched contract is a failed proof,
never a skip or a fabricated successful render. Run commands and exact remaining
claims belong in the task's proof receipt; the fixture is not itself a claim that
the closing proof has passed.

From the Agent checkout, with both task checkouts and the selected Runtime ready:

```bash
python -m pytest -q tests/fixtures/renderer_packs/test_renderer_example.py
CR6_APP_ROOT=/absolute/path/to/astrid-app \
ASTRID_RUNTIME_CHECKOUT=/absolute/path/to/astrid-runtime \
python -m pytest -q -m integration \
  tests/fixtures/renderer_packs/test_renderer_example.py::test_example_saved_exported_and_rendered_from_editor
```

The first command validates the pack and guide and decodes the real renderer's
frames. The second explicitly selects the integration lane. The fixture installs
the example and generates the catalog in its temporary checkout; it does not
install the example in the checkouts you supplied. The App test belongs to its
declared checkout lane and requires the same Python environment as the Agent.
