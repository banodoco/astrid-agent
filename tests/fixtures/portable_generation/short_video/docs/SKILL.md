# Short Video Pack

A portable short-video tool. One author entry, `short_video`, binds two native
implementations:

| implementation | target | engine |
| --- | --- | --- |
| `comfyui` | `short_video_comfy` (this pack's `vibecomfy.workflows` contribution) | `comfyui` |
| `wan2gp` | `wan2gp.generate_video` (Plan 12 W4's native entry) | `wan2gp` |

The tool is declared through the `generation.grouped_entries` point, its ComfyUI
route through `vibecomfy.workflows`, and its slot default through
`generation.defaults`. It is data only: no host code, no private imports.

## Deterministic example inputs

```text
prompt = "a paper boat drifting across a still puddle"
seed   = 17
frames = 33
```

## Use

```text
astrid generate describe --entry short_video
astrid generate video --entry short_video --prompt "a paper boat" --seed 17 --input frames=33
astrid generate video --entry short_video@comfyui --prompt "a paper boat"
```
